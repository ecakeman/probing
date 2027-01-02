"""Exercise the preflight CLI from either source or the archive built by CI."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import capabilities
from config import load_policy, validate
from diagnose import diagnose

APP = Path(capabilities.__file__).resolve().parent
SECRET = "PRIVATE_SENTINEL_DO_NOT_PRINT"


class ProbeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.policy = self.root / "policy.json"
        self.config = self.root / "candidate.json"
        self.grant = {"target_id": "health-1", "service_id": "api", "provider": "http",
                      "min_interval_ms": 5000, "max_timeout_ms": 2000, "max_evidence_bytes": 512}
        self.request = {"target_id": "health-1", "provider": "http", "interval_ms": 5000,
                        "timeout_ms": 2000, "evidence_bytes": 512}
        self.policy_doc = {"schema_version": 1, "targets": [self.grant]}
        self.config_doc = {"schema_version": 1, "revision": 7, "targets": [self.request]}
        self.save()

    def save(self):
        self.policy.write_text(json.dumps(self.policy_doc), encoding="utf-8")
        self.config.write_text(json.dumps(self.config_doc), encoding="utf-8")

    def cli(self, *args, exit_code=0, as_json=True):
        cmd = [sys.executable, "-I", "-S", "-B", "-Werror", str(APP), *args]
        if as_json:
            cmd.append("--json")
        proc = subprocess.run(cmd, cwd=self.root, capture_output=True, timeout=5, encoding="utf-8")
        self.assertNotIn(SECRET, proc.stdout + proc.stderr)
        self.assertNotIn(str(self.root), proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, exit_code, proc.stderr)
        if as_json:
            self.assertEqual(proc.stderr, "")
            return json.loads(proc.stdout)
        return proc.stdout, proc.stderr

    def reject(self, code, field):
        error = self.cli("validate", self.config, "--policy", self.policy, exit_code=2)
        self.assertEqual((error["status"], error["code"], error["field"]), ("rejected", code, field))
        self.assertNotIn("targets", error)

    def test_authorized_exact_limits_and_read_only(self):
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        result = self.cli("validate", self.config, "--policy", self.policy)
        self.assertEqual(result["status"], "validated")
        self.assertEqual(result["revision"], 7)
        self.assertIs(result["activated"], False)
        self.assertEqual(result["targets"], [{"target_id": "health-1", "service_id": "api",
                                             "provider": "http", "budget": {"interval_ms": 5000,
                                             "timeout_ms": 2000, "evidence_bytes": 512}}])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})
        output, errors = self.cli("validate", self.config, "--policy", self.policy, as_json=False)
        self.assertIn("未激活", output)
        self.assertIn("api/health-1", output)
        self.assertEqual(errors, "")

    def test_json_after_end_of_options_is_a_filename(self):
        filename = self.root / "--json"
        filename.write_bytes(self.config.read_bytes())
        args = ("validate", "--policy", self.policy, "--", filename.name)
        output, errors = self.cli(*args, as_json=False)
        self.assertIn("未激活", output)
        self.assertEqual(errors, "")
        filename.write_text(SECRET, encoding="utf-8")
        for invocation in (args, ("validate", "--", filename.name)):
            with self.subTest(args=invocation):
                output, errors = self.cli(*invocation, as_json=False, exit_code=2)
                self.assertEqual(output, "")
                self.assertTrue(errors)
                output, errors = self.cli("validate", "--json", *invocation[1:], as_json=False, exit_code=2)
                self.assertEqual(json.loads(output)["status"], "rejected")
                self.assertEqual(errors, "")

    def test_no_network_or_database_calls(self):
        # Exercise all operations in-process under guards, including dependency declarations.
        self.policy_doc["configured_dependencies"] = ["mysql", "smtp"]
        self.save()
        with (patch("socket.socket", side_effect=AssertionError),
              patch("socket.getaddrinfo", side_effect=AssertionError),
              patch("sqlite3.connect", side_effect=AssertionError),
              patch("subprocess.Popen", side_effect=AssertionError)):
            policy = load_policy(self.policy)
            self.assertTrue(validate(self.config, policy)["offline"])
            self.assertEqual(diagnose(policy.configured)["checks"],
                             {"mysql": "not_checked", "smtp": "not_checked"})

    def test_capability_and_diagnostic_scope(self):
        caps = self.cli("capabilities")
        output, err = self.cli("capabilities", as_json=False)
        self.assertEqual(err, "")
        self.assertIn(f"格式版本 {caps['schema_version']}", output)
        self.assertIn(caps["version"], output)
        self.assertEqual(caps["validation_providers"], ["http", "https"])
        self.assertEqual(caps["sampling_providers"], ["http", "https"])
        self.assertEqual(caps["sampling_scope"], "loopback_only")
        self.assertTrue(caps["offline"])
        result = self.cli("diagnose")
        self.assertEqual(result["version"], caps["version"])
        self.assertEqual(result["scope"], "local_preflight")
        self.assertEqual(result["checks"], {"mysql": "not_configured", "smtp": "not_configured"})
        self.policy_doc["configured_dependencies"] = ["smtp"]
        self.save()
        configured = self.cli("diagnose", "--policy", self.policy)
        self.assertEqual(configured["checks"], {"mysql": "not_configured", "smtp": "not_checked"})
        self.assertNotIn("targets", configured)
        with patch("diagnose.os.uname") as system:
            system.return_value.machine = "other"
            self.assertEqual(diagnose()["status"], "unsupported_runtime")

    def test_invalid_candidates(self):
        for key, value, code in (
            ("provider", "tcp", "unsupported_provider"), ("target_id", "unlisted", "not_allowed"),
            ("target_id", "../invalid", "invalid_id"), ("interval_ms", 4999, "out_of_range"),
            ("timeout_ms", 2001, "out_of_range"), ("evidence_bytes", 513, "out_of_range"),
            ("timeout_ms", 0, "out_of_range"), ("evidence_bytes", -1, "out_of_range"),
            ("timeout_ms", True, "invalid_type"), ("interval_ms", "5000", "invalid_type"),
        ):
            with self.subTest(key=key, value=value):
                self.config_doc["targets"] = [{**self.request, key: value}]
                self.save()
                self.reject(code, "config.targets[0]." + key)
        self.grant["max_timeout_ms"] = self.request["interval_ms"]
        self.request["timeout_ms"] = self.request["interval_ms"]
        self.config_doc["targets"] = [self.request]
        self.save()
        self.reject("out_of_range", "config.targets[0].timeout_ms")

    def test_budget_errors_do_not_disclose_either_input(self):
        for key, candidate, limit, direction in (
            ("timeout_ms", 2001, 2000, "超过"), ("interval_ms", 4999, 5000, "低于"),
            ("evidence_bytes", 513, 512, "超过"),
        ):
            with self.subTest(key=key):
                self.config_doc["targets"] = [{**self.request, key: candidate}]
                self.save()
                args = ("validate", self.config, "--policy", self.policy)
                error = self.cli(*args, exit_code=2)
                out, err = self.cli(*args, exit_code=2, as_json=False)
                self.assertEqual(out, "")
                for text in (json.dumps(error, ensure_ascii=False), err):
                    self.assertIn(direction, text)
                    self.assertIn("config.targets[0]." + key, text)
                    self.assertNotIn(str(candidate), text)
                    self.assertNotIn(str(limit), text)

    def test_no_partial_approval_or_policy_override(self):
        self.config_doc["targets"].append({**self.request, "target_id": SECRET})
        self.save()
        self.reject("not_allowed", "config.targets[1].target_id")
        self.config_doc["targets"][1] = self.request
        self.save()
        self.reject("duplicate_target", "config.targets[1].target_id")
        self.config_doc["policy"] = self.policy_doc
        self.save()
        self.reject("unknown_field", "config")
        self.config_doc.pop("policy")
        self.request["trust_root"] = "/candidate/ca.pem"
        self.save()
        self.reject("unknown_field", "config.targets[0]")

    def test_bad_policy_rejected_before_use(self):
        for key, value, code, field in (
            ("targets", [self.grant] * 2, "duplicate_target", "targets[1].target_id"),
            ("targets", [], "invalid_targets", "targets"),
            ("targets", [{**self.grant, "min_interval_ms": 0}], "out_of_range",
             "targets[0].min_interval_ms"),
            ("configured_dependencies", [[SECRET]], "invalid_dependencies", "configured_dependencies"),
            ("schema_version", True, "unsupported_schema", "schema_version"),
        ):
            with self.subTest(key=key):
                self.policy.write_text(json.dumps({**self.policy_doc, key: value}), encoding="utf-8")
                self.reject(code, "policy." + field)

    def test_sensitive_errors_and_arguments(self):
        self.request[SECRET] = SECRET
        self.save()
        self.reject("unknown_field", "config.targets[0]")
        out, err = self.cli("validate", self.config, "--policy", self.policy,
                            as_json=False, exit_code=2)
        self.assertEqual(out, "")
        self.assertIn("unknown_field", err)
        for args in ((SECRET,), ("validate", SECRET), ("diagnose", "--" + SECRET),
                     ("validate", self.config, "--policy", self.policy, "--policy", SECRET)):
            self.assertEqual(self.cli(*args, exit_code=2)["code"], "usage")

    def test_strict_bounded_inputs(self):
        for raw in (b'{', b'{}{}', b'\xff', b'{"a":1,"a":2}', b'NaN', b'1e3',
                    b'9' * 5000):
            self.config.write_bytes(raw)
            self.reject("invalid_json", "config")
        # The parser's recursion limit varies; neither outcome can accept the input.
        self.config.write_bytes(b'[' * 2000 + b']' * 2000)
        error = self.cli("validate", self.config, "--policy", self.policy, exit_code=2)
        self.assertIn(error["code"], ("invalid_json", "invalid_type"))
        self.assertEqual(error["field"], "config")
        self.config.write_bytes(b' ' * 65537)
        self.reject("too_large", "config")
        self.config_doc["targets"] = [self.request] * 65
        self.save()
        self.reject("invalid_targets", "config.targets")
        self.config_doc.pop("revision")
        self.save()
        self.reject("missing_field", "config.revision")

    def test_missing_and_nonregular_files(self):
        self.config.unlink()
        self.reject("unreadable", "config")
        self.config.symlink_to(self.policy)
        self.reject("unreadable", "config")
        self.config.unlink()
        os.mkfifo(self.config)
        self.reject("unreadable", "config")
        self.policy.unlink()
        self.reject("unreadable", "policy")
