"""Exercise a private SQLite recovery queue in both source and zipapp builds."""

import json
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from uuid import uuid4

import journal


def sample(seq, **overrides):
    return dict(observation_id=str(uuid4()), probe_id="probe-1", sequence=seq,
                target_id="health-1", service_id="api", revision=1, planned_ms=1_800_000_000_000,
                observed_ms=1_800_000_000_010, status="HEALTHY", reason="http_ok", http_status=200,
                duration_ms=10, stale_ms=10_000) | overrides


class JournalTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "recovery.db"
        self.options = dict(path=str(self.path), probe_id="probe-1", max_bytes=65536, ttl_ms=1000)

    def open(self, **options):
        queue = journal.Journal(**(self.options | options))
        self.addCleanup(queue.close)
        return queue

    def child(self, code, item, exit_code=0):
        app = str(Path(journal.__file__).resolve().parent)
        script = """import json, os, sys
sys.path.insert(0, sys.argv[1])
from journal import Journal, JournalError
options, item = json.load(sys.stdin)
""" + code
        result = subprocess.run([sys.executable, "-I", "-S", "-B", "-Werror", "-c", script, app],
                                input=json.dumps([self.options, item]), capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode, exit_code, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_exact_fifo_ack_and_probe_binding(self):
        q = self.open()
        self.assertEqual(q.cursor, 0)
        self.assertIsNone(q.peek(0))
        self.assertIsNone(q.stats(0)["last_gap"])
        a, b = sample(37), sample(38, status="UNAVAILABLE", http_status=None, reason="timeout")
        self.assertTrue(q.put(a, 100))
        self.assertTrue(q.put(b, 101))
        self.assertTrue(q.put(dict(reversed(a.items())), 102))
        self.assertEqual(q.stats(103)["pending"], 2)
        for wrong in (b, a | {"reason": "changed"}, a | {"http_status": None}):
            with self.assertRaises(journal.JournalError) as error:
                q.ack(wrong)
            self.assertEqual(error.exception.code, "ack_mismatch")
        self.assertEqual(q.peek(105), a)
        q.ack(a)
        q.close()
        with self.assertRaises(journal.JournalError) as error:
            self.open(probe_id="Probe-1")
        self.assertEqual(error.exception.code, "probe_mismatch")
        reopened = self.open()
        self.assertEqual(reopened.peek(105), b)
        reopened.ack(b)
        self.assertIsNone(reopened.peek(106))
        self.assertEqual(reopened.cursor, 38)
        self.assertEqual(reopened.stats(106)["oldest_age_ms"], 0)

    def test_invalid_or_conflicting_sample_cannot_advance_cursor(self):
        q = self.open()
        original = sample(1)
        self.assertTrue(q.put(original, 0))
        for other in (sample(1), original | {"sequence": 2}, sample(2, probe_id="other"),
                      sample(2, observation_id=str(uuid4()) + "-"),
                      sample(2, response_body="private"), sample(2, duration_ms=True),
                      sample(2, status="STALE"), sample(2**63)):
            with self.assertRaises(journal.JournalError):
                q.put(other, 1)
        self.assertEqual(q.cursor, 1)
        self.assertEqual(q.peek(1), original)
        self.assertEqual(q.stats(1)["gap_count"], 0)

    def test_blocked_head_marker_survives_close_and_ttl(self):
        q = self.open()
        item = sample(1)
        self.assertTrue(q.put(item, 0))
        q.block(item)
        self.assertEqual(q.blocked_info()["sequence"], 1)
        q.close()
        reopened = self.open()
        self.assertEqual(reopened.blocked_info()["observation_id"], item["observation_id"])
        with self.assertRaisesRegex(journal.JournalError, "blocked_observation_conflict"):
            reopened.claim(10_000)
        self.assertEqual(reopened.stats(10_000)["expired_count"], 0)

    def test_block_marker_write_failure_keeps_table_evidence_and_fails_closed(self):
        q = self.open()
        item = sample(1)
        q.put(item, 0)
        q.claim(0)
        with patch("journal.os.open", side_effect=OSError("inject")):
            with self.assertRaisesRegex(journal.JournalError, "blocked_marker_write"):
                q.block(item)
        with self.assertRaisesRegex(journal.JournalError, "blocked_marker_invalid|blocked_evidence_incomplete"):
            q.blocked_info()

    def test_directory_fsync_failure_keeps_incomplete_evidence_and_fails_closed(self):
        q = self.open()
        item = sample(1)
        q.put(item, 0)
        q.claim(0)
        fsync = journal.os.fsync
        calls = [0]
        def fail_directory(fd):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("injected directory fsync failure")
            return fsync(fd)
        with patch("journal.os.fsync", side_effect=fail_directory):
            with self.assertRaisesRegex(journal.JournalError, "blocked_marker_write"):
                q.block(item)
        self.assertTrue(Path(str(self.path) + "-blocked").exists())
        q.close()
        reopened = self.open()
        with self.assertRaises(journal.JournalError):
            reopened.blocked_info()

    def test_block_table_commit_failure_must_leave_reopen_evidence(self):
        q = self.open()
        item = sample(1)
        q.put(item, 0)
        with q._db:
            q._db.execute("CREATE TEMP TRIGGER deny_block BEFORE INSERT ON blocked BEGIN SELECT RAISE(FAIL, 'inject table commit'); END")
        with self.assertRaises(journal.JournalError):
            q.block(item)
        q.close()
        reopened = self.open()
        # The marker is written first; a failed SQLite table commit therefore
        # leaves a single valid but incomplete record and cold start fails closed.
        with self.assertRaises(journal.JournalError):
            reopened.blocked_info()

    def test_existing_sidecar_must_be_validated_when_marker_exists(self):
        q = self.open()
        item = sample(1)
        q.put(item, 0)
        q.block(item)
        Path(str(self.path) + "-blocked").write_text("{\"sequence\":1}", encoding="utf-8")
        with self.assertRaises(journal.JournalError):
            q.block(item)

    def test_truncated_block_marker_is_structured_journal_error(self):
        q = self.open()
        item = sample(1)
        q.put(item, 0)
        q.block(item)
        Path(str(self.path) + "-blocked").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(journal.JournalError, "blocked_marker_invalid"):
            q.blocked_info()

    def test_ttl_is_per_enqueue_even_if_wall_clock_moves_backwards(self):
        q = self.open()
        first, second = sample(1), sample(2)
        q.put(first, 200)
        q.put(second, 100)
        self.assertEqual(q.stats(50)["oldest_age_ms"], 0)
        self.assertEqual(q.stats(1099)["oldest_age_ms"], 999)
        self.assertEqual(q.peek(1100), first)
        self.assertEqual(q.stats(1100)["expired_count"], 1)
        q.close()
        q = self.open()
        self.assertEqual(q.peek(1199), first)
        self.assertIsNone(q.peek(1200))
        stats = q.stats(1201)
        self.assertEqual((stats["pending"], stats["gap_count"], stats["last_gap"]), (0, 2, "ttl"))
        self.assertEqual(q.cursor, 2)

    def test_invalid_persisted_envelope_is_never_replayed_or_acknowledged(self):
        q = self.open()
        first = sample(1)
        q.put(first, 0)
        with q._db as db:
            db.execute("UPDATE queue SET body = ?", ('{"extra":"private"}',))
        with self.assertRaises(journal.JournalError) as failure:
            q.peek(1)
        self.assertNotIn("private", str(failure.exception))
        with self.assertRaises(journal.JournalError):
            q.ack(first)
        self.assertEqual(q.stats(1)["pending"], 1)

    def test_page_limit_rejects_newest_and_persists_gap_and_cursor(self):
        q = self.open(max_bytes=65537)
        admitted = []
        for seq in range(1, 1025):
            item = sample(seq, target_id="A" * 64, service_id="S" * 64)
            if not q.put(item, 0):
                break
            admitted.append(item)
        else:
            self.fail("64 KiB page ceiling did not stop growth")
        self.assertTrue(admitted)
        self.assertLessEqual(self.path.stat().st_size, 65536)
        q.close()
        q = self.open()
        self.assertEqual(q.cursor, seq)
        self.assertEqual(q.peek(500), admitted[0])
        stats = q.stats(500)
        self.assertEqual((stats["pending"], stats["gap_count"]), (len(admitted), 1))
        self.assertEqual((stats["last_gap"], stats["capacity_count"]), ("capacity", 1))
        self.assertFalse(q.put(item | {"sequence": seq + 1}, 500))
        self.assertLessEqual(self.path.stat().st_size, 65536)
        self.assertTrue(q.put(sample(seq + 2), 1000))
        stats = q.stats(1000)
        self.assertEqual(stats["expired_count"], len(admitted))
        self.assertEqual(stats["gap_count"], len(admitted) + 2)
        self.assertEqual(q.peek(1000)["sequence"], seq + 2)

    def test_smaller_limit_preserves_backlog_and_bulk_expiry_counts_once(self):
        q = self.open(max_bytes=262144)
        for seq in range(1, 261):
            self.assertTrue(q.put(sample(seq), 0))
        q.close()
        with self.assertRaises(journal.JournalError) as error:
            self.open()
        self.assertEqual(error.exception.code, "capacity_too_small")
        q = self.open(max_bytes=262144)
        self.assertEqual(q.stats(999)["pending"], 260)
        self.assertEqual(q.stats(1000)["expired_count"], 260)
        self.assertEqual(q.stats(1001)["gap_count"], 260)
        self.assertEqual(q.cursor, 260)

    def test_only_owner_private_files_and_directories(self):
        self.open().close()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.path.chmod(0o640)
        with self.assertRaises(journal.JournalError):
            self.open()
        self.path.chmod(0o600)
        self.root.chmod(0o750)
        with self.assertRaises(journal.JournalError):
            self.open()
        self.root.chmod(0o700)
        link = self.root / "link"
        link.symlink_to(self.path)
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        for path in (link, alias / self.path.name, self.path.name, self.root / "missing" / "db"):
            with self.assertRaises(journal.JournalError):
                self.open(path=path)
        for suffix in ("-journal", "-wal", "-shm", "-guard"):
            sidecar = Path(str(self.path) + suffix)
            if suffix == "-guard":
                sidecar.rename(self.root / "original-guard")
            sidecar.symlink_to(self.root / "absent")
            with self.assertRaises(journal.JournalError):
                self.open()
            sidecar.unlink()
        (self.root / "hardlink").hardlink_to(self.path)
        with self.assertRaises(journal.JournalError):
            self.open()

    def test_exclusive_writer_and_release_on_close(self):
        q = self.open()
        with self.assertRaises(journal.JournalError) as error:
            self.open()
        self.assertEqual(error.exception.code, "journal_busy")
        self.child("""
try:
    Journal(**options)
except JournalError as error:
    assert error.code == 'journal_busy'
else:
    raise AssertionError('simultaneous writer')
""", None)
        q.close()
        q.close()
        self.assertEqual(self.open().cursor, 0)

    def test_sqlite_sidecars_cannot_be_used_as_a_second_queue(self):
        for suffix in ("-journal", "-wal", "-shm", "-guard"):
            with self.assertRaises(journal.JournalError):
                self.open(path=str(self.path) + suffix)
        q = self.open()
        first = sample(1)
        q.put(first, 0)
        with self.assertRaises(journal.JournalError):
            self.open(path=str(self.path) + "-journal")
        self.assertEqual(q.peek(0), first)

    def test_crash_after_put_and_before_ack_commit(self):
        first = sample(1)
        self.child("""
q = Journal(**options)
assert q.put(item, 1)
os._exit(17)
""", first, 17)
        self.child("""
q = Journal(**options)
assert q.peek(2) == item
q._db.set_trace_callback(lambda sql: os._exit(18) if sql == 'COMMIT' else None)
q.ack(item)
""", first, 18)
        q = self.open()
        self.assertEqual((q.cursor, q.peek(3), q.stats(3)["pending"]), (1, first, 1))
        q.ack(first)
        self.assertIsNone(q.peek(4))

    def test_rollback_file_write_failure_preserves_committed_queue(self):
        # Apply a file-size limit to the test child only, never fill the runner's disk.
        first = sample(1)
        q = self.open()
        q.put(first, 1)
        q.close()
        self.child("""
import resource, signal
q = Journal(**options)
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
try:
    q.put(item, 2)
except JournalError as error:
    assert error.code in ('journal_io', 'disk_full')
else:
    raise AssertionError('unrecorded write failure')
finally:
    q.close()
""", sample(2))
        q = self.open()
        self.assertEqual((q.cursor, q.peek(3), q.stats(3)["gap_count"]), (1, first, 0))

    def test_limits_reject_bad_types_and_bounds(self):
        for options in ({"max_bytes": 65535}, {"max_bytes": (1 << 30) + 1}, {"max_bytes": 65536.0},
                        {"ttl_ms": True}, {"ttl_ms": 0}, {"ttl_ms": 604800001}):
            with self.assertRaises(journal.JournalError):
                self.open(**options)
        self.assertFalse(self.path.exists())
        self.open(max_bytes=1 << 30, ttl_ms=604800000).close()
        self.open(ttl_ms=1)

    def test_inflight_head_survives_expiry_until_ack_or_failure(self):
        queue = self.open()
        first, second = sample(1), sample(2)
        self.assertTrue(queue.put(first, 0))
        self.assertEqual(queue.claim(10), first)
        self.assertTrue(queue.put(second, 1100))
        self.assertEqual(queue.stats(1100)["pending"], 2)
        with self.assertRaises(journal.JournalError):
            queue.claim(1100)
        queue.ack(first)
        queue.release()
        self.assertEqual(queue.claim(1100), second)
        self.assertEqual(queue.stats(2100)["gap_count"], 0)
        queue.release()  # An indeterminate delivery remains protected across restart.
        queue.close()
        queue = self.open()
        self.assertEqual(queue.claim(2100), second)
        self.assertTrue(queue.needs_verification)
        self.assertEqual(queue.stats(2100)["gap_count"], 0)

    def test_full_sidecar_bytes_with_failed_file_sync_are_never_completion(self):
        q = self.open()
        first, second = sample(1), sample(2)
        q.put(first, 0)
        q.put(second, 1)
        q.claim(2)
        with patch("journal.os.fsync", side_effect=OSError("file sync failed")):
            with self.assertRaises(journal.JournalError):
                q.block(first)
        marker = Path(str(self.path) + "-blocked")
        self.assertEqual(json.loads(marker.read_text())["observation_id"], first["observation_id"])
        q.close()
        q = self.open()
        with self.assertRaises(journal.JournalError):
            q.claim(10000)
        self.assertEqual(q._db.execute("SELECT seq,id FROM queue ORDER BY seq").fetchall(),
                         [(1, first["observation_id"]), (2, second["observation_id"])])

    def test_actual_blocked_commit_denial_retains_head_across_cold_ttl(self):
        import sqlite3
        q = self.open()
        first, second = sample(1), sample(2)
        q.put(first, 0)
        q.put(second, 1)
        q.claim(2)
        inserted = [False]
        def deny_commit(action, arg1, arg2, database, source):
            if action == sqlite3.SQLITE_INSERT and arg1 == "blocked":
                inserted[0] = True
            if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT" and inserted[0]:
                inserted[0] = False
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        q._db.set_authorizer(deny_commit)
        with self.assertRaises(journal.JournalError):
            q.block(first)
        q._db.set_authorizer(None)
        self.assertEqual(q._db.execute("SELECT count(*) FROM blocked").fetchone()[0], 0)
        q.close()
        q = self.open()
        with self.assertRaises(journal.JournalError):
            q.claim(10000)
        self.assertEqual(q._db.execute("SELECT seq,id FROM queue ORDER BY seq").fetchall(),
                         [(1, first["observation_id"]), (2, second["observation_id"])])
        self.assertEqual(q.cursor, 2)

    def test_delivery_protection_failure_refuses_claim_before_any_delivery(self):
        q = self.open()
        first = sample(1)
        q.put(first, 0)
        with q._db:
            q._db.execute("CREATE TEMP TRIGGER deny_delivery BEFORE UPDATE ON delivery BEGIN SELECT RAISE(FAIL, 'protect'); END")
        with self.assertRaises(journal.JournalError):
            q.claim(1)
        self.assertEqual(q.peek(1), first)

    def test_guard_preparation_fails_before_delivery_and_keeps_queue(self):
        from runtime import replay_one
        from unittest.mock import Mock

        for fault in ("short_write", "file_sync", "directory_sync"):
            options = dict(path=str(self.root / fault))
            with self.subTest(fault=fault):
                q = self.open(**options)
                q.put(sample(1), 0)
                store = Mock()
                inject = {"short_write": patch("journal.os.pwrite", return_value=0),
                          "file_sync": patch("journal.os.fsync", side_effect=OSError()),
                          "directory_sync": patch.object(q, "_sync_directory", side_effect=OSError())}
                with inject[fault], self.assertRaises(journal.JournalError):
                    replay_one(q, store, 1)
                store.append.assert_not_called()
                store.verify.assert_not_called()
                q.close()
                q = self.open(**options)
                with self.assertRaises(journal.JournalError):
                    q.claim(2000)
                self.assertEqual(q._db.execute("SELECT count(*) FROM queue").fetchone(), (1,))

    def test_inflight_guard_cannot_be_lost_replaced_or_rebound(self):
        for fault in ("missing", "truncated", "other_head", "other_attempt", "replacement", "no_db"):
            with self.subTest(fault=fault):
                path = self.root / fault
                guard = Path(str(path) + "-guard")
                q = self.open(path=path)
                first = sample(1)
                q.put(first, 0)
                q.claim(1)
                q.close()
                original = guard.read_bytes()
                self.assertEqual(stat.S_IMODE(guard.stat().st_mode), 0o600)
                if fault == "missing":
                    guard.unlink()
                    with self.assertRaises(journal.JournalError):
                        self.open(path=path)
                    self.assertFalse(guard.exists())
                    continue
                if fault == "no_db":
                    path.rename(self.root / "saved.db")
                    with self.assertRaises(journal.JournalError):
                        self.open(path=path)
                    self.assertFalse(path.exists())
                    continue
                if fault == "truncated":
                    guard.write_bytes(b"0")
                elif fault == "other_head":
                    guard.write_bytes(original[:1] + (2).to_bytes(8) + original[9:])
                elif fault == "other_attempt":
                    guard.write_bytes(original[:-16] + uuid4().bytes)
                else:
                    guard.rename(self.root / "old-guard")
                    guard.write_bytes(original)
                    guard.chmod(0o600)
                q = self.open(path=path)
                with self.assertRaises(journal.JournalError):
                    q.claim(2000)
                with self.assertRaises(journal.JournalError):
                    q.ack(first)
                self.assertEqual(q._db.execute("SELECT id FROM queue").fetchone(), (first["observation_id"],))

    def test_all_channels_refuse_writes_stop_even_without_persistent_trace(self):
        q = self.open()
        first = sample(1)
        q.put(first, 0)
        q.put(sample(2), 0)
        q.claim(1)
        q._db.execute("""CREATE TEMP TRIGGER deny_first BEFORE UPDATE OF phase ON delivery
                        WHEN new.phase='conflict_pending' BEGIN SELECT RAISE(FAIL, 'first'); END""")
        guard = Path(str(self.path) + "-guard")
        before = guard.read_bytes()
        with (patch("journal.os.pwrite", side_effect=OSError()) as latch,
              patch("journal.os.open", side_effect=OSError()) as marker,
              self.assertRaises(journal.JournalError)):
            q.block(first)
        latch.assert_called_once_with(q._guard, b"1", 0)
        self.assertEqual(marker.call_args.args[0], Path(str(self.path) + "-blocked"))
        self.assertEqual(guard.read_bytes(), before)
        self.assertEqual(q._db.execute("SELECT phase FROM delivery").fetchone(), ("inflight",))
        q.release()
        with self.assertRaises(journal.JournalError):
            q.ack(first)
        with self.assertRaises(journal.JournalError):
            q.claim(2000)
        self.assertEqual(q._db.execute("SELECT count(*) FROM queue").fetchone(), (2,))
        self.assertEqual(q.cursor, 2)

    def test_first_intent_failure_and_guard_failure_still_try_marker(self):
        for fault in ("pwrite", "fsync"):
            with self.subTest(fault=fault):
                path = self.root / fault
                q = self.open(path=path)
                first = sample(1)
                q.put(first, 0)
                q.claim(1)
                q._db.execute("""CREATE TEMP TRIGGER deny_first BEFORE UPDATE OF phase ON delivery
                                WHEN new.phase='conflict_pending' BEGIN SELECT RAISE(FAIL, 'first'); END""")
                with patch("journal.os." + fault, side_effect=OSError()) as failed:
                    with self.assertRaises(journal.JournalError):
                        q.block(first)
                self.assertEqual(failed.call_args_list[0].args[0], q._guard)
                marker = json.loads(Path(str(path) + "-blocked").read_text())
                self.assertEqual(marker["observation_id"], first["observation_id"])
                q.close()
                q = self.open(path=path)
                with self.assertRaises(journal.JournalError):
                    q.claim(2000)

    def test_completed_sidecar_from_other_attempt_or_head_cannot_be_reused(self):
        q = self.open()
        first = sample(1)
        q.put(first, 0)
        q.block(first)
        marker = Path(str(self.path) + "-blocked")
        original = marker.read_text()
        for field, value in (("attempt", str(uuid4())), ("observation_id", str(uuid4())),
                             ("body", "{}"), ("sequence", 2)):
            changed = json.loads(original)
            changed[field] = value
            marker.write_text(json.dumps(changed))
            with self.assertRaises(journal.JournalError):
                q.block(first)
        marker.write_text(original)
        q.block(first)

    def test_byte_equal_records_without_completed_transaction_fail_closed(self):
        import sqlite3
        q = self.open()
        first, second = sample(1), sample(2)
        q.put(first, 0)
        q.put(second, 1)
        q.claim(2)
        completed = [False]
        def deny_completion_commit(action, arg1, arg2, database, source):
            if (action == sqlite3.SQLITE_UPDATE and arg1 == "delivery"
                    and q._db.in_transaction):
                completed[0] = True
            # Use the trace below to select only the final completion transaction.
            if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT" and completed[0]:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        def trace(sql):
            if "phase='complete'" in sql:
                q._db.set_authorizer(deny_completion_commit)
                completed[0] = True
        q._db.set_trace_callback(trace)
        with self.assertRaises(journal.JournalError):
            q.block(first)
        q._db.set_trace_callback(None)
        q._db.set_authorizer(None)
        table = q._db.execute("SELECT seq,id,body FROM blocked").fetchone()
        marker = json.loads(Path(str(self.path) + "-blocked").read_text())
        self.assertEqual(table, (marker["sequence"], marker["observation_id"], marker["body"]))
        q.close()
        q = self.open()
        with self.assertRaises(journal.JournalError):
            q.blocked_info()
        with self.assertRaises(journal.JournalError):
            q.claim(10000)

    def test_fileexists_race_checks_actual_evidence_and_never_completes(self):
        q = self.open()
        first = sample(1)
        q.put(first, 0)
        q.claim(1)
        real_open = journal.os.open
        marker = Path(str(self.path) + "-blocked")
        def create_competing(path, flags, mode=0o777):
            if Path(path) == marker:
                marker.write_text('{"format":3,"sequence":999}')
                marker.chmod(0o600)
            return real_open(path, flags, mode)
        with patch("journal.os.open", side_effect=create_competing):
            with self.assertRaises(journal.JournalError):
                q.block(first)
        q.close()
        q = self.open()
        with self.assertRaises(journal.JournalError):
            q.claim(10000)

    def test_combined_conflict_intent_and_marker_failure_fails_closed(self):
        q = self.open()
        first, second = sample(1), sample(2, status="UNAVAILABLE", http_status=None,
                                  reason="timeout")
        q.put(first, 0)
        q.put(second, 1)
        self.assertEqual(q.claim(2), first)
        queue_before = q._db.execute("SELECT seq,id,body FROM queue ORDER BY seq").fetchall()
        q._db.execute("""CREATE TEMP TRIGGER deny_intent BEFORE UPDATE OF phase ON delivery
                        WHEN new.phase='conflict' BEGIN SELECT RAISE(FAIL, 'intent'); END""")
        marker = Path(str(self.path) + "-blocked")
        real_open = journal.os.open
        def fail_marker(path, flags, mode=0o777):
            if Path(path) == marker:
                raise OSError("inject marker failure")
            return real_open(path, flags, mode)
        with patch("journal.os.open", side_effect=fail_marker):
            with self.assertRaisesRegex(journal.JournalError, "blocked_marker_write"):
                q.block(first)
        delivery = q._db.execute("SELECT seq,id,body,attempt,phase FROM delivery").fetchone()
        self.assertEqual(delivery[:3], queue_before[0])
        self.assertEqual(delivery[4], "conflict_pending")
        self.assertIsNone(q._db.execute("SELECT 1 FROM blocked").fetchone())
        self.assertFalse(marker.exists())
        q.close()
        reopened = self.open()
        self.assertEqual(reopened._db.execute("SELECT seq,id,body FROM queue ORDER BY seq").fetchall(),
                         queue_before)
        with self.assertRaisesRegex(journal.JournalError, "blocked_evidence_incomplete"):
            reopened.blocked_info()
        with self.assertRaisesRegex(journal.JournalError, "blocked_evidence_incomplete"):
            reopened.claim(10000)

    def test_failed_conflict_intent_still_leaves_independent_cold_evidence(self):
        q = self.open()
        first = sample(1)
        q.put(first, 0)
        q.claim(1)
        q._db.execute("""CREATE TEMP TRIGGER deny_intent BEFORE UPDATE OF phase ON delivery
                        WHEN new.phase='conflict' BEGIN SELECT RAISE(FAIL, 'intent'); END""")
        with self.assertRaises(journal.JournalError):
            q.block(first)
        self.assertTrue(Path(str(self.path) + "-blocked").exists())
        q.close()
        q = self.open()
        with self.assertRaises(journal.JournalError):
            q.claim(10000)
