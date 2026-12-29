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
        with patch("journal.os.open", side_effect=OSError("inject")):
            with self.assertRaisesRegex(journal.JournalError, "blocked_marker_write"):
                q.block(item)
        with self.assertRaisesRegex(journal.JournalError, "blocked_marker_invalid|blocked_evidence_incomplete"):
            q.blocked_info()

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
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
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
        for suffix in ("-journal", "-wal", "-shm"):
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
        queue.release()  # No acknowledgement: normal expiry applies again.
        self.assertIsNone(queue.claim(2100))
        self.assertEqual(queue.stats(2100)["gap_count"], 1)
