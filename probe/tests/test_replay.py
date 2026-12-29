"""Replay real SQLite envelopes into the CI fixture's isolated MySQL database."""

import multiprocessing
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pymysql

import journal
import runtime
import storage


NOW = 1_800_000_000_000


def lose_commit_reply(local, database, sample):
    """Run the first writer in a separate interpreter, with a real durable commit."""
    commit = pymysql.connections.Connection.commit

    def commit_then_disconnect(connection):
        commit(connection)
        raise pymysql.OperationalError(2013, "Lost reply after commit")

    with closing(journal.Journal(**local)) as queue, closing(storage.Store(**database)) as store:
        if not queue.put(sample, NOW):
            raise AssertionError("Test journal rejected its first sample")
        with patch.object(pymysql.connections.Connection, "commit", commit_then_disconnect):
            try:
                runtime.replay_one(queue, store, NOW)
            except storage.Unavailable:
                return
            raise AssertionError("Replay did not propagate the lost commit reply")


class ReplayTest(unittest.TestCase):
    def setUp(self):
        socket = Path(os.environ["PROBING_TEST_SOCKET"])
        self.assertTrue(socket.is_absolute() and socket.is_socket())
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="replay-")))
        self.link = root / "mysql.sock"
        self.link.symlink_to(socket)
        self.probe = "replay-" + uuid4().hex
        self.local = dict(path=str(root / "journal.db"), probe_id=self.probe,
                          max_bytes=1 << 20, ttl_ms=60_000)
        self.database = dict(unix_socket=str(self.link), user="probing",
                             password="probing-test", database="probing")
        self.store = self.enterContext(closing(storage.Store(**self.database)))
        self.store.initialize()

        # Read committed rows from a separate session that survives loss of the writer's link.
        reader = self.enterContext(pymysql.connect(
            **(self.database | {"unix_socket": str(socket)}), autocommit=True,
            cursorclass=pymysql.cursors.DictCursor, connect_timeout=3, read_timeout=3, write_timeout=3))
        self.cursor = self.enterContext(reader.cursor())
        self.addCleanup(self.delete_rows)
        self.store.activate(self.probe, 1, "first", {})

    def delete_rows(self):
        for table in ("observations", "probe_status", "config_revisions"):
            self.cursor.execute(f"DELETE FROM {table} WHERE probe_id = %s", (self.probe,))

    def sample(self, sequence, **changes):
        # Observation time deliberately predates the TTL. Expiry starts at enqueue.
        planned = NOW - 120_000 + sequence * 1000
        return dict(observation_id=str(uuid4()), probe_id=self.probe, sequence=sequence,
                    target_id="api", service_id="site", revision=1, planned_ms=planned,
                    observed_ms=planned + 10, status="HEALTHY", reason="http_ok",
                    http_status=200, duration_ms=10, stale_ms=3000) | changes

    def assert_rows(self, *samples):
        self.cursor.execute("SELECT * FROM observations WHERE probe_id = %s ORDER BY `sequence`",
                            (self.probe,))
        self.assertEqual(list(self.cursor.fetchall()), list(samples))
        self.cursor.execute("SELECT observation_count, last_sequence FROM probe_status WHERE probe_id = %s",
                            (self.probe,))
        self.assertEqual(self.cursor.fetchone(), {"observation_count": len(samples),
                                                 "last_sequence": samples[-1]["sequence"]})

    def assert_queue(self, queue, pending, head, cursor):
        self.assertEqual(queue.peek(NOW), head)
        stats = queue.stats(NOW)
        self.assertEqual(stats["pending"], pending)
        self.assertEqual(stats["gap_count"], 0)
        self.assertEqual(queue.cursor, cursor)

    def test_commit_reply_lost_then_restart_deduplicates(self):
        sample = self.sample(1)
        writer = multiprocessing.get_context("spawn").Process(
            target=lose_commit_reply, args=(self.local, self.database, sample))
        writer.start()
        try:
            writer.join(timeout=10)
            self.assertEqual(writer.exitcode, 0)
        finally:
            if writer.is_alive():
                writer.kill()
                writer.join(timeout=2)
            writer.close()

        self.assert_rows(sample)
        with closing(journal.Journal(**self.local)) as queue:
            self.assert_queue(queue, 1, sample, 1)
            self.assertEqual(runtime.replay_one(queue, self.store, NOW), sample)
            self.assert_queue(queue, 0, None, 1)
            self.assertIsNone(runtime.replay_one(queue, self.store, NOW))
        self.assert_rows(sample)

    def test_local_ack_failure_survives_restart_after_confirmed_commit(self):
        sample = self.sample(1)
        failure = journal.JournalError("journal_io")
        with closing(journal.Journal(**self.local)) as queue:
            self.assertIs(queue.put(sample, NOW), True)
            with patch.object(queue, "ack", side_effect=failure) as ack:
                with self.assertRaises(journal.JournalError) as raised:
                    runtime.replay_one(queue, self.store, NOW)
            self.assertIs(raised.exception, failure)
            ack.assert_called_once_with(sample)
            self.assert_rows(sample)
            self.assert_queue(queue, 1, sample, 1)

        with closing(journal.Journal(**self.local)) as queue:
            self.assert_queue(queue, 1, sample, 1)
            self.assertEqual(runtime.replay_one(queue, self.store, NOW), sample)
            self.assert_queue(queue, 0, None, 1)
        self.assert_rows(sample)

    def test_disconnect_mid_replay_resumes_at_first_unconfirmed_sample(self):
        first = self.sample(1)
        second = self.sample(2, status="UNAVAILABLE", reason="timeout", http_status=None)
        third = self.sample(3, status="UNHEALTHY", reason="http_status", http_status=503)
        with closing(journal.Journal(**self.local)) as queue:
            for sample in (first, second, third):
                self.assertIs(queue.put(sample, NOW), True)
            self.assertEqual(runtime.replay_one(queue, self.store, NOW), first)
            self.assert_queue(queue, 2, second, 3)
            self.link.unlink()  # Only this test's private symlink, never the fixture socket.
            with self.assertRaises(storage.Unavailable):
                runtime.replay_one(queue, self.store, NOW)
            self.assert_queue(queue, 2, second, 3)
            self.assert_rows(first)

        self.link.symlink_to(os.environ["PROBING_TEST_SOCKET"])
        with closing(journal.Journal(**self.local)) as queue:
            self.assert_queue(queue, 2, second, 3)
            self.assertEqual(runtime.replay_one(queue, self.store, NOW), second)
            self.assert_rows(first, second)
            self.assert_queue(queue, 1, third, 3)
            self.assertEqual(runtime.replay_one(queue, self.store, NOW), third)
        with closing(journal.Journal(**self.local)) as queue:
            self.assert_queue(queue, 0, None, 3)
        self.assert_rows(first, second, third)

    def test_late_revision_fills_history_without_changing_current_health(self):
        old = self.sample(1)
        current = self.sample(2, revision=2, status="UNHEALTHY", reason="http_status", http_status=503)
        with closing(journal.Journal(**self.local)) as queue:
            self.assertIs(queue.put(old, NOW), True)
            self.store.activate(self.probe, 2, "second", {})
            self.store.append(current)
            before = self.store.history(self.probe, 2)
            self.assertEqual(before["api"]["last_valid_status"], "UNHEALTHY")
            self.assertEqual(runtime.replay_one(queue, self.store, NOW), old)
            self.assert_queue(queue, 0, None, 1)
        self.assert_rows(old, current)
        self.assertEqual(self.store.history(self.probe, 2), before)
        self.cursor.execute("SELECT last_success_ms, gap_count FROM probe_status WHERE probe_id = %s",
                            (self.probe,))
        self.assertEqual(self.cursor.fetchone(), {"last_success_ms": None, "gap_count": 0})

    def test_conflicting_content_keeps_the_head_and_blocks_the_tail(self):
        committed = self.sample(1)
        conflict = committed | {"status": "UNHEALTHY", "reason": "http_status", "http_status": 503}
        self.store.append(committed)
        with closing(journal.Journal(**self.local)) as queue:
            self.assertIs(queue.put(conflict, NOW), True)
            self.assertIs(queue.put(self.sample(2), NOW), True)
            with self.assertLogs("storage.audit", level="WARNING") as audit:
                with self.assertRaises(storage.Conflict) as error:
                    runtime.replay_one(queue, self.store, NOW)
            self.assertEqual(error.exception.code, "observation_conflict")
            self.assertIn(conflict["observation_id"], audit.output[0])
            self.assert_queue(queue, 2, conflict, 2)
        with closing(journal.Journal(**self.local)) as queue:
            self.assert_queue(queue, 2, conflict, 2)
        self.assert_rows(committed)

    def test_conflict_then_head_ttl_records_gap_and_allows_newer_tail(self):
        """A terminal conflict is audited; later TTL eviction must be explicit."""
        head = self.sample(1)
        conflicting = head | {"status": "UNHEALTHY", "reason": "http_status",
                              "http_status": 503}
        tail = self.sample(2, observed_ms=NOW + 95_000, planned_ms=NOW + 94_000)
        self.store.append(head)
        with closing(journal.Journal(**self.local)) as queue:
            # The conflicting envelope is newer than the committed row but keeps
            # the same identity/sequence, so replay must stop at the head.
            self.assertTrue(queue.put(conflicting, NOW))
            self.assertTrue(queue.put(tail, NOW + 50_000))
            self.assertEqual(queue.peek(NOW + 50_000), conflicting)
            with self.assertRaises(storage.Conflict):
                self.store.append(conflicting)
            with self.assertLogs("storage.audit", level="WARNING") as audit:
                with self.assertRaises(storage.Conflict) as error:
                    runtime.replay_one(queue, self.store, NOW + 50_000)
            self.assertEqual(error.exception.code, "observation_conflict")
            self.assertIn(conflicting["observation_id"], audit.output[0])
            # The head has now crossed TTL while the tail is still within TTL;
            # the persisted conflict must prevent ordinary expiry or bypass.
            stats = queue.stats(NOW + 101_000)
            self.assertEqual(stats["expired_count"], 0)
            self.assertEqual(stats["gap_count"], 0)
            self.assertEqual(queue.peek(NOW + 101_000), conflicting)

        # Reopening proves the conflicting envelope remains the durable head;
        # the newer tail cannot enter MySQL until manual conflict clearing.
        with closing(journal.Journal(**self.local)) as queue:
            self.assertEqual(queue.peek(NOW + 101_000), conflicting)
            with self.assertRaises(journal.JournalError) as blocked:
                runtime.replay_one(queue, self.store, NOW + 101_000)
            self.assertEqual(blocked.exception.code, "blocked_observation_conflict")
            self.assertEqual(queue.stats(NOW + 101_000)["pending"], 2)
        self.assert_rows(head)
