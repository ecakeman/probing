"""Storage contract against the isolated MySQL socket supplied by the CI gate."""

import asyncio
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pymysql

import runtime
import storage
from config import Rejected


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.options = dict(unix_socket=os.environ["PROBING_TEST_SOCKET"], user="probing",
                            password="probing-test", database="probing")
        self.probe = "storage-" + uuid4().hex
        self.store = storage.Store(**self.options)
        self.addCleanup(self.store.close)
        self.store.initialize()
        # Observe committed data from a separate session, never the writer's own view.
        reader = pymysql.connect(**self.options, autocommit=True, cursorclass=pymysql.cursors.DictCursor)
        self.addCleanup(reader.close)
        self.cursor = reader.cursor()
        self.addCleanup(self.cursor.close)
        self.addCleanup(self.cleanup_rows)

    def cleanup_rows(self):
        ids = (self.probe, self.probe.upper())
        for table in ("observations", "probe_status", "config_revisions"):
            self.cursor.execute(f"DELETE FROM {table} WHERE probe_id IN (%s, %s)", ids)

    def state(self):
        self.cursor.execute("SELECT * FROM probe_status WHERE probe_id = %s", (self.probe,))
        row = self.cursor.fetchone()
        row["target_status"] = json.loads(row["target_status"])
        return row

    def sample(self, sequence, **changes):
        planned = 1_800_000_000_000 + sequence * 1000
        return dict(observation_id=str(uuid4()), probe_id=self.probe, sequence=sequence,
                    target_id="Api", service_id="Site", revision=1, planned_ms=planned,
                    observed_ms=planned + 10, status="HEALTHY", reason="ok", http_status=200,
                    duration_ms=10, stale_ms=10_000) | changes

    def test_activation_is_immutable_and_restart_resumes_at_committed_max(self):
        config = {"revision": 1, "targets": [{"target_id": "Api", "service_id": "Site"}]}
        self.assertEqual(self.store.activate(self.probe, 1, "abc", config), 0)
        self.store.append(self.sample(3))
        self.store.close()
        restarted = storage.Store(**self.options)
        self.addCleanup(restarted.close)
        restarted.initialize()
        reordered = {"targets": config["targets"], "revision": 1}
        self.assertEqual(restarted.activate(self.probe, 1, "abc", reordered), 3)
        self.assertIn("Api", self.state()["target_status"])
        for digest, value in (("ABC", config), ("abc", {"targets": []})):
            with self.assertRaises(storage.Conflict) as conflict:
                restarted.activate(self.probe, 1, digest, value)
            self.assertEqual(conflict.exception.code, "revision_conflict")
        self.assertEqual(restarted.activate(self.probe, 2**63 - 1, "new", {}), 3)
        current = self.state()
        self.assertEqual(current["target_status"], {})
        self.assertIsNone(current["last_success_ms"])
        with self.assertRaises(storage.Conflict) as conflict:
            restarted.activate(self.probe, 1, "abc", config)
        self.assertEqual(conflict.exception.code, "stale_revision")
        self.cursor.execute("""SELECT revision, digest, config FROM config_revisions
                               WHERE probe_id = %s ORDER BY revision""", (self.probe,))
        rows = self.cursor.fetchall()
        self.assertEqual([(r["revision"], r["digest"]) for r in rows], [(1, "abc"), (2**63 - 1, "new")])
        self.assertEqual(json.loads(rows[0]["config"]), config)

    def test_concurrent_first_activation_has_one_winner(self):
        barrier = Barrier(2, timeout=5)

        def activate(digest):
            barrier.wait()
            try:
                return self.store.activate(self.probe, 1, digest, {})
            except storage.Conflict as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(activate, ("one", "two")))
        self.assertCountEqual(results, [0, "revision_conflict"])
        self.assertEqual(self.state()["active_revision"], 1)

    def test_replay_checks_both_unique_keys_and_the_whole_sample(self):
        self.store.activate(self.probe, 1, "one", {})
        first = self.sample(1)
        self.store.append(first)
        self.store.append(dict(reversed(first.items())))
        changes = ({"revision": 2}, {"reason": "changed"}, {"sequence": 2}, {"observation_id": str(uuid4())},
                   {"service_id": "site"}, {"http_status": None}, {"planned_ms": 1})
        with self.assertLogs("storage.audit", level="WARNING") as audit:
            for change in changes:
                with self.subTest(change=change):
                    with self.assertRaises(storage.Conflict) as conflict:
                        self.store.append(first | change)
                    self.assertEqual(conflict.exception.code, "observation_conflict")
        self.assertEqual(len(audit.records), len(changes))
        self.assertIn(first["observation_id"], audit.output[0])
        self.assertNotIn("changed", audit.output[0])
        self.cursor.execute("SELECT * FROM observations WHERE probe_id = %s", (self.probe,))
        self.assertEqual(self.cursor.fetchall(), [first])
        self.assertEqual(self.state()["observation_count"], 1)

    def test_case_sensitive_probe_and_target_identity(self):
        self.store.activate(self.probe, 1, "one", {})
        self.store.activate(self.probe.upper(), 1, "other", {})
        self.store.append(self.sample(1))
        self.store.append(self.sample(1, probe_id=self.probe.upper()))
        self.store.append(self.sample(2, target_id="api"))
        self.assertEqual(set(self.state()["target_status"]), {"Api", "api"})
        self.assertEqual(self.store.activate(self.probe.upper(), 1, "other", {}), 1)
        self.assertEqual(self.store.activate(self.probe, 1, "one", {}), 2)

    def test_attempt_valid_and_success_cursors_are_independent(self):
        self.store.activate(self.probe, 1, "one", {})
        ok = self.sample(1)
        bad = self.sample(2, status="UNHEALTHY", reason="http_status", http_status=503)
        self.store.append(ok)
        self.store.append(bad)
        for index, (status, reason) in enumerate((("UNAVAILABLE", "timeout"),
                                                 ("SKIPPED", "target_busy"),
                                                 ("SKIPPED", "concurrency_limit")), 3):
            attempt = self.sample(index, status=status, reason=reason, http_status=None,
                                  duration_ms=0 if status == "SKIPPED" else 10)
            self.store.append(attempt)
            self.cursor.execute("SELECT status, reason, http_status, duration_ms FROM observations WHERE observation_id = %s",
                               (attempt["observation_id"],))
            self.assertEqual(self.cursor.fetchone(), {"status": status, "reason": reason,
                             "http_status": None, "duration_ms": attempt["duration_ms"]})
            state = self.state()
            target = state["target_status"]["Api"]
            self.assertEqual(target["last_attempt_ms"], attempt["observed_ms"])
            self.assertEqual(target["last_reason"], reason)
            self.assertEqual(target["last_valid_ms"], bad["observed_ms"])
            self.assertEqual(target["last_valid_status"], "UNHEALTHY")
            self.assertEqual(target["last_success_ms"], ok["observed_ms"])
            self.assertEqual(state["last_success_ms"], ok["observed_ms"])

    def test_runtime_persists_skipped_reason_and_preserves_valid_history(self):
        config = {"probe_id": self.probe, "revision": 1, "targets": [{
            "target_id": "Api", "service_id": "Site", "stale_ms": 10_000,
            "budget": {"interval_ms": 1000},
        }]}
        self.store.activate(self.probe, 1, "one", config)
        healthy = self.sample(1)
        self.store.append(healthy)
        previous = self.store.history(self.probe, 1)
        output = []
        reasons = ("target_busy", "concurrency_limit")
        queue_holder = [None]
        pool_holder = [None]

        async def replay_scheduler(targets, emit, stop, *, health):
            for index, reason in enumerate(reasons):
                observed = time.time_ns() // 1_000_000
                await emit(targets[0], observed - 10, {
                    "status": "SKIPPED", "reason": reason, "http_status": None,
                    "duration_ms": 0, "observed_ms": observed,
                })
                deadline = time.monotonic() + 2
                delivered = None
                while time.monotonic() < deadline:
                    delivered = next((event for event in output
                                      if event.get("event") == "observation"
                                      and event.get("sequence") == 2 + index), None)
                    pending = await asyncio.wrap_future(pool_holder[0].submit(queue_holder[0].stats, observed))
                    if delivered is not None and pending["pending"] == 0:
                        break
                    await asyncio.sleep(0.01)
                else:
                    self.fail("SKIPPED sample was not independently committed and ACKed before scheduler return")
                self.assertIs(delivered["committed"], True)
                fields = ("observation_id", "probe_id", "sequence", "target_id", "service_id",
                          "revision", "planned_ms", "observed_ms", "status", "reason",
                          "http_status", "duration_ms", "stale_ms")
                columns = ", ".join(f"`{field}`" for field in fields)
                expected = tuple(delivered[field] for field in fields)
                for clause, params in (("observation_id=%s", (delivered["observation_id"],)),
                                       ("probe_id=%s AND `sequence`=%s",
                                        (self.probe, delivered["sequence"]))):
                    self.cursor.execute(f"SELECT {columns} FROM observations WHERE {clause}", params)
                    self.assertEqual(self.cursor.fetchall(), [dict(zip(fields, expected))])

        from journal import Journal
        with tempfile.TemporaryDirectory() as root:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool_holder[0] = pool
                queue = pool.submit(Journal, path=root + "/journal.db", max_bytes=65536,
                                    ttl_ms=60000, probe_id=self.probe).result()
                queue_holder[0] = queue
                with patch("scheduler.run", replay_scheduler):
                    asyncio.run(runtime.watch(config, 1, previous, self.store, output.append, queue, pool))
                pool.submit(queue.close).result()
        self.assertEqual([event["reason"] for event in output if event["event"] == "observation"], list(reasons))
        self.assertEqual([event["last_valid_status"] for event in output if event["event"] == "observation"], ["HEALTHY"] * 2)
        self.assertEqual([event["last_success_ms"] for event in output if event["event"] == "observation"],
                         [healthy["observed_ms"]] * 2)
        deadline = time.monotonic() + 2
        rows = []
        while time.monotonic() < deadline:
            self.cursor.execute("SELECT status, reason, http_status, duration_ms FROM observations WHERE probe_id = %s ORDER BY `sequence`", (self.probe,))
            rows = self.cursor.fetchall()
            if len(rows) == 3:
                break
            time.sleep(0.02)
        self.assertEqual(rows, [
            {"status": "HEALTHY", "reason": "ok", "http_status": 200, "duration_ms": 10},
            {"status": "SKIPPED", "reason": "target_busy", "http_status": None, "duration_ms": 0},
            {"status": "SKIPPED", "reason": "concurrency_limit", "http_status": None, "duration_ms": 0},
        ])
        state = self.state()
        target = state["target_status"]["Api"]
        self.assertEqual(target["last_reason"], "concurrency_limit")
        self.assertEqual(target["last_valid_status"], "HEALTHY")
        self.assertEqual(target["last_valid_ms"], healthy["observed_ms"])
        self.assertEqual(target["last_success_ms"], healthy["observed_ms"])
        self.assertEqual(state["last_success_ms"], healthy["observed_ms"])

    def test_runtime_ack_failure_leaves_original_skip_for_restart_idempotency(self):
        from journal import Journal, JournalError

        config = {"probe_id": self.probe, "revision": 1, "targets": [{
            "target_id": "Api", "service_id": "Site", "stale_ms": 10_000,
            "budget": {"interval_ms": 1000},
        }]}
        self.store.activate(self.probe, 1, "one", config)
        healthy = self.sample(1)
        self.store.append(healthy)
        output = []
        now = time.time_ns() // 1_000_000
        queued = {"status": "SKIPPED", "reason": "target_busy", "http_status": None,
                  "duration_ms": 0, "observed_ms": now}
        with tempfile.TemporaryDirectory() as root:
            options = dict(path=root + "/journal.db", max_bytes=65536, ttl_ms=60000, probe_id=self.probe)
            with ThreadPoolExecutor(max_workers=1) as pool:
                queue = pool.submit(Journal, **options).result()
                original_ack = queue.ack
                failed = [False]
                def fail_first_ack(sample):
                    if not failed[0]:
                        failed[0] = True
                        raise JournalError("journal_io")
                    return original_ack(sample)
                queue.ack = fail_first_ack

                async def one_tick(targets, emit, stop, *, health):
                    await emit(targets[0], now - 10, queued)
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and not failed[0]:
                        await asyncio.sleep(0.005)
                    stop.set()

                with patch("scheduler.run", one_tick):
                    with self.assertRaises(JournalError):
                        asyncio.run(runtime.watch(config, 1, self.store.history(self.probe, 1),
                                                  self.store, output.append, queue, pool))
                stats = pool.submit(queue.stats, now).result()
                self.assertEqual(stats["pending"], 1)
                event = next(item for item in output if item.get("event") == "observation")
                self.assertIs(event["committed"], True)
                self.assertEqual(event["database"], "OK")
                self.assertIs(event["journal_acked"], False)
                self.assertEqual(event["unconfirmed"], 1)
                exact = {key: event[key] for key in ("observation_id", "probe_id", "sequence",
                        "target_id", "service_id", "revision", "planned_ms", "observed_ms",
                        "status", "reason", "http_status", "duration_ms", "stale_ms")}
                self.assertEqual(pool.submit(queue.peek, now).result(), exact)
                pool.submit(queue.close).result()

            restarted = Journal(**options)
            resumed_store = storage.Store(**self.options)
            try:
                with patch.object(resumed_store, "append") as append:
                    self.assertEqual(runtime.replay_one(restarted, resumed_store, now), exact)
                    append.assert_not_called()
                self.assertIsNone(runtime.replay_one(restarted, resumed_store, now))
                self.assertEqual(restarted.stats(now)["pending"], 0)
                for clause, params in (("observation_id=%s", (exact["observation_id"],)),
                                       ("probe_id=%s AND `sequence`=%s",
                                        (self.probe, exact["sequence"]))):
                    fields = ", ".join(f"`{name}`" for name in exact)
                    self.cursor.execute(f"SELECT {fields} FROM observations WHERE {clause}", params)
                    self.assertEqual(self.cursor.fetchall(), [exact])
                self.assertEqual(resumed_store.activate(self.probe, 1, "one", config), exact["sequence"])
                self.assertEqual(exact["sequence"] + 1, restarted.cursor + 1)
                state = self.state()["target_status"]["Api"]
                self.assertEqual(state["last_reason"], "target_busy")
                self.assertEqual(state["last_valid_status"], "HEALTHY")
                self.assertEqual(state["last_success_ms"], healthy["observed_ms"])
            finally:
                restarted.close()
                resumed_store.close()

    def test_foreground_service_audits_id_and_sequence_on_collision(self):
        # Real MySQL conflict, captured at the CLI stream without installing a test logger.
        first = self.sample(1)
        plan = {"probe_id": self.probe, "revision": 1, "targets": []}
        self.store.activate(self.probe, 1, "config", plan)
        self.store.append(first)
        db = {k: v for k, v in self.options.items() if k != "password"}
        args = SimpleNamespace(config="candidate", policy=["policy"], local=["local"],
                               json=True, init_db=False)

        async def collide(config, sequence, previous, store, output, journal, pool, health):
            store.append(first | mutation)

        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        journal = dict(path=root.name + "/journal.db", max_bytes=65536, ttl_ms=60000)
        with (patch.object(runtime, "bindings", return_value=(plan, "config", db, journal)),
              patch.dict(os.environ, PROBING_MYSQL_PASSWORD=self.options["password"]),
              patch.object(runtime, "watch", collide), patch("sys.stdout", new_callable=io.StringIO),
              patch("sys.stderr", new_callable=io.StringIO) as stream):
            for mutation in ({"sequence": 2}, {"revision": 2}):
                with self.subTest(mutation=mutation), self.assertRaises(Rejected) as rejection:
                    runtime.serve(args)
                self.assertEqual(rejection.exception.code, "observation_conflict")
        self.assertEqual(stream.getvalue().splitlines(), [
            f"observation_conflict observation_id={first['observation_id']} sequence={seq}"
            for seq in (2, 1)])
        self.assertNotIn(self.options["password"], stream.getvalue())
        self.assertEqual(self.state()["observation_count"], 1)

    def test_reverse_delivery_fills_each_target_cursor_separately(self):
        self.store.activate(self.probe, 1, "one", {})
        self.store.append(self.sample(3, status="UNAVAILABLE", reason="timeout", http_status=None))
        self.store.append(self.sample(2, status="UNHEALTHY", reason="http_status", http_status=503))
        self.store.append(self.sample(1))
        state = self.state()
        target = state["target_status"]["Api"]
        self.assertEqual((target["last_attempt_sequence"], target["last_reason"]), (3, "timeout"))
        self.assertEqual((target["last_valid_sequence"], target["last_valid_status"]), (2, "UNHEALTHY"))
        self.assertEqual(target["last_success_sequence"], 1)
        self.assertEqual(state["gap_count"], 0)

    def test_late_rows_close_gaps_without_regressing_live_state(self):
        self.store.activate(self.probe, 1, "one", {})
        self.store.activate(self.probe, 3, "three", {})
        self.store.append(self.sample(3, revision=3))
        before = self.state()
        self.assertEqual(before["gap_count"], 2)
        self.store.append(self.sample(2, revision=3, status="UNHEALTHY", http_status=503))
        self.store.append(self.sample(1))
        self.store.append(self.sample(4, target_id="retired"))
        after = self.state()
        self.assertEqual(after["target_status"], before["target_status"])
        self.assertEqual(after["last_success_ms"], before["last_success_ms"])
        self.assertEqual(after["gap_count"], 0)
        self.assertEqual(self.store.activate(self.probe, 3, "three", {}), 4)
        for revision in (2, 4):
            with self.assertRaises(storage.Conflict) as conflict:
                self.store.append(self.sample(5, revision=revision))
            self.assertEqual(conflict.exception.code, "observation_conflict")

    def test_failed_commit_rolls_back_configuration_and_observation(self):
        self.store.activate(self.probe, 1, "one", {})
        sample = self.sample(1)
        with patch.object(pymysql.connections.Connection, "commit", side_effect=pymysql.OperationalError()):
            with self.assertRaises(storage.Unavailable):
                self.store.activate(self.probe, 2, "two", {})
            with self.assertRaises(storage.Unavailable):
                self.store.append(sample)
        self.assertEqual(self.store.activate(self.probe, 1, "one", {}), 0)
        self.assertEqual(self.state()["target_status"], {})
        self.cursor.execute("SELECT * FROM observations WHERE probe_id = %s", (self.probe,))
        self.assertIsNone(self.cursor.fetchone())
        self.store.append(sample)
        self.assertEqual(self.store.activate(self.probe, 2, "different", {}), 1)

    def test_lost_commit_reply_allows_exact_retry(self):
        self.store.activate(self.probe, 1, "one", {})
        sample = self.sample(1)
        commit = pymysql.connections.Connection.commit

        def lose_reply(connection):
            commit(connection)
            raise pymysql.OperationalError(2013, "Lost connection after commit")

        with patch.object(pymysql.connections.Connection, "commit", lose_reply):
            with self.assertRaises(storage.Unavailable):
                self.store.append(sample)
        self.assertEqual(self.state()["observation_count"], 1)
        self.store.append(sample)
        self.assertEqual(self.state()["observation_count"], 1)
        self.assertEqual(self.store.activate(self.probe, 1, "one", {}), 1)

    def test_shutdown_interrupts_an_unresponsive_database(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as idle:
            path = tmp + "/idle.sock"
            idle.bind(path)
            idle.listen(1)
            idle.settimeout(3)
            store = storage.Store(**(self.options | {"unix_socket": path}))
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(store.append, self.sample(1))
                stream, _ = idle.accept()
                with stream:
                    store.close()
                    with self.assertRaises(storage.Cancelled):
                        pending.result(timeout=1)

    def test_local_shutdown_interrupts_writes_but_does_not_mask_a_server_error(self):
        with self.store._connected() as stream:
            self.store.close()
            with self.assertRaises(storage.Cancelled):
                stream.sendall(b"x")

        store = storage.Store(**self.options)
        self.addCleanup(store.close)
        with self.assertRaises(storage.Unavailable) as failure:
            with store._transaction() as cursor:
                try:
                    cursor.execute("SIGNAL SQLSTATE '45000'")
                finally:
                    store.close()
        self.assertNotIsInstance(failure.exception, storage.Cancelled)

    def test_close_after_peer_failure_cannot_reclassify_the_socket_result(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as server:
            path = tmp + "/peer.sock"
            server.bind(path)
            server.listen(1)
            for direction in ("read", "write"):
                store = storage.Store(**(self.options | {"unix_socket": path}))
                with self.subTest(direction=direction), store._connected() as stream:
                    peer, _ = server.accept()
                    peer.close()

                    # Stop between the kernel result and its handling in Python.
                    def close_after_io(frame, event, method):
                        if event not in ("c_return", "c_exception") or method.__self__ is not stream:
                            return
                        if method.__name__ in ("recv_into", "send", "sendall"):
                            store.close()

                    previous = sys.getprofile()
                    try:
                        sys.setprofile(close_after_io)
                        if direction == "read":
                            self.assertEqual(stream.recv_into(bytearray(1)), 0)
                        else:
                            with self.assertRaises(BrokenPipeError):
                                stream.sendall(b"x")
                    finally:
                        sys.setprofile(previous)
                    self.assertTrue(store._closed)

    def test_partial_writes_resume_once_and_blocked_write_cancels(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as server:
            path = tmp + "/slow.sock"
            server.bind(path)
            server.listen(1)
            store = storage.Store(**(self.options | {"unix_socket": path}))
            with store._connected() as stream, ThreadPoolExecutor(max_workers=1) as pool:
                peer, _ = server.accept()
                with peer:
                    stream.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                    stream.settimeout(3)
                    peer.settimeout(3)
                    packet = bytes(range(251)) * 1024
                    sent = pool.submit(stream.sendall, packet)
                    with peer.makefile("rb") as reader:
                        self.assertEqual(reader.read(len(packet)), packet)
                    sent.result(timeout=1)
                    self.assertEqual(stream.gettimeout(), 3)

                    blocked = pool.submit(stream.sendall, packet)
                    self.assertEqual(peer.recv(1), packet[:1])
                    store.close()
                    with self.assertRaises(storage.Cancelled):
                        blocked.result(timeout=1)
                    self.assertEqual(stream.gettimeout(), 3)

    def test_real_socket_failure_does_not_report_success_or_expose_credentials(self):
        missing = self.options["unix_socket"] + ".missing"
        offline = storage.Store(**(self.options | {"unix_socket": missing}))
        self.addCleanup(offline.close)
        for operation in (offline.initialize, lambda: offline.activate(self.probe, 1, "one", {}),
                          lambda: offline.append(self.sample(1))):
            with self.assertRaises(storage.Unavailable) as failure:
                operation()
            self.assertNotIn(missing, str(failure.exception))
            self.assertNotIn(self.options["password"], str(failure.exception))
