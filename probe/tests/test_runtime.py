"""Exercise the boundary between offline validation and an active schedule."""

from contextlib import closing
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
import journal
from runtime import History, bindings, now_ms, report, serve
from scheduler import run as run_scheduler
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

    def test_https_binding_keeps_loopback_authority_outside_candidate(self):
        self.policy["targets"][0]["provider"] = "https"
        self.candidate["targets"][0]["provider"] = "https"
        config, digest, _, _ = bindings(*self.save())
        self.assertEqual(config["targets"][0]["provider"], "https")
        self.assertEqual(config["targets"][0]["port"], self.endpoint["port"])
        self.assertNotIn("trust_root", config["targets"][0])
        self.local["targets"][0]["trust_root"] = "/candidate/ca.pem"
        with self.assertRaises(Rejected):
            bindings(*self.save())
        self.assertEqual(len(digest), 64)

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
                event = json.loads(output.getvalue())
                health = event.pop("health")
                self.assertEqual(event, {"event": "startup", "status": "DB_DEGRADED", "activated": None})
                self.assertEqual(health["phase"], "FAILED")
                self.assertEqual(health["database"], "DB_DEGRADED")
                self.assertIsNone(health["active_revision"])
                self.assertEqual(health["db_retry_count"], 0)
                if initialize:
                    store.initialize.assert_called_once_with()
                    store.activate.assert_not_called()
                else:
                    store.initialize.assert_not_called()
                    store.activate.assert_called_once()
                store.close.assert_called_once_with()
                watch.assert_not_called()
        self.args.init_db = True

    def test_history_outage_survives_journal_close_failure(self):
        self.save()
        close = journal.Journal.close

        def fail_close(queue):
            close(queue)
            raise journal.JournalError("journal_io")

        for as_json in (True, False):
            with (self.subTest(as_json=as_json), patch.dict(os.environ, PROBING_MYSQL_PASSWORD="fixture"),
                  patch("storage.Store") as factory, patch("runtime.watch") as watch,
                  patch.object(journal.Journal, "close", fail_close),
                  patch("sys.stdout", new_callable=io.StringIO) as output):
                self.args.json = as_json
                store = factory.return_value
                store.activate.return_value = 0
                store.history.side_effect = storage.Unavailable()
                self.assertEqual(serve(self.args), 1)
                store.history.assert_called_once_with("runtime-test", 4)
                watch.assert_not_called()
                if as_json:
                    error = json.loads(output.getvalue())
                    self.assertEqual((error["status"], error["reason"]), ("JOURNAL_ERROR", "journal_io"))
                    self.assertIs(error["possible_gap"], True)
                    h = error["health"]
                    self.assertEqual((h["phase"], h["database"], h["active_revision"]), ("FAILED", "DB_DEGRADED", 4))
                else:
                    error, health = output.getvalue().splitlines()
                    self.assertIn("JOURNAL_ERROR journal_io", error)
                    self.assertIn("可能有数据缺口", error)
                    self.assertTrue(health.startswith("Probe FAILED"))
                    self.assertIn("MySQL DB_DEGRADED", health)

    def test_startup_blocked_conflict_stops_before_activation_or_http(self):
        from journal import JournalError

        self.save()
        with (patch.dict(os.environ, {"PROBING_MYSQL_PASSWORD": "fixture"}),
              patch("journal.Journal") as journal_class, patch("storage.Store") as store_class,
              patch("runtime.watch") as watch, patch("sys.stdout", new_callable=io.StringIO) as output):
            journal_class.return_value.blocked_info.return_value = {"sequence": 4,
                                                                       "observation_id": "blocked-id",
                                                                       "reason": "observation_conflict"}
            self.assertEqual(serve(self.args), 1)
        event = json.loads(output.getvalue())
        self.assertEqual((event["status"], event["reason"], event["possible_gap"]),
                         ("FAILED", "blocked_observation_conflict", False))
        store_class.return_value.initialize.assert_not_called()
        store_class.return_value.activate.assert_not_called()
        watch.assert_not_called()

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
                     accepted_by_journal=True,
                     reason="timeout", database="OK", unconfirmed=0, **sample, **history.record(sample, 2300))
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            report(event, False)
        self.assertIn("UNAVAILABLE (timeout)", output.getvalue())
        self.assertIn("最近有效 UNHEALTHY", output.getvalue())
        self.assertIn("最近成功时间(ms) 100", output.getvalue())

    def test_skipped_reason_is_preserved_in_text_and_json_output(self):
        history = History({})
        previous = history.record(dict(sequence=1, observed_ms=1000, status="HEALTHY", stale_ms=10_000), 1000)
        for sequence, reason in enumerate(("target_busy", "concurrency_limit"), 2):
            sample = dict(event="observation", target_id="api", observation_id=f"skip-{sequence}",
                          sequence=sequence, status="SKIPPED", reason=reason, http_status=None,
                          duration_ms=0, observed_ms=2000 + sequence, stale_ms=10_000)
            state = history.record(sample, sample["observed_ms"])
            self.assertEqual(state, previous | {"freshness": "FRESH"})
            event = sample | state | {"database": "OK", "unconfirmed": 0,
                                     "committed": True, "accepted_by_journal": True}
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
            state = history.record(dict(sequence=now + 1, observed_ms=now, status=status, reason=reason, stale_ms=10), now)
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

        async def schedule(targets, emit, stop, *, health):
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
                  patch("journal.Journal", side_effect=JournalError("capacity_too_small")),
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

    def run_service(self, schedule, append, *, identity=None, ttl_ms=60_000, verify=None):
        self.local["journal"]["ttl_ms"] = ttl_ms
        self.save()
        with (patch.dict(os.environ, PROBING_MYSQL_PASSWORD="not-in-audit"),
              patch("storage.Store") as store, patch("scheduler.run", schedule),
              patch("sys.stdout", new_callable=io.StringIO) as out,
              patch("sys.stderr", new_callable=io.StringIO) as audit):
            store.return_value.activate.return_value = 0
            store.return_value.history.return_value = {}
            store.return_value.append.side_effect = append
            store.return_value.verify.side_effect = verify or storage.Unavailable()
            if identity:
                with patch("runtime.uuid.uuid4", return_value=identity):
                    result = serve(self.args)
            else:
                result = serve(self.args)
            lines = out.getvalue().splitlines()
            return result, [json.loads(line) for line in lines] if self.args.json else lines, audit.getvalue()

    @staticmethod
    async def submit(emit, target):
        await emit(target, 1000, dict(status="HEALTHY", reason="http_ok", http_status=200,
                                      duration_ms=1, observed_ms=1001))

    def test_online_recovery_distinguishes_verification_from_resubmission(self):
        import asyncio
        import threading

        real_ack = journal.Journal.ack
        for same in (True, False):
            with self.subTest(same=same):
                self.local["journal"]["path"] += "-next"
                complete = threading.Event()
                attempts = []

                def append(row):
                    attempts.append(row)
                    if len(attempts) == 1:
                        raise storage.Unavailable()

                def ack(queue, row):
                    real_ack(queue, row)
                    complete.set()

                async def schedule(targets, emit, stop, *, health):
                    await self.submit(emit, targets[0])
                    self.assertTrue(await asyncio.to_thread(complete.wait, 3))
                    stop.set()

                with patch.object(journal.Journal, "ack", ack):
                    code, events, _ = self.run_service(schedule, append, verify=lambda _: same)
                self.assertEqual(code, 0)
                self.assertEqual(attempts, [attempts[0]] * (1 if same else 2))
                initial, = [e for e in events if e["event"] == "observation"]
                self.assertIs(initial["committed"], False)
                self.assertEqual(initial["database"], "DB_DEGRADED")
                replay, = [e for e in events if e["event"] == "replay"]
                for key in ("observation_id", "sequence", "revision"):
                    self.assertEqual(replay[key], initial[key])
                self.assertEqual(replay["action"], "verified" if same else "resubmitted")
                self.assertEqual(replay["delivery"]["action"], "verified" if same else "submitted")
                self.assertIs(replay["verified_only"], same)
                self.assertIs(replay["committed"], True)
                self.assertIs(replay["journal_acked"], True)
                self.assertEqual(replay["health"]["db_retry_count"], int(not same))
                self.assertEqual(replay["journal"]["pending"], 0)
                with patch("sys.stdout", new_callable=io.StringIO) as out:
                    report(replay, False)
                self.assertIn("已确认原记录" if same else "已补交", out.getvalue())

    def test_degraded_observation_shows_backoff_before_recovery_gets_display_lock(self):
        import asyncio
        import threading
        import runtime

        for doc in (self.policy, self.candidate, self.local):
            doc["targets"] = [doc["targets"][0] | dict(target_id=str(i)) for i in range(4)]
        failed, entering, selected = threading.Event(), threading.Event(), threading.Event()
        replay, put = runtime.replay_one, journal.Journal.put

        def delayed_failure(*args, **kwargs):
            try:
                return replay(*args, **kwargs)
            except storage.Unavailable:
                failed.set()
                self.assertTrue(entering.wait(2))
                raise

        def concurrent_put(queue, row, now):
            if row["sequence"] == 2:
                entering.set()
                self.assertTrue(selected.wait(2))
            return put(queue, row, now)

        def choose(low, high):
            selected.set()
            return low

        async def schedule(targets, emit, stop, *, health):
            await self.submit(emit, targets[0])
            self.assertTrue(await asyncio.to_thread(failed.wait, 2))
            await self.submit(emit, targets[1])

        with (patch("runtime.replay_one", delayed_failure), patch("runtime.random.uniform", choose),
              patch.object(journal.Journal, "put", concurrent_put)):
            code, events, audit = self.run_service(schedule, storage.Unavailable())
        self.assertEqual((code, audit), (0, ""))
        first = events[1]
        self.assertEqual((first["status"], first["database"], first["committed"]),
                         ("HEALTHY", "DB_DEGRADED", False))
        self.assertEqual(first["health"]["retry_ms"], 250)

    def test_first_write_of_a_row_queued_during_backoff_is_not_a_resubmission(self):
        import asyncio

        real_ack = journal.Journal.ack
        for same, fail_second_ack in ((True, False), (False, False), (False, True)):
            with self.subTest(same=same, fail_second_ack=fail_second_ack):
                self.local["journal"]["path"] += "-next"
                degraded, drained = asyncio.Event(), asyncio.Event()
                writes, checks = [], []

                def append(row):
                    writes.append(row)
                    if len(writes) == 1:
                        raise storage.Unavailable()

                def verify(row):
                    checks.append(row)
                    return same

                def ack(queue, row):
                    if fail_second_ack and row["sequence"] == 2:
                        raise journal.JournalError("journal_io")
                    real_ack(queue, row)

                def capture(event, as_json):
                    report(event, as_json)
                    if event["event"] == "recovery" and event["status"] == "DB_DEGRADED":
                        degraded.set()
                    if event["event"] == "replay" and event["sequence"] == 2:
                        drained.set()

                async def schedule(targets, emit, stop, *, health):
                    await self.submit(emit, targets[0])
                    await asyncio.wait_for(degraded.wait(), 3)
                    await self.submit(emit, targets[0])
                    await asyncio.wait_for(drained.wait(), 3)
                    stop.set()

                with patch("runtime.report", capture), patch.object(journal.Journal, "ack", ack):
                    code, events, _ = self.run_service(schedule, append, verify=verify)
                self.assertEqual(code, int(fail_second_ack))
                a, b, first, second = [e for e in events if e["event"] in ("observation", "replay")]
                self.assertEqual([e["sequence"] for e in (a, b, first, second)], [1, 2, 1, 2])
                self.assertNotEqual(a["observation_id"], b["observation_id"])
                self.assertEqual(checks, [writes[0]])
                self.assertEqual([r["sequence"] for r in writes], [1, 2] if same else [1, 1, 2])
                if not same:
                    self.assertEqual(writes[0], writes[1])
                for original, row, replay in ((a, writes[0], first), (b, writes[-1], second)):
                    self.assertEqual(original["event"], "observation")
                    self.assertIs(original["accepted_by_journal"], True)
                    self.assertIs(original["committed"], False)
                    self.assertEqual(original["database"], "DB_DEGRADED")
                    self.assertEqual(len(row), 13)
                    self.assertEqual(row, {key: original[key] for key in row})
                    self.assertEqual(replay["event"], "replay")
                    for key in ("observation_id", "sequence", "revision"):
                        self.assertEqual(replay[key], original[key])
                    self.assertIs(replay["committed"], True)
                    self.assertEqual(replay["health"]["database"], "OK")
                self.assertIs(first["journal_acked"], True)
                self.assertIs(second["journal_acked"], not fail_second_ack)
                self.assertEqual(second["journal"]["pending"], int(fail_second_ack))
                if fail_second_ack:
                    self.assertIs(second["delivery"]["ack_failed"], True)
                    self.assertEqual(events[-1]["status"], "JOURNAL_ERROR")
                    self.assertIs(events[-1]["possible_gap"], True)
                    self.assertEqual(events[-1]["health"]["db_retry_count"], 1)
                with patch("sys.stdout", new_callable=io.StringIO) as out:
                    report(second, False)
                self.assertEqual(out.getvalue().splitlines()[0],
                                 f"积压记录已首次写入 #2 配置版本 4 · {b['observation_id']}")
                self.assertEqual(first["action"], "verified" if same else "resubmitted")
                self.assertIs(first["verified_only"], same)
                self.assertEqual(second["action"], "first_write")
                self.assertIs(second["verified_only"], False)
                self.assertEqual(first["delivery"]["action"], "verified" if same else "submitted")
                self.assertEqual(second["delivery"]["action"], "written")
                self.assertEqual(first["health"]["db_retry_count"], int(not same))
                self.assertEqual(second["health"]["db_retry_count"], int(not same))

    def test_indeterminate_delivery_during_backoff_stays_protected_past_ttl(self):
        import asyncio
        import storage

        async def schedule(targets, emit, stop, *, health):
            await self.submit(emit, targets[0])
            await asyncio.sleep(0.1)
            clock[0] += 200
            await asyncio.sleep(0.6)
            stop.set()

        # Use a controllable clock; do not let a host UTC adjustment hide expiry.
        clock = [10_000]

        def unavailable(sample):
            clock[0] += 1
            raise storage.Unavailable()

        def now():
            return clock[0]

        with patch("runtime.now_ms", now):
            code, events, _ = self.run_service(schedule, unavailable, ttl_ms=100)
        self.assertEqual(code, 0)
        self.assertEqual(events[-1]["journal"]["expired_count"], 0)
        self.assertEqual(events[-1]["journal"]["pending"], 1)
        self.assertEqual(events[-1]["status"], "DB_DEGRADED")

    def test_journal_collision_audited_at_cli_without_payload(self):
        import storage

        async def schedule(targets, emit, stop, *, health):
            await self.submit(emit, targets[0])
            await self.submit(emit, targets[0])

        identity = "39888480-b3ed-41cd-8ac4-44214ece4088"
        code, events, audit = self.run_service(schedule, storage.Unavailable(), identity=identity)
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["reason"], "observation_conflict")
        self.assertEqual(audit.strip(), f"observation_conflict observation_id={identity} sequence=2")

    def test_shutdown_reports_first_sample_waiting_for_ack(self):
        import asyncio
        import threading
        import storage

        blocked = threading.Event()

        def stalled(sample):
            blocked.set()
            threading.Event().wait(0.2)
            raise storage.Unavailable()

        async def schedule(targets, emit, stop, *, health):
            await self.submit(emit, targets[0])
            self.assertTrue(await asyncio.to_thread(blocked.wait, 1))
            stop.set()

        code, events, _ = self.run_service(schedule, stalled)
        self.assertEqual(code, 0)
        observations = [row for row in events if row["event"] == "observation"]
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]["status"], "HEALTHY")
        self.assertIs(observations[0]["committed"], False)
        self.assertFalse(any("delivery" in event for event in events))

    def test_stopping_during_old_delivery_reports_failure_without_new_observations(self):
        import asyncio
        import threading
        from uuid import uuid4

        row = dict(observation_id=str(uuid4()), probe_id="runtime-test", sequence=1, revision=3,
                   target_id="api", service_id="billing", planned_ms=1000, observed_ms=1001,
                   status="HEALTHY", reason="http_ok", http_status=200, duration_ms=1, stale_ms=2000)
        for as_json in (True, False):
            for cancelled in (False, True):
                with self.subTest(as_json=as_json, cancelled=cancelled):
                    self.args.json = as_json
                    self.local["journal"]["path"] += "-next"
                    options = dict(self.local["journal"], probe_id="runtime-test")
                    with closing(journal.Journal(**options)) as queue:
                        self.assertTrue(queue.put(row, now_ms()))
                    entered, stopped = threading.Event(), threading.Event()

                    def append(sample):
                        self.assertEqual(sample, row)
                        entered.set()
                        self.assertTrue(stopped.wait(3))
                        raise storage.Cancelled() if cancelled else storage.Unavailable()

                    async def schedule(targets, emit, stop, *, health):
                        self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                        stop.set()
                        stopped.set()

                    code, events, audit = self.run_service(schedule, append)
                    self.assertEqual((code, audit), (0, ""))
                    with closing(journal.Journal(**options)) as queue:
                        self.assertTrue(queue.recovery_pending())
                        self.assertEqual(queue.peek(now_ms()), row)
                    if as_json:
                        expected = ["activated"] if cancelled else ["activated", "recovery"]
                        self.assertEqual([event["event"] for event in events], expected)
                        if not cancelled:
                            error = events[-1]
                            self.assertEqual((error["status"], error["retry_ms"]), ("DB_DEGRADED", 0))
                            self.assertEqual(error["journal"]["pending"], 1)
                            h = error["health"]
                            self.assertEqual((h["phase"], h["database"], h["retry_ms"]),
                                             ("STOPPING", "DB_DEGRADED", 0))
                    else:
                        self.assertEqual(sum(line.startswith("DB_DEGRADED") for line in events), int(not cancelled))
                        if not cancelled:
                            self.assertTrue(events[-1].startswith("Probe STOPPING"))
                            self.assertIn("MySQL DB_DEGRADED", events[-1])
                            self.assertTrue(events[-1].endswith("退避(ms) 0"))

    def test_recovery_text_distinguishes_admission_and_loss_reasons(self):
        stats = dict(pending=2, oldest_age_ms=30, gap_count=4, last_gap="ttl",
                     expired_count=3, capacity_count=1)
        event = dict(event="observation", target_id="api", observation_id="id", sequence=4,
                     status="HEALTHY", reason="http_ok", last_valid_status="HEALTHY",
                     last_success_ms=3, freshness="FRESH", committed=False,
                     database="DB_DEGRADED", unconfirmed=2, journal=stats)
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            for accepted in (True, False):
                report(event | dict(accepted_by_journal=accepted), False)
            report(event | dict(event="replay", revision=9, action="resubmitted"), False)
        for label in ("已入队", "拒绝入队", "容量拒收 1", "过期 3", "配置版本 9"):
            self.assertIn(label, output.getvalue())

    def test_first_event_after_stop_during_rejected_admission(self):
        import asyncio
        import threading

        def reject(queue, sample, now):
            entered.set()
            self.assertTrue(resume.wait(3))
            return False

        async def schedule(targets, emit, stop, *, health):
            pending = asyncio.create_task(self.submit(emit, targets[0]))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                self.assertFalse(pending.done())
                stop.set()
            finally:
                resume.set()
                await pending

        for as_json in (True, False):
            self.args.json = as_json
            with self.subTest(as_json=as_json), patch.object(journal.Journal, "put", reject):
                entered, resume = threading.Event(), threading.Event()
                code, events, audit = self.run_service(schedule, self.fail)
                self.assertEqual((code, audit), (0, ""))
                if self.args.json:
                    active, first = events
                    self.assertEqual(active["health"]["phase"], "RUNNING")
                    self.assertEqual(first["event"], "observation")
                    self.assertIs(first["accepted_by_journal"], False)
                    self.assertIs(first["committed"], False)
                    self.assertEqual((first["health"]["phase"], first["health"]["retry_ms"]), ("STOPPING", 0))
                else:
                    self.assertEqual(len(events), 8)
                    self.assertTrue(events[3].startswith("Probe RUNNING"))
                    self.assertIn("本次未确认 · 拒绝入队", events[4])
                    self.assertTrue(events[7].startswith("Probe STOPPING"))
                    self.assertTrue(events[7].endswith("退避(ms) 0"))

    def test_stop_drains_finished_checks_and_skips_waiting_for_output(self):
        import asyncio
        import threading
        from scheduler import run

        for doc in (self.policy, self.candidate, self.local):
            doc["targets"] = [doc["targets"][0] | dict(target_id=str(i)) for i in range(6)]
        entered, release = threading.Event(), threading.Event()
        finish = asyncio.Event()
        checked = []
        admitted = []
        real_put = journal.Journal.put

        async def check(target):
            await finish.wait()
            checked.append(target["target_id"])
            return dict(status="HEALTHY", reason="http_ok", http_status=200, duration_ms=1)

        def put(queue, row, now):
            if not admitted:
                entered.set()
                self.assertTrue(release.wait(3))
            self.assertTrue(real_put(queue, row, now))
            admitted.append(row)
            return True

        async def schedule(targets, emit, stop, *, health):
            task = asyncio.create_task(run(targets, emit, stop, health=health))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                finish.set()
                async with asyncio.timeout(1):
                    while health.in_flight:
                        await asyncio.sleep(0)
                self.assertEqual((health.skipped, len(checked), len(admitted)), (2, 4, 0))
            finally:
                stop.set()
                release.set()
                await asyncio.wait_for(task, 2)

        with (patch("http_provider.check", check), patch.object(journal.Journal, "put", put)):
            code, events, audit = self.run_service(schedule, self.fail)
        self.assertEqual((code, audit), (0, ""))
        self.assertEqual(checked, ["0", "1", "2", "3"])
        self.assertEqual([s["target_id"] for s in admitted], ["4", "5", *checked])
        self.assertEqual([s["sequence"] for s in admitted], list(range(1, 7)))
        self.assertEqual(len({s["observation_id"] for s in admitted}), 6)
        self.assertEqual([s["reason"] for s in admitted], ["concurrency_limit"] * 2 + ["http_ok"] * 4)
        with closing(journal.Journal(**self.local["journal"], probe_id="runtime-test")) as queue:
            self.assertEqual(queue._db.execute("SELECT seq, id FROM queue ORDER BY seq").fetchall(),
                             [(s["sequence"], s["observation_id"]) for s in admitted])
        for row, event in zip(admitted, events[1:], strict=True):
            self.assertEqual(row, {key: event[key] for key in row})
            self.assertIs(event["accepted_by_journal"], True)
            self.assertIs(event["committed"], False)
            h = event["health"]
            self.assertEqual((h["phase"], h["in_flight"], h["skipped_count"]), ("STOPPING", 0, 2))

    async def six_results(self, targets, emit, stop, health, release, *, stopping):
        import asyncio

        checked = []

        async def check(target):
            await asyncio.sleep(0)
            checked.append(target["target_id"])
            return dict(status="HEALTHY", reason="http_ok", http_status=200, duration_ms=1)

        with patch("http_provider.check", check):
            # Use the real scheduler behind run_service's entry point.
            task = asyncio.create_task(run_scheduler(targets, emit, stop, health=health))
            try:
                async with asyncio.timeout(2):
                    while health.skipped < 2 or health.in_flight:
                        await asyncio.sleep(0)
                    if stopping:
                        self.assertTrue(await asyncio.to_thread(stopping.wait, 1))
                        stop.set()
            finally:
                release.set()
                await asyncio.wait_for(task, 3)
        self.assertEqual(checked, ["0", "1", "2", "3"])
        self.assertEqual((health.skipped, health.in_flight), (2, 0))

    def test_stats_failure_after_admission_keeps_all_stopping_observations(self):
        import asyncio
        import sqlite3
        import threading
        from uuid import uuid4

        real_put = journal.Journal.put
        for doc in (self.policy, self.candidate, self.local):
            doc["targets"] = [doc["targets"][0] | dict(target_id=str(i)) for i in range(6)]
        for full in (False, True):
            for as_json in (False, True):
                with self.subTest(full=full, as_json=as_json):
                    self.args.json = as_json
                    self.local["journal"]["path"] += "-next"
                    with closing(journal.Journal(**self.local["journal"], probe_id="runtime-test")) as queue:
                        for seq in range(1, 501):
                            row = dict(sequence=seq, observation_id=str(uuid4()), probe_id="runtime-test",
                                       target_id="api", service_id="billing", revision=4, stale_ms=2000,
                                       status="HEALTHY", reason="http_ok", http_status=200, duration_ms=1,
                                       planned_ms=1000, observed_ms=1001)
                            if not queue.put(row, now_ms()) or not full:
                                break
                        self.assertEqual(queue.stats(now_ms())["capacity_count"], int(full))

                    degraded = asyncio.Event()
                    entered, release = threading.Event(), threading.Event()
                    attempted = []
                    denied = False

                    def deny_stats(action, table, column, *args):
                        nonlocal denied
                        if not denied and action == sqlite3.SQLITE_READ and (table, column) == ("state", "pending"):
                            denied = True
                            return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK

                    def put(queue, sample, now):
                        entered.set()
                        self.assertTrue(release.wait(3))
                        accepted = real_put(queue, sample, now)
                        self.assertIs(accepted, not full)
                        attempted.append(sample)
                        if len(attempted) == 1:
                            queue._db.set_authorizer(deny_stats)
                        return accepted

                    def capture(event, mode):
                        report(event, mode)
                        if event.get("status") == "DB_DEGRADED":
                            degraded.set()

                    async def schedule(targets, emit, stop, *, health):
                        await asyncio.wait_for(degraded.wait(), 2)
                        await self.six_results(targets, emit, stop, health, release, stopping=entered)

                    with patch("runtime.report", capture), patch.object(journal.Journal, "put", put):
                        code, events, audit = self.run_service(schedule, storage.Unavailable())
                    self.assertEqual((code, audit), (1, ""))
                    self.assertEqual([s["sequence"] for s in attempted], list(range(seq + 1, seq + 7)))
                    self.assertEqual([s["target_id"] for s in attempted], ["4", "5", "0", "1", "2", "3"])
                    self.assertEqual(len({s["observation_id"] for s in attempted}), 6)
                    with closing(journal.Journal(**self.local["journal"], probe_id="runtime-test")) as queue:
                        info = queue.stats(now_ms())
                        self.assertEqual((queue.cursor, info["capacity_count"], info["pending"]),
                                         (seq + 6, 7 if full else 0, seq - 1 if full else 7))
                    if as_json:
                        for sample, event in zip(attempted, events[2:-1], strict=True):
                            self.assertEqual(sample, {k: event[k] for k in sample})
                            self.assertIs(event["accepted_by_journal"], not full)
                            self.assertIs(event["committed"], False)
                            self.assertIsNone(event["unconfirmed"])
                            self.assertNotIn("journal", event)
                            h = event["health"]
                            self.assertEqual((h["phase"], h["retry_ms"]), ("STOPPING", 0))
                        error = events[-1]
                        self.assertEqual((error["status"], error["reason"]), ("JOURNAL_ERROR", "journal_io"))
                        self.assertIs(error["possible_gap"], True)
                        self.assertEqual(error["health"]["phase"], "FAILED")
                    else:
                        lines = [i for i, line in enumerate(events) if "本次未确认" in line]
                        for sample, index in zip(attempted, lines, strict=True):
                            line = events[index]
                            self.assertIn(sample["observation_id"], line)
                            self.assertIn(f"{sample['target_id']} #{sample['sequence']} {sample['status']}", line)
                            self.assertIn("配置版本 4", line)
                            self.assertIn("拒绝入队" if full else "已入队", line)
                            self.assertIn("积压 未知", line)
                            self.assertTrue(events[index + 1].startswith("Probe STOPPING"))
                            self.assertTrue(events[index + 1].endswith("退避(ms) 0"))
                        self.assertIn("JOURNAL_ERROR journal_io", events[-2])
                        self.assertIn("可能有数据缺口", events[-2])
                        self.assertTrue(events[-1].startswith("Probe FAILED"))

    def test_ack_failure_stops_queued_puts_before_worker_starts_them(self):
        import asyncio
        import sqlite3
        import threading

        for doc in (self.policy, self.candidate, self.local):
            doc["targets"] = [doc["targets"][0] | dict(target_id=str(i)) for i in range(6)]
        started, release = threading.Event(), threading.Event()
        real_put, real_close = journal.Journal.put, journal.Journal.close
        puts, sent, deletes = [], [], []

        def audit(action, table, *args):
            if action == sqlite3.SQLITE_DELETE:
                deletes.append(table)
            return sqlite3.SQLITE_OK

        def put(queue, row, now):
            puts.append(row["sequence"])
            if started.is_set():
                raise journal.JournalError("disk_full")
            return real_put(queue, row, now)

        def ack(queue, row):
            started.set()
            self.assertTrue(release.wait(3))
            queue._db.set_authorizer(audit)
            raise journal.JournalError("journal_io")

        def close(queue):
            real_close(queue)
            raise journal.JournalError("disk_full")

        async def schedule(targets, emit, stop, *, health):
            await self.submit(emit, targets[0])
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            await self.six_results(targets, emit, stop, health, release, stopping=None)

        with (patch.object(journal.Journal, "put", put), patch.object(journal.Journal, "ack", ack),
              patch.object(journal.Journal, "close", close)):
            code, events, stderr = self.run_service(schedule, sent.append)
        self.assertEqual((code, stderr), (1, ""))
        self.assertEqual(puts, [1])
        self.assertEqual(deletes, [])
        _, receipt, error = events
        self.assertEqual(sent, [{key: receipt[key] for key in sent[0]}])
        self.assertTrue(receipt["committed"])
        self.assertFalse(receipt["journal_acked"])
        self.assertTrue(receipt["delivery"]["ack_failed"])
        self.assertEqual((receipt["database"], receipt["health"]["phase"]), ("OK", "STOPPING"))
        self.assertEqual((error["status"], error["reason"], error["secondary_reason"]),
                         ("JOURNAL_ERROR", "journal_io", "journal_close_failed"))
        self.assertTrue(error["possible_gap"])
        with closing(journal.Journal(**self.local["journal"], probe_id="runtime-test")) as queue:
            self.assertEqual(queue.cursor, 1)
            self.assertEqual(queue.peek(now_ms()), sent[0])

    def test_expiry_failure_during_stats_stops_further_writes(self):
        import asyncio
        import sqlite3
        import threading

        for doc in (self.policy, self.candidate, self.local):
            doc["targets"] = [doc["targets"][0] | dict(target_id=str(i)) for i in range(6)]
        entered, release = threading.Event(), threading.Event()
        attempts = []

        def deny_delete(action, table, *args):
            if action == sqlite3.SQLITE_DELETE and table == "queue":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def reject(queue, row, now):
            attempts.append(row["sequence"])
            entered.set()
            self.assertTrue(release.wait(3))
            queue._db.set_authorizer(deny_delete)
            return False

        async def schedule(targets, emit, stop, *, health):
            await self.six_results(targets, emit, stop, health, release, stopping=entered)

        with patch.object(journal.Journal, "put", reject):
            code, events, audit = self.run_service(schedule, self.fail)
        self.assertEqual((code, audit, attempts), (1, "", [1]))
        _, rejected, error = events
        self.assertFalse(rejected["accepted_by_journal"])
        self.assertIsNone(rejected["unconfirmed"])
        self.assertEqual((error["status"], error["reason"]), ("JOURNAL_ERROR", "journal_io"))

    def test_cancel_during_journal_write_reports_the_admission(self):
        import asyncio
        import threading
        from journal import Journal

        put = Journal.put
        written, resume = threading.Event(), threading.Event()

        def blocked(queue, sample, now):
            accepted = put(queue, sample, now)
            written.set()
            resume.wait(2)
            return accepted

        async def schedule(targets, emit, stop, *, health):
            task = asyncio.create_task(self.submit(emit, targets[0]))
            self.assertTrue(await asyncio.to_thread(written.wait, 1))
            stop.set()
            task.cancel()
            resume.set()
            await asyncio.gather(task, return_exceptions=True)

        with patch.object(Journal, "put", blocked):
            code, events, _ = self.run_service(schedule, lambda _: None)
        self.assertEqual(code, 0)
        self.assertEqual([event.get("sequence") for event in events if event["event"] == "observation"], [1])

    def test_failed_admission_during_real_scheduler_shutdown_reports_gap(self):
        import asyncio
        import threading
        from journal import JournalError
        from scheduler import run

        writing, resume = threading.Event(), threading.Event()
        jobs = []

        def fail_put(*args):
            writing.set()
            if not resume.wait(3):
                raise AssertionError("Scheduler did not cancel the in-flight job")
            raise JournalError("disk_full")

        async def check(target):
            jobs.append(asyncio.current_task())
            return dict(status="HEALTHY", reason="http_ok", http_status=200, duration_ms=1)

        async def schedule(targets, emit, stop, *, health):
            task = asyncio.create_task(run(targets, emit, stop, health=health))
            try:
                self.assertTrue(await asyncio.to_thread(writing.wait, 1))
                stop.set()  # Same event as the SIGTERM handler.
                async with asyncio.timeout(1):
                    while not jobs[0].cancelling():
                        await asyncio.sleep(0)
            finally:
                resume.set()
                await task

        with patch("journal.Journal.put", fail_put), patch("http_provider.check", check):
            code, events, _ = self.run_service(schedule, lambda _: self.fail("Unexpected delivery"))
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["status"], "JOURNAL_ERROR")
        self.assertEqual(events[-1]["reason"], "disk_full")
        self.assertIs(events[-1]["possible_gap"], True)

    def test_ack_failure_while_stopping_is_not_silenced(self):
        import asyncio
        import threading
        from journal import JournalError

        writing, resume = threading.Event(), threading.Event()

        def fail_ack(*args):
            writing.set()
            self.assertTrue(resume.wait(3))
            raise JournalError("journal_io")

        async def schedule(targets, emit, stop, *, health):
            await self.submit(emit, targets[0])
            try:
                self.assertTrue(await asyncio.to_thread(writing.wait, 2))
                stop.set()
            finally:
                resume.set()

        with patch("journal.Journal.ack", fail_ack):
            code, events, _ = self.run_service(schedule, lambda _: None)
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["status"], "JOURNAL_ERROR")
        self.assertEqual(events[-1]["reason"], "journal_io")
        self.assertIs(events[-1]["possible_gap"], True)

        rows = [event for event in events if event["event"] == "observation"]
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["committed"], True)
        self.assertEqual(rows[0]["database"], "OK")
        self.assertIs(rows[0]["journal_acked"], False)
        self.assertEqual(rows[0]["unconfirmed"], 1)
        self.assertEqual(rows[0]["health"]["phase"], "STOPPING")
        self.assertEqual(events[-1]["health"]["phase"], "FAILED")
        self.assertEqual(events[-1]["health"]["db_retry_count"], 0)
        self.assertEqual(events[-1]["health"]["database"], "OK")
        self.assertNotIn("delivery", events[-1])
        detail = rows[0]["delivery"]
        self.assertEqual(detail["action"], "written")
        self.assertEqual(detail["observation_id"], rows[0]["observation_id"])
        self.assertTrue(detail["committed"])
        self.assertTrue(detail["ack_failed"])
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            report(rows[0], False)
        line, warning, *_ = out.getvalue().splitlines()
        self.assertIn(f"{rows[0]['target_id']} #{rows[0]['sequence']} ", line)
        self.assertIn(rows[0]["observation_id"], line)
        self.assertIn(f"已提交 配置版本 {rows[0]['revision']}", line)
        self.assertEqual(warning, "MySQL 已确认，本机日志 ACK 未确认")

    def test_local_failure_does_not_blame_database_for_undelivered_second_target(self):
        import asyncio
        import threading

        self.policy["targets"].append(self.policy["targets"][0] | dict(target_id="second"))
        self.candidate["targets"].append(self.candidate["targets"][0] | dict(target_id="second"))
        self.local["targets"].append(self.endpoint | dict(target_id="second"))
        real_ack, real_stats = journal.Journal.ack, journal.Journal.stats
        for ack_failed, stats_failed in ((True, False), (True, True), (False, True)):
            with self.subTest(ack_failed=ack_failed, stats_failed=stats_failed):
                self.local["journal"]["path"] += "-next"
                started, release, attempted = threading.Event(), threading.Event(), threading.Event()
                sent = []

                def append(sample):
                    sent.append(sample)
                    started.set()
                    self.assertTrue(release.wait(3))

                async def schedule(targets, emit, stop, *, health):
                    try:
                        await self.submit(emit, targets[0])
                        self.assertTrue(await asyncio.to_thread(started.wait, 2))
                        await self.submit(emit, targets[1])
                    finally:
                        release.set()
                    await asyncio.wait_for(stop.wait(), 3)

                def ack(queue, sample):
                    attempted.set()
                    if ack_failed:
                        raise journal.JournalError("journal_io")
                    real_ack(queue, sample)

                def stats(queue, now, **options):
                    if stats_failed and attempted.is_set():
                        raise journal.JournalError("journal_busy")
                    return real_stats(queue, now, **options)

                with patch.object(journal.Journal, "ack", ack), patch.object(journal.Journal, "stats", stats):
                    code, events, _ = self.run_service(schedule, append)
                self.assertEqual(code, 1)
                self.assertEqual(events[-1]["status"], "JOURNAL_ERROR")
                self.assertIs(events[-1]["possible_gap"], True)
                self.assertEqual(events[-1]["reason"], "journal_io" if ack_failed else "journal_busy")
                a, b = [e for e in events if e["event"] == "observation"]
                self.assertEqual([s["observation_id"] for s in sent], [a["observation_id"]])
                self.assertEqual((a["target_id"], b["target_id"]), ("api", "second"))
                self.assertIs(a["committed"], True)
                self.assertIs(a["journal_acked"], not ack_failed)
                self.assertIs(b["committed"], False)
                self.assertNotIn("delivery", b)
                self.assertNotIn("journal_acked", b)
                self.assertEqual(events[-1]["health"]["db_retry_count"], 0)
                self.assertEqual(events[-1]["health"]["database"], "OK")
                self.assertEqual((a["database"], b["database"]), ("OK", "OK"))
                for event in (a, b):
                    self.assertEqual(event["unconfirmed"], None if stats_failed else 2)
                q = journal.Journal(**self.local["journal"], probe_id="runtime-test")
                try:
                    self.assertEqual(q.cursor, 2)
                    ids = q._db.execute("SELECT id FROM queue ORDER BY seq").fetchall()
                    self.assertEqual(ids, [(s["observation_id"],) for s in ((a, b) if ack_failed else (b,))])
                finally:
                    q.close()

    def prepare_delivery(self, *, conflict=False):
        from uuid import uuid4

        self.local["journal"]["ttl_ms"] = 1
        self.candidate["revision"] = 5
        self.save()
        first = dict(observation_id=str(uuid4()), probe_id="runtime-test", sequence=1,
                     target_id="api", service_id="billing", revision=4, planned_ms=0,
                     observed_ms=1, status="HEALTHY", reason="http_ok", http_status=200,
                     duration_ms=1, stale_ms=2000)
        q = journal.Journal(**self.local["journal"], probe_id="runtime-test")
        try:
            q.put(first, 0)
            if conflict:
                q.put(first | dict(sequence=2, observation_id=str(uuid4())), 0)
            q.claim(0)
            if conflict:
                q.block(first)
            return first, q._db.execute("SELECT * FROM queue ORDER BY seq").fetchall()
        finally:
            q.close()

    def cold_start(self, same):
        with (patch.dict(os.environ, PROBING_MYSQL_PASSWORD="fixture"),
              patch("storage.Store") as factory, patch("runtime.watch") as watch,
              patch("sys.stdout", new_callable=io.StringIO) as output):
            store = factory.return_value
            store.verify.return_value = same
            store.activate.return_value = 0
            code = serve(self.args)
            if code:
                store.initialize.assert_not_called()
                store.activate.assert_not_called()
                watch.assert_not_called()
            return code, [json.loads(line) for line in output.getvalue().splitlines()], store

    def test_cold_replay_reports_original_revision_and_action_once(self):
        for same in (False, True):
            with self.subTest(same=same):
                self.local["journal"]["path"] += "-next"
                first, _ = self.prepare_delivery()
                code, events, store = self.cold_start(same)
                self.assertEqual(code, 0)
                store.verify.assert_called_once_with(first)
                if same:
                    store.append.assert_not_called()
                else:
                    store.append.assert_called_once_with(first)
                self.assertEqual([e["event"] for e in events], ["replay", "activated"])
                replay, active = events
                self.assertEqual(replay["health"]["db_retry_count"], 0)
                self.assertEqual(replay["health"]["phase"], "STARTING")
                self.assertIsNone(replay["health"]["active_revision"])
                self.assertNotIn("delivery", active)
                self.assertEqual(active["revision"], 5)
                for key in ("observation_id", "sequence", "revision"):
                    self.assertEqual(replay[key], first[key])
                self.assertIs(replay["committed"], True)
                self.assertIs(replay["journal_acked"], True)
                self.assertEqual(replay["action"], "verified" if same else "resubmitted")
                self.assertEqual(replay["delivery"]["action"], "verified" if same else "submitted")
                self.assertIs(replay["verified_only"], same)
                self.assertEqual(replay["journal"]["pending"], 0)
                with patch("sys.stdout", new_callable=io.StringIO) as out:
                    report(replay, False)
                self.assertIn("已确认原记录" if same else "已补交", out.getvalue())
                if same:
                    self.assertNotIn("已补交", out.getvalue())

    def test_cold_verified_ack_failure_retains_confirmation_and_head(self):
        first, _ = self.prepare_delivery()
        with patch.object(journal.Journal, "ack", side_effect=journal.JournalError("journal_io")):
            code, events, store = self.cold_start(True)
        self.assertEqual(code, 1)
        store.append.assert_not_called()
        replay, error = events
        self.assertEqual(replay["observation_id"], first["observation_id"])
        self.assertIs(replay["committed"], True)
        self.assertIs(replay["journal_acked"], False)
        self.assertEqual(replay["journal"]["pending"], 1)
        self.assertEqual((error["status"], error["possible_gap"]), ("JOURNAL_ERROR", True))
        code, events, store = self.cold_start(True)
        self.assertEqual(code, 0)
        store.verify.assert_called_once_with(first)
        store.append.assert_not_called()
        self.assertEqual(events[-1]["journal"]["pending"], 0)

    def test_cold_ack_and_stats_failure_still_reports_the_database_receipt(self):
        first, _ = self.prepare_delivery()
        close = journal.Journal.close

        def close_with_error(queue):
            close(queue)
            raise journal.JournalError("journal_close_failed")

        with (patch.object(journal.Journal, "ack", side_effect=journal.JournalError("journal_io")),
              patch.object(journal.Journal, "stats", side_effect=journal.JournalError("journal_busy")),
              patch.object(journal.Journal, "close", close_with_error)):
            code, events, store = self.cold_start(False)
        store.append.assert_called_once_with(first)
        self.assertEqual(code, 1)
        replay, error = events
        self.assertEqual(replay["observation_id"], first["observation_id"])
        self.assertIs(replay["committed"], True)
        self.assertIs(replay["journal_acked"], False)
        self.assertNotIn("journal", replay)
        self.assertEqual((error["reason"], error["possible_gap"]), ("journal_io", True))
        self.assertEqual(error["secondary_reason"], "journal_close_failed")

    def test_ambiguous_conflict_marker_never_certifies_a_complete_block(self):
        _, before = self.prepare_delivery(conflict=True)
        marker = Path(self.local["journal"]["path"] + "-blocked")
        original = marker.read_text()
        value = json.loads(original)
        for invalid in (json.dumps(dict(value, sequence=True)), json.dumps(dict(value, sequence=1.0)),
                        json.dumps(dict(value, format=3.0)), '{"sequence":2,' + original[1:],
                        r'{"sequen\u0063e":1,' + original[1:], json.dumps(dict(value, extra=1)),
                        json.dumps({k: v for k, v in value.items() if k != "attempt"})):
            with self.subTest(invalid=invalid):
                marker.write_text(invalid)
                code, events, store = self.cold_start(False)
                self.assertEqual(code, 1)
                store.verify.assert_not_called()
                store.append.assert_not_called()
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["status"], "JOURNAL_ERROR")
                self.assertIs(events[0]["possible_gap"], True)
                self.assertEqual(marker.read_text(), invalid)
                q = journal.Journal(**self.local["journal"], probe_id="runtime-test")
                try:
                    self.assertEqual(q._db.execute("SELECT * FROM queue ORDER BY seq").fetchall(), before)
                    self.assertEqual(q._db.execute("SELECT expired,capacity FROM state").fetchone(), (0, 0))
                    self.assertEqual(q.cursor, 2)
                finally:
                    q.close()
        marker.write_text(original)
        code, events, _ = self.cold_start(False)
        self.assertEqual(code, 1)
        self.assertEqual((events[0]["status"], events[0]["possible_gap"]), ("FAILED", False))

    def test_retry_count_tracks_the_fifo_head_across_read_errors_and_record_changes(self):
        from health import Health
        from runtime import replay_one
        from unittest.mock import Mock
        from uuid import uuid4

        health = Health(4)
        store = Mock()
        store.append.side_effect = [storage.Unavailable(), storage.Unavailable(), None,
                                    storage.Unavailable(), None]
        store.verify.side_effect = [storage.Unavailable(), False, False, False]
        with closing(journal.Journal(probe_id="runtime-test", **self.local["journal"])) as queue:
            for seq in (1, 2):
                sample = dict(observation_id=str(uuid4()), sequence=seq, probe_id="runtime-test",
                              service_id="billing", target_id="api", revision=4, planned_ms=1,
                              observed_ms=2, status="HEALTHY", reason="http_ok", http_status=200,
                              duration_ms=1, stale_ms=2000)
                self.assertTrue(queue.put(sample, 2))
            receipt = {}
            for expected in (0, 0, 1):
                with self.assertRaises(storage.Unavailable):
                    replay_one(queue, store, 3, receipt=receipt, notify=health.database_reply)
                self.assertFalse(receipt)
                self.assertEqual(health.retries, expected)
            replay_one(queue, store, 3, receipt=receipt, notify=health.database_reply)
            self.assertEqual(health.retries, 2)
            self.assertEqual(receipt["action"], "resubmitted")
            receipt = {}
            with self.assertRaises(storage.Unavailable):
                replay_one(queue, store, 3, receipt=receipt, notify=health.database_reply)
            self.assertEqual(health.retries, 2)
            self.assertFalse(receipt)
            replay_one(queue, store, 3, receipt=receipt, notify=health.database_reply)
            self.assertIsNone(replay_one(queue, store, 3, notify=health.database_reply))
            self.assertEqual(health.retries, 3)
            self.assertEqual([call.args[0]["sequence"] for call in store.append.call_args_list], [1, 1, 1, 2, 2])
            self.assertEqual(store.verify.call_count, 4)

    def test_cold_accounting_failure_stops_new_revision_before_activation(self):
        import sqlite3
        from journal import Journal, JournalError
        from uuid import uuid4
        from runtime import replay_one
        from unittest.mock import Mock

        for fault in ("insert", "commit", "file_sync", "directory_sync",
                      "combined_intent_marker", "first_update_marker", "first_commit_marker"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as root:
                options = dict(path=str(Path(root) / "queue.db"), max_bytes=65536,
                               ttl_ms=1, probe_id="runtime-test")
                q = Journal(**options)
                first = dict(observation_id=str(uuid4()), probe_id="runtime-test", sequence=1,
                             target_id="api", service_id="billing", revision=4, planned_ms=0,
                             observed_ms=1, status="HEALTHY", reason="http_ok", http_status=200,
                             duration_ms=1, stale_ms=2000)
                second = first | dict(sequence=2, observation_id=str(uuid4()))
                q.put(first, 0)
                q.put(second, 0)
                before = q._db.execute("SELECT * FROM queue ORDER BY seq").fetchall()
                q.claim(0)
                q.release()
                if fault == "insert":
                    q._db.execute("CREATE TEMP TRIGGER deny_block BEFORE INSERT ON blocked BEGIN SELECT RAISE(FAIL, 'insert'); END")
                if fault == "combined_intent_marker":
                    q._db.execute("""CREATE TEMP TRIGGER deny_conflict_intent BEFORE UPDATE OF phase ON delivery
                                    WHEN new.phase='conflict' BEGIN SELECT RAISE(FAIL, 'intent'); END""")
                if fault == "first_update_marker":
                    q._db.execute("""CREATE TEMP TRIGGER deny_first BEFORE UPDATE OF phase ON delivery
                                    WHEN new.phase='conflict_pending' BEGIN SELECT RAISE(FAIL, 'first'); END""")
                inserted = [False]
                denied = []
                def deny_commit(action, arg1, arg2, database, source):
                    if fault == "first_commit_marker" and action == sqlite3.SQLITE_UPDATE and arg1 == "delivery":
                        inserted[0] = True
                    elif action == sqlite3.SQLITE_INSERT and arg1 == "blocked":
                        inserted[0] = True
                    if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT" and inserted[0]:
                        denied.append(arg1)
                        inserted[0] = False
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                if fault in ("commit", "first_commit_marker"):
                    q._db.set_authorizer(deny_commit)
                sync = "journal.os.fsync" if fault == "file_sync" else "journal.Journal._sync_directory"
                from contextlib import nullcontext
                attempted = []
                if fault.endswith("_marker"):
                    marker = Path(options["path"] + "-blocked")
                    real_open = journal.os.open
                    def fail_marker(path, flags, mode=0o777):
                        if Path(path) == marker:
                            attempted.append(path)
                            raise OSError("marker")
                        return real_open(path, flags, mode)
                    injected = patch("journal.os.open", side_effect=fail_marker)
                else:
                    injected = patch(sync, side_effect=OSError("sync")) if "sync" in fault else nullcontext()
                store = Mock()
                store.verify.side_effect = storage.Conflict("observation_conflict")
                with injected, self.assertRaises(JournalError):
                    replay_one(q, store, 0)
                q._db.set_authorizer(None)
                store.verify.assert_called_once_with(first)
                if fault in ("commit", "first_commit_marker"):
                    self.assertEqual(denied, ["COMMIT"])
                if fault.endswith("_marker"):
                    self.assertEqual(attempted, [marker])
                    self.assertFalse(marker.exists())
                if fault.startswith("first_"):
                    self.assertEqual(q._db.execute("SELECT phase FROM delivery").fetchone(), ("inflight",))
                    self.assertEqual(Path(options["path"] + "-guard").read_bytes()[:1], b"1")
                q.close()
                self.local["journal"] = options.copy()
                del self.local["journal"]["probe_id"]
                self.candidate["revision"] = 5
                self.save()
                for same in (False, True):
                    with (patch.dict(os.environ, {"PROBING_MYSQL_PASSWORD": "fixture"}),
                          patch("storage.Store") as store_class, patch("runtime.watch") as watch,
                          patch("sys.stdout", new_callable=io.StringIO) as output):
                        db = store_class.return_value
                        db.verify.return_value = same
                        self.assertEqual(serve(self.args), 1)
                    event = json.loads(output.getvalue())
                    self.assertEqual(event["status"], "JOURNAL_ERROR")
                    self.assertIs(event["possible_gap"], True)
                    db.activate.assert_not_called()
                    db.initialize.assert_not_called()
                    db.verify.assert_not_called()
                    db.append.assert_not_called()
                    watch.assert_not_called()
                q = Journal(**options)
                try:
                    with self.assertRaises(JournalError):
                        q.peek(10000)
                    self.assertEqual(q._db.execute("SELECT * FROM queue ORDER BY seq").fetchall(), before)
                    self.assertEqual(q._db.execute("SELECT expired FROM state").fetchone(), (0,))
                    self.assertEqual(q.cursor, 2)
                finally:
                    q.close()
