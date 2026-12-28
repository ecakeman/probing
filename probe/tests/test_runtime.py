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

    def test_skips_and_timeouts_cannot_refresh_history(self):
        history = History({})
        for now, status, expected in ((1, "HEALTHY", "FRESH"), (5, "UNHEALTHY", "FRESH"),
                                      (6, "UNAVAILABLE", "FRESH"), (15, "SKIPPED", "STALE"),
                                      (0, "UNAVAILABLE", "STALE")):
            state = history.record(dict(observed_ms=now, status=status, stale_ms=10), now)
            self.assertEqual(state["last_success_ms"], 1)
            self.assertEqual(state["freshness"], expected)
        self.assertEqual(state["last_valid_status"], "UNHEALTHY")
