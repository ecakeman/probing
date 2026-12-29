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
import storage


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
                      "mysql": dict(unix_socket=str(root / "db.sock"), user="local", database="test")}

    def save(self):
        for path, value in ((self.args.config, self.candidate), (self.args.policy[0], self.policy),
                            (self.args.local[0], self.local)):
            path.write_text(json.dumps(value), encoding="utf-8")
        return self.args.policy[0], self.args.config, self.args.local[0]

    def test_hash_covers_approved_execution_plan_not_credentials(self):
        first, digest, _ = bindings(*self.save())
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

    def test_startup_database_outage_does_not_schedule_or_sample(self):
        self.save()
        for initialize in (True, False):
            with self.subTest(initialize=initialize):
                self.args.init_db = initialize
                with (patch.dict(os.environ, {"PROBING_MYSQL_PASSWORD": "fixture"}),
                      patch("storage.Store") as store_class, patch("runtime.watch") as watch,
                      patch("sys.stdout", new_callable=io.StringIO) as output):
                    store = store_class.return_value
                    failure = store.initialize if initialize else store.activate
                    failure.side_effect = storage.Unavailable()
                    self.assertEqual(serve(self.args), 1)

                self.assertEqual(json.loads(output.getvalue()), {
                    "event": "startup", "status": "DB_DEGRADED", "activated": None,
                })
                if initialize:
                    store.initialize.assert_called_once_with()
                    store.activate.assert_not_called()
                else:
                    store.initialize.assert_not_called()
                    store.activate.assert_called_once()
                store.close.assert_called_once_with()
                watch.assert_not_called()
        self.args.init_db = True

    def test_delayed_health_and_last_valid_failure_in_default_output(self):
        history = History({})
        late = history.record(dict(observed_ms=100, status="HEALTHY", stale_ms=500), 2100)
        self.assertEqual((late["last_success_ms"], late["freshness"]), (100, "STALE"))
        history.record(dict(observed_ms=2200, status="UNHEALTHY", stale_ms=500), 2200)
        sample = dict(observed_ms=2300, status="UNAVAILABLE", stale_ms=500)
        event = dict(event="observation", target_id="api", observation_id="test", sequence=3,
                     reason="timeout", database="OK", unconfirmed=0, **sample, **history.record(sample, 2300))
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            report(event, False)
        self.assertIn("UNAVAILABLE (timeout)", output.getvalue())
        self.assertIn("最近有效 UNHEALTHY", output.getvalue())
        self.assertIn("最近成功时间(ms) 100", output.getvalue())

    def test_skipped_reason_is_preserved_in_text_and_json_output(self):
        history = History({})
        previous = history.record(dict(observed_ms=1000, status="HEALTHY", stale_ms=10_000), 1000)
        for sequence, reason in enumerate(("target_busy", "concurrency_limit"), 2):
            sample = dict(event="observation", target_id="api", observation_id=f"skip-{sequence}",
                          sequence=sequence, status="SKIPPED", reason=reason, http_status=None,
                          duration_ms=0, observed_ms=2000 + sequence, stale_ms=10_000)
            state = history.record(sample, sample["observed_ms"])
            self.assertEqual(state, previous | {"freshness": "FRESH"})
            event = sample | state | {"database": "OK", "unconfirmed": 0}
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                report(event, False)
            self.assertIn(f"SKIPPED ({reason})", output.getvalue())
            self.assertIn("最近有效 HEALTHY", output.getvalue())
            self.assertIn("最近成功时间(ms) 1000", output.getvalue())
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                report(event, True)
            parsed = json.loads(output.getvalue())
            self.assertEqual((parsed["status"], parsed["reason"], parsed["http_status"],
                              parsed["duration_ms"], parsed["last_valid_status"],
                              parsed["last_success_ms"]),
                             ("SKIPPED", reason, None, 0, "HEALTHY", 1000))

    def test_skips_and_timeouts_cannot_refresh_history(self):
        history = History({})
        for now, status, reason, expected in ((1, "HEALTHY", "http_ok", "FRESH"),
                                              (5, "UNHEALTHY", "http_status", "FRESH"),
                                              (6, "UNAVAILABLE", "timeout", "FRESH"),
                                              (15, "SKIPPED", "target_busy", "STALE"),
                                              (16, "SKIPPED", "concurrency_limit", "STALE"),
                                              (0, "UNAVAILABLE", "timeout", "STALE")):
            state = history.record(dict(observed_ms=now, status=status, reason=reason, stale_ms=10), now)
            self.assertEqual(state["last_success_ms"], 1)
            self.assertEqual(state["freshness"], expected)
        self.assertEqual(state["last_valid_status"], "UNHEALTHY")
