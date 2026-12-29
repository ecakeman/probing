"""Exercise the boundary between offline validation and an active schedule."""

import io
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from config import Rejected
from runtime import History, bindings, report, serve


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.args = SimpleNamespace(config=root / "candidate", policy=[root / "policy"],
                                    local=[root / "local"], init_db=True, json=True)
        target = {"target_id": "api", "provider": "http"}
        self.policy = {"schema_version": 1, "configured_dependencies": ["mysql"], "targets": [
            target | dict(service_id="billing", min_interval_ms=1000, max_timeout_ms=500,
                          max_evidence_bytes=0)]}
        self.candidate = {"schema_version": 1, "revision": 4, "targets": [
            target | dict(interval_ms=1000, timeout_ms=400, evidence_bytes=0)]}
        self.endpoint = dict(target_id="api", service_id="billing", port=8000, path="/ready",
                             healthy_code=200, stale_ms=2000)
        self.local = {"schema_version": 1, "probe_id": "runtime-test", "targets": [self.endpoint],
                      "journal": dict(path=str(root / "recovery.db"), max_bytes=65536, ttl_ms=60000),
                      "mysql": dict(unix_socket=str(root / "db.sock"), user="local", database="test")}

    def save(self):
        for path, value in ((self.args.config, self.candidate), (self.args.policy[0], self.policy),
                            (self.args.local[0], self.local)):
            path.write_text(json.dumps(value), encoding="utf-8")
        return self.args.policy[0], self.args.config, self.args.local[0]

    def test_hash_covers_approved_execution_plan_not_credentials(self):
        first, digest, _, _ = bindings(*self.save())
        self.assertNotIn("mysql", first)
        self.local["mysql"]["user"] = "other"
        self.assertEqual(bindings(*self.save())[1], digest)
        self.endpoint["port"] += 1
        self.assertNotEqual(bindings(*self.save())[1], digest)
        self.endpoint["port"] -= 1
        self.candidate["targets"][0]["interval_ms"] += 1
        self.assertNotEqual(bindings(*self.save())[1], digest)

    def test_invalid_bindings_fail_before_database_or_http(self):
        with patch("storage.Store") as store, patch("http_provider.check") as check:
            for mutation in ({"path": "http://invalid/"}, {"path": "//host"}, {"path": "/../a"},
                             {"path": "/health?a"}, {"host": "other"}, {"service_id": "other"},
                             {"target_id": "other"}, {"healthy_code": 503}, {"stale_ms": 0},
                             {"port": True}, {"port": 65536}, {"port": 0}):
                with self.subTest(mutation=mutation), self.assertRaises(Rejected):
                    self.local["targets"] = [self.endpoint | mutation]
                    self.save()
                    serve(self.args)
            self.local["targets"] = [self.endpoint]
            self.policy["configured_dependencies"] = []
            with self.assertRaisesRegex(Rejected, "MySQL"):
                bindings(*self.save())
            store.assert_not_called()
            check.assert_not_called()

    def test_single_instance_and_missing_secret(self):
        self.save()
        with patch.dict(os.environ, {"PROBING_MYSQL_PASSWORD": ""}), patch("storage.Store") as store:
            with self.assertRaises(Rejected) as rejection:
                serve(self.args)
            self.assertEqual(rejection.exception.code, "missing_secret")
            os.environ["PROBING_MYSQL_PASSWORD"] = "fixture"
            with socket.socket(socket.AF_UNIX) as held:
                held.bind("\0probing.runtime-test")
                with self.assertRaises(Rejected) as rejection:
                    serve(self.args)
            self.assertEqual(rejection.exception.code, "already_running")
            store.assert_not_called()

    def test_replay_cannot_overwrite_a_newer_health_result(self):
        history = History({"last_valid_sequence": 8, "last_valid_status": "UNHEALTHY",
                           "last_valid_ms": 800, "last_success_sequence": 5, "last_success_ms": 500})
        for sequence in (7, 1):
            info = history.record(dict(sequence=sequence, status="HEALTHY", observed_ms=sequence * 100,
                                       stale_ms=1000), 900)
            self.assertEqual(info["last_valid_status"], "UNHEALTHY")
            self.assertEqual(info["last_success_ms"], 700)

    def test_recovery_settings_fail_before_activation(self):
        settings = self.local["journal"]
        for change in ({"path": "relative.db"}, {"max_bytes": 65535}, {"ttl_ms": 0},
                       {"ttl_ms": True}, {"max_bytes": 2**31}, {"other": 1}):
            with self.subTest(change=change), self.assertRaises(Rejected):
                self.local["journal"] = settings | change
                bindings(*self.save())

    def test_delayed_health_and_last_valid_failure_in_default_output(self):
        history = History({})
        late = history.record(dict(sequence=1, observed_ms=100, status="HEALTHY", stale_ms=500), 2100)
        self.assertEqual((late["last_success_ms"], late["freshness"]), (100, "STALE"))
        history.record(dict(sequence=2, observed_ms=2200, status="UNHEALTHY", stale_ms=500), 2200)
        sample = dict(sequence=3, observed_ms=2300, status="UNAVAILABLE", stale_ms=500)
        event = dict(event="observation", target_id="api", observation_id="test", committed=True,
                     reason="timeout", database="OK", unconfirmed=0, **sample, **history.record(sample, 2300))
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            report(event, False)
        self.assertIn("UNAVAILABLE (timeout)", output.getvalue())
        self.assertIn("最近有效 UNHEALTHY", output.getvalue())
        self.assertIn("最近成功时间(ms) 100", output.getvalue())

    def test_skips_and_timeouts_cannot_refresh_history(self):
        history = History({})
        for now, status, expected in ((1, "HEALTHY", "FRESH"), (5, "UNHEALTHY", "FRESH"),
                                      (6, "UNAVAILABLE", "FRESH"), (15, "SKIPPED", "STALE"),
                                      (0, "UNAVAILABLE", "STALE")):
            state = history.record(dict(sequence=now + 1, observed_ms=now, status=status, stale_ms=10), now)
            self.assertEqual(state["last_success_ms"], 1)
            self.assertEqual(state["freshness"], expected)
        self.assertEqual(state["last_valid_status"], "UNHEALTHY")

    def test_stalled_mysql_cannot_block_local_admission(self):
        import asyncio
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from journal import Journal
        import runtime
        import storage

        blocked, release = threading.Event(), threading.Event()

        class BlockedStore:
            def append(self, sample):
                blocked.set()
                release.wait(4)
                raise storage.Unavailable()

            def close(self):
                release.set()

        async def schedule(targets, emit, stop):
            result = dict(status="HEALTHY", reason="http_ok", http_status=200, duration_ms=0,
                          observed_ms=runtime.now_ms())
            try:
                await asyncio.wait_for(emit(targets[0], runtime.now_ms(), result), 1)
                self.assertTrue(await asyncio.to_thread(blocked.wait, 1))
                await asyncio.wait_for(emit(targets[0], runtime.now_ms(), result), 1)
            finally:
                stop.set()

        with ThreadPoolExecutor(max_workers=1) as pool, patch("scheduler.run", schedule):
            journal = pool.submit(Journal, probe_id="runtime-test", **self.local["journal"]).result()
            try:
                config = dict(targets=[self.endpoint], probe_id="runtime-test", revision=4)
                events = []
                asyncio.run(runtime.watch(config, 0, {}, BlockedStore(), events.append, journal, pool))
                self.assertEqual(pool.submit(journal.stats, runtime.now_ms()).result()["pending"], 2)
                self.assertFalse(any(event.get("committed") for event in events))
            finally:
                pool.submit(journal.close).result()

    def test_journal_failure_stops_service_and_reports_possible_gap(self):
        from journal import JournalError

        self.save()
        for as_json in (True, False):
            self.args.json = as_json
            with (patch.dict(os.environ, PROBING_MYSQL_PASSWORD="not-in-report"),
                  patch("journal.Journal", side_effect=JournalError("disk_full")),
                  patch("storage.Store") as store, patch("sys.stdout", new_callable=io.StringIO) as out):
                self.assertEqual(serve(self.args), 1)
                store.return_value.activate.assert_not_called()
                self.assertNotIn("not-in-report", out.getvalue())
                if as_json:
                    event = json.loads(out.getvalue())
                    self.assertEqual(event["status"], "JOURNAL_ERROR")
                    self.assertIs(event["possible_gap"], True)
                else:
                    self.assertIn("可能有数据缺口", out.getvalue())
