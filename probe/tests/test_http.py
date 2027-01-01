"""Exercise the HTTP provider and scheduler against private in-process servers."""

import asyncio
from contextlib import suppress
import os
import time
import unittest
from unittest.mock import patch

import http_provider
import scheduler
from health import Health


OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
LIMIT = 65_536


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.responses = {b"/health": OK}
        self.connections = []
        self.writers = []
        self.closing = False
        self.server = await asyncio.start_server(self.connect, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    def connect(self, reader, writer):
        self.writers.append(writer)
        if self.closing:
            writer.close()
            return
        self.connections.append(asyncio.create_task(self.respond(reader, writer)))

    async def respond(self, reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            self.requests.append(request)
            response = self.responses[request.split(b" ")[1]]
            if isinstance(response, bytes):
                writer.write(response)
                await writer.drain()
            else:
                await response(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            # A timeout or a rejected response can close the client early.
            pass
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def asyncTearDown(self):
        self.closing = True
        self.server.close()
        for writer in self.writers:
            writer.close()
        # Let queued accept callbacks observe closing before collecting handlers.
        await asyncio.sleep(0)
        for task in self.connections:
            task.cancel()
        for task in self.connections:
            with suppress(asyncio.CancelledError):
                await task
        await asyncio.wait_for(self.server.wait_closed(), 2)

    def target(self, name="health", *, timeout=500, interval=1000, **changes):
        return {"service_id": "api", "target_id": name, "provider": "http",
                "budget": {"interval_ms": interval, "timeout_ms": timeout, "evidence_bytes": 0},
                "port": self.port, "path": "/health", "healthy_code": 200, "stale_ms": 5000,
                **changes}

    async def verify(self, response, status, reason, code=None, **changes):
        self.responses[b"/health"] = response
        result = await http_provider.check(self.target(**changes))
        self.assertIs(type(result["duration_ms"]), int)
        self.assertGreaterEqual(result["duration_ms"], 0)
        self.assertEqual(result, {"status": status, "reason": reason, "http_status": code,
                                  "duration_ms": result["duration_ms"]})

    async def test_direct_get_classification_and_no_redirect(self):
        proxy = f"http://127.0.0.1:{self.port}"
        with patch.dict(os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy}, clear=True):
            await self.verify(OK, "HEALTHY", "http_ok", 200)
        self.assertTrue(self.requests[0].startswith(b"GET /health HTTP/1.1\r\n"))
        self.assertIn(f"\r\nHost: 127.0.0.1:{self.port}\r\n".encode(), self.requests[0])
        await self.verify(b"HTTP/1.1 503 Busy\r\n\r\nprivate", "UNHEALTHY", "http_status", 503)
        await self.verify(b"HTTP/1.1 204 No Content\r\n\r\n", "HEALTHY", "http_ok", 204,
                          healthy_code=204)
        await self.verify(b"HTTP/1.1 302 Found\r\nLocation: /health\r\nContent-Length: 0\r\n\r\n",
                          "UNHEALTHY", "http_status", 302)
        self.assertEqual(len(self.requests), 4)

    async def test_invalid_request_targets_are_rejected_before_io(self):
        for changes in ({"port": True}, {"port": 65536}, {"path": "http://localhost/"},
                        {"path": "//localhost/"}, {"path": "/a\r\nX: x"}, {"path": "/a b"},
                        {"path": "/bad#fragment"}, {"provider": "tcp"}, {"timeout": 0}):
            with self.subTest(changes=changes):
                await self.verify(OK, "UNAVAILABLE", "invalid_target", **changes)
        self.assertEqual(self.connections, [])

    async def test_header_and_body_limits_independent_of_zero_evidence(self):
        prefix = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nX-Padding: "
        header = prefix + b"a" * (LIMIT - len(prefix) - 4)
        await self.verify(header + b"\r\n\r\n", "HEALTHY", "http_ok", 200)
        await self.verify(header + b"a\r\n\r\n", "UNAVAILABLE", "response_too_large")
        body = b"b" * LIMIT
        await self.verify(b"HTTP/1.1 200 OK\r\nContent-Length: 65536\r\n\r\n" + body,
                          "HEALTHY", "http_ok", 200)
        await self.verify(b"HTTP/1.1 200 OK\r\nContent-Length: 65537\r\n\r\n",
                          "UNAVAILABLE", "response_too_large")
        await self.verify(b"HTTP/1.0 200 OK\r\n\r\n" + body, "HEALTHY", "http_ok", 200)
        await self.verify(b"HTTP/1.0 200 OK\r\n\r\n" + body + b"b", "UNAVAILABLE", "response_too_large")

    async def test_chunked_body_and_trailers_are_bounded(self):
        header = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        chunk = b"8000\r\n" + b"b" * 32768 + b"\r\n"
        await self.verify(header + chunk * 2 + b"0\r\nX-End: yes\r\n\r\n", "HEALTHY", "http_ok", 200)
        await self.verify(header + chunk * 2 + b"1\r\na\r\n0\r\n\r\n", "UNAVAILABLE", "response_too_large")
        await self.verify(header + b"0\r\nX: " + b"t" * LIMIT + b"\r\n\r\n",
                          "UNAVAILABLE", "response_too_large")

    async def test_incomplete_headers_stop_at_cumulative_limit(self):
        early = b"HTTP/1.1 103 Early Hints\r\n\r\n"
        chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        await self.verify(early + OK, "HEALTHY", "http_ok", 200)
        for prefix in (early + b"HTTP/1.1 200 OK\r\nX: ", chunked + b"1;", chunked + b"0\r\nX: "):
            async def unfinished(reader, writer):
                writer.write(prefix + b"a" * (LIMIT + 1 - len(prefix)))
                await writer.drain()
                await reader.read()

            with self.subTest(prefix=prefix):
                await self.verify(unfinished, "UNAVAILABLE", "response_too_large")

    async def test_no_content_rejects_body_framing_but_304_allows_metadata(self):
        for field in (b"Content-Length: 2", b"Transfer-Encoding: chunked"):
            await self.verify(b"HTTP/1.1 204 No Content\r\n" + field + b"\r\n\r\n",
                              "UNAVAILABLE", "invalid_response", healthy_code=204)
        await self.verify(b"HTTP/1.1 304 Not Modified\r\nContent-Length: 42\r\n\r\n",
                          "UNHEALTHY", "http_status", 304)

    async def test_invalid_response_cannot_establish_health(self):
        for response in (b"invalid\r\n\r\n", b"HTTP/1.1 200 OK\r\nBad field: text\r\n\r\n",
                         b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nabc",
                         b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n",
                         b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n",
                         b"HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n"):
            with self.subTest(response=response):
                await self.verify(response, "UNAVAILABLE", "invalid_response")

    async def test_connection_failure_is_not_a_target_failure(self):
        self.server.close()
        await self.server.wait_closed()
        await self.verify(OK, "UNAVAILABLE", "network_error")

    async def test_trickle_body_does_not_restart_timeout(self):
        async def trickle(reader, writer):
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n")
            for _ in range(20):
                writer.write(b"x")
                await writer.drain()
                await asyncio.sleep(0.025)

        await self.verify(trickle, "UNAVAILABLE", "timeout", timeout=150)
        self.assertEqual(len(self.requests), 1)

    async def test_cancellation_survives_connection_error_on_close(self):
        started = asyncio.Event()
        wait_closed = asyncio.StreamWriter.wait_closed

        async def hold(reader, writer):
            started.set()
            await reader.read()

        async def reset(writer):
            await wait_closed(writer)
            raise ConnectionResetError

        self.responses[b"/health"] = hold
        with patch.object(asyncio.StreamWriter, "wait_closed", reset):
            task = asyncio.create_task(http_provider.check(self.target()))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_fast_target_finishes_while_slow_target_waits(self):
        release = asyncio.Event()
        stop = asyncio.Event()
        seen = []

        async def slow(reader, writer):
            await release.wait()
            writer.write(OK)
            await writer.drain()

        async def emit(target, planned_ms, result):
            seen.append((target["target_id"], result["status"]))
            if target["target_id"] == "fast":
                release.set()
            if len(seen) == 2:
                stop.set()

        self.responses[b"/slow"] = slow
        targets = [self.target("slow", path="/slow"), self.target("fast")]
        await asyncio.wait_for(scheduler.run(targets, emit, stop, concurrency=2), 2)
        self.assertEqual(seen, [("fast", "HEALTHY"), ("slow", "HEALTHY")])

    async def test_slow_writer_does_not_retimestamp_completed_observations(self):
        stop = asyncio.Event()
        writer_busy = asyncio.Event()
        second_complete = asyncio.Event()
        observed = []
        wall_ms = 1_000_000

        async def check(target):
            if target["target_id"] == "second":
                await writer_busy.wait()
                second_complete.set()
            return {"status": "HEALTHY", "reason": "http_ok", "http_status": 200, "duration_ms": 0}

        async def emit(target, planned_ms, result):
            nonlocal wall_ms
            observed.append(result["observed_ms"])
            if target["target_id"] == "first":
                writer_busy.set()
                await second_complete.wait()
                wall_ms += 2000
            else:
                stop.set()

        with patch.object(scheduler, "time", wraps=time) as clock, patch.object(http_provider, "check", check):
            clock.time_ns.side_effect = lambda: wall_ms * 1_000_000
            await asyncio.wait_for(scheduler.run([self.target("first"), self.target("second")], emit, stop), 2)
        self.assertEqual(observed, [1_000_000, 1_000_000])

    async def test_first_tick_does_not_predate_schedule_across_a_clock_boundary(self):
        stop = asyncio.Event()
        times = []

        async def record(target, planned_ms, result):
            times.append(planned_ms)
            stop.set()

        with (patch.object(scheduler, "time", wraps=time) as clock,
              patch.object(scheduler, "_now_ms", side_effect=[99, 100, 100, 100])):
            clock.time_ns.return_value = 1_000_000_000
            await asyncio.wait_for(scheduler.run([self.target()], record, stop), 2)
        self.assertEqual(times, [1000])

    async def test_budget_skips_rotate_and_keep_planned_times(self):
        targets = [self.target(name) for name in ("one", "two", "three")]
        stop = asyncio.Event()
        rows = []

        async def emit(target, planned_ms, result):
            rows.append((planned_ms, target["target_id"], result))
            if len(rows) == 9:
                stop.set()

        before = time.time_ns() // 1_000_000
        await asyncio.wait_for(scheduler.run(targets, emit, stop, concurrency=1), 5)
        ticks = sorted({planned for planned, _, _ in rows})
        self.assertGreaterEqual(ticks[0], before)
        self.assertLessEqual(ticks[-1], time.time_ns() // 1_000_000)
        self.assertEqual(len(ticks), 3)
        for i, tick in enumerate(ticks):
            self.assertAlmostEqual(tick, ticks[0] + 1000 * i, delta=50)
        self.assertEqual(len(self.requests), 3)
        self.assertCountEqual([name for _, name, r in rows if r["status"] == "HEALTHY"],
                              ["one", "two", "three"])
        for _, _, result in rows:
            self.assertIsInstance(result.pop("observed_ms"), int)
            if result["status"] != "HEALTHY":
                self.assertEqual(result, {"status": "SKIPPED", "reason": "concurrency_limit",
                                          "http_status": None, "duration_ms": 0})

    async def test_stop_cancels_open_request_and_closes_socket(self):
        started = asyncio.Event()
        closed = asyncio.Event()
        stop = asyncio.Event()

        async def hold(reader, writer):
            started.set()
            await reader.read()
            closed.set()

        async def emit(target, planned_ms, result):
            self.fail("an interrupted check cannot produce a sample")

        self.responses[b"/health"] = hold
        targets = [self.target(timeout=10000, interval=20000)]
        async with asyncio.TaskGroup() as group:
            task = group.create_task(scheduler.run(targets, emit, stop))
            await asyncio.wait_for(started.wait(), 1)
            stop.set()
            await asyncio.wait_for(task, 1)
            await asyncio.wait_for(closed.wait(), 1)

    async def test_blocked_sink_cannot_duplicate_work_or_hold_shutdown(self):
        started = asyncio.Event()
        stop = asyncio.Event()

        async def emit(target, planned_ms, result):
            started.set()
            await asyncio.Event().wait()

        async with asyncio.TaskGroup() as group:
            task = group.create_task(scheduler.run([self.target()], emit, stop))
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.sleep(1.05)
            stop.set()
            await asyncio.wait_for(task, 1)
        self.assertEqual(len(self.requests), 1)

    async def test_pending_target_records_missed_cadences_as_skipped(self):
        stop = asyncio.Event()
        health = Health(scheduler.CONCURRENCY)
        rows = []

        async def emit(target, planned_ms, result):
            rows.append((planned_ms, result["status"], result["reason"]))
            if len(rows) == 1:
                await asyncio.sleep(2.2)
            if len(rows) == 3:
                stop.set()

        await asyncio.wait_for(scheduler.run([self.target()], emit, stop, health=health), 4)

        self.assertEqual((health.in_flight, health.peak, health.skipped), (0, 1, 0))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual([(status, reason) for _, status, reason in rows],
                         [("HEALTHY", "http_ok"), ("SKIPPED", "target_busy"),
                          ("SKIPPED", "target_busy")])

    async def test_target_busy_reason_precedes_full_global_concurrency(self):
        stop = asyncio.Event()
        health = Health(1)
        get_started = asyncio.Event()
        get_cancelled = asyncio.Event()
        idle_skipped = asyncio.Event()
        busy_skipped = asyncio.Event()
        rows = []

        async def check(target):
            self.assertEqual(target["target_id"], "slow")
            get_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                get_cancelled.set()
                raise
            self.fail("held GET unexpectedly completed")

        async def emit(target, planned_ms, result):
            rows.append((target["target_id"], result["status"], result["reason"],
                         result["http_status"], result["duration_ms"]))
            if target["target_id"] == "idle" and result["reason"] == "concurrency_limit":
                idle_skipped.set()
            if target["target_id"] == "slow" and result["reason"] == "target_busy":
                busy_skipped.set()
                if idle_skipped.is_set():
                    stop.set()

        with patch.object(http_provider, "check", check):
            async with asyncio.TaskGroup() as group:
                task = group.create_task(scheduler.run([self.target("slow"),
                                                        self.target("idle")],
                                                       emit, stop, concurrency=1, health=health))
                await asyncio.wait_for(get_started.wait(), 1)
                await asyncio.wait_for(idle_skipped.wait(), 1)
                await asyncio.wait_for(busy_skipped.wait(), 1.5)
                stop.set()
                await asyncio.wait_for(task, 1)
                await asyncio.wait_for(get_cancelled.wait(), 1)

        self.assertIn(("idle", "SKIPPED", "concurrency_limit", None, 0), rows)
        self.assertIn(("slow", "SKIPPED", "target_busy", None, 0), rows)
        self.assertEqual(health.skipped, sum(row[2] == "concurrency_limit" for row in rows))
        self.assertEqual(health.in_flight, 0)

    async def test_skipped_completion_does_not_unblock_slow_get(self):
        stop = asyncio.Event()
        get_started = asyncio.Event()
        release_get = asyncio.Event()
        first_skip = asyncio.Event()
        second_skip = asyncio.Event()
        results = []
        calls = []

        async def check(target):
            calls.append(target["target_id"])
            if len(calls) == 1:
                get_started.set()
                await release_get.wait()
            return {"status": "HEALTHY", "reason": "http_ok",
                    "http_status": 200, "duration_ms": 1}

        async def emit(target, planned_ms, result):
            results.append((result["status"], result["reason"], result["http_status"],
                            result["duration_ms"]))
            if result["status"] == "SKIPPED":
                (first_skip if len(results) == 1 else second_skip).set()
            else:
                stop.set()

        with patch.object(http_provider, "check", check):
            async with asyncio.TaskGroup() as group:
                task = group.create_task(scheduler.run([self.target()], emit, stop))
                await asyncio.wait_for(get_started.wait(), 1)
                await asyncio.wait_for(first_skip.wait(), 1.5)
                await asyncio.wait_for(second_skip.wait(), 1.5)
                self.assertEqual(len(calls), 1)
                release_get.set()
                await asyncio.wait_for(task, 1)

        self.assertEqual(results, [("SKIPPED", "target_busy", None, 0),
                                   ("SKIPPED", "target_busy", None, 0),
                                   ("HEALTHY", "http_ok", 200, 1)])
        self.assertEqual(len(calls), 1)

    async def test_old_get_completes_before_newer_skip_without_clearing_work(self):
        stop = asyncio.Event()
        get_started = asyncio.Event()
        release_get = asyncio.Event()
        get_finished = asyncio.Event()
        first_skip_started = asyncio.Event()
        release_first_skip = asyncio.Event()
        healthy_written = asyncio.Event()
        second_skip_written = asyncio.Event()
        results = []
        calls = []

        async def check(target):
            calls.append(target["target_id"])
            get_started.set()
            await release_get.wait()
            get_finished.set()
            return {"status": "HEALTHY", "reason": "http_ok",
                    "http_status": 200, "duration_ms": 1}

        async def emit(target, planned_ms, result):
            results.append((result["status"], result["reason"], result["http_status"],
                            result["duration_ms"]))
            if result["status"] == "SKIPPED":
                if len(results) == 1:
                    first_skip_started.set()
                    await release_first_skip.wait()
                else:
                    second_skip_written.set()
            else:
                healthy_written.set()

        with patch.object(http_provider, "check", check):
            async with asyncio.TaskGroup() as group:
                task = group.create_task(scheduler.run([self.target()], emit, stop))
                await asyncio.wait_for(get_started.wait(), 1)
                await asyncio.wait_for(first_skip_started.wait(), 1.5)
                release_get.set()
                await asyncio.wait_for(get_finished.wait(), 1)
                # The GET result queues behind the blocked first SKIPPED write.
                # One more cadence queues a newer SKIPPED result behind the GET.
                await asyncio.sleep(1.1)
                release_first_skip.set()
                await asyncio.wait_for(healthy_written.wait(), 1)
                await asyncio.wait_for(second_skip_written.wait(), 1)
                self.assertEqual(results, [("SKIPPED", "target_busy", None, 0),
                                           ("HEALTHY", "http_ok", 200, 1),
                                           ("SKIPPED", "target_busy", None, 0)])
                self.assertEqual(len(calls), 1)
                stop.set()
                await asyncio.wait_for(task, 1)

    async def test_blocked_writer_bounds_pending_work_and_resumes(self):
        stop = asyncio.Event()
        blocked = asyncio.Event()
        release = asyncio.Event()
        rows = []

        async def emit(target, planned_ms, result):
            rows.append((result["status"], result["reason"]))
            if len(rows) == 1:
                blocked.set()
                await release.wait()
            elif result["status"] == "HEALTHY":
                stop.set()

        before = asyncio.all_tasks()
        async with asyncio.TaskGroup() as group:
            task = group.create_task(scheduler.run([self.target()], emit, stop))
            await asyncio.wait_for(blocked.wait(), 1)
            await asyncio.sleep(4.2)
            self.assertEqual(len(self.requests), 1)
            # Scheduler, stop waiter and at most three outstanding observations.
            self.assertLessEqual(len(asyncio.all_tasks() - before), 5)
            release.set()
            await asyncio.wait_for(task, 3)

        self.assertEqual(rows, [("HEALTHY", "http_ok"), ("SKIPPED", "target_busy"),
                                ("SKIPPED", "target_busy"), ("HEALTHY", "http_ok")])
        self.assertEqual(len(self.requests), 2)

    async def test_sixty_four_targets_bound_tasks_during_six_second_writer_stall(self):
        stop = asyncio.Event()
        health = Health(scheduler.CONCURRENCY)
        blocked = asyncio.Event()
        release = asyncio.Event()
        statuses = []
        targets = [self.target(f"target-{index}") for index in range(64)]

        async def emit(target, planned_ms, result):
            statuses.append(result["status"])
            if len(statuses) == 1:
                blocked.set()
                await release.wait()
            if len(statuses) >= 192:
                stop.set()

        before = asyncio.all_tasks()
        async with asyncio.TaskGroup() as group:
            task = group.create_task(scheduler.run(targets, emit, stop, health=health))
            await asyncio.wait_for(blocked.wait(), 1)
            await asyncio.sleep(6.2)
            # Four initial checks are admitted; the rest are explicit skips.
            self.assertEqual(len(self.requests), 4)
            self.assertEqual((health.in_flight, health.peak, health.skipped), (0, 4, 60))
            # Two scheduler tasks plus at most three jobs per each of 64 targets.
            task_count = len(asyncio.all_tasks() - before)
            self.assertLessEqual(task_count, 194)
            # Once all three per-target slots are occupied, overdue cadences
            # pause instead of producing more SKIPPED tasks while the sink is held.
            await asyncio.sleep(1.1)
            self.assertEqual(len(asyncio.all_tasks() - before), task_count)
            self.assertEqual(len(self.requests), 4)
            release.set()
            await asyncio.wait_for(task, 4)

        self.assertGreaterEqual(len(statuses), 192)

    async def test_sink_failure_stops_scheduler_and_is_visible(self):
        calls = []

        async def emit(target, planned_ms, result):
            calls.append(target["target_id"])
            raise RuntimeError("write failed")

        targets = [self.target(name) for name in ("one", "two", "three")]
        with self.assertRaisesRegex(RuntimeError, "write failed"):
            await asyncio.wait_for(scheduler.run(targets, emit, asyncio.Event(), concurrency=1), 1)
        self.assertEqual(len(calls), 1)

    async def test_clock_rollback_changes_epoch_not_cadence(self):
        stop = asyncio.Event()
        planned = []

        async def emit(target, planned_ms, result):
            planned.append(planned_ms)
            if len(planned) == 2:
                stop.set()

        with patch.object(scheduler, "time", wraps=time) as clock:
            clock.time_ns.side_effect = lambda: time.time_ns() - (10_000_000_000 if planned else 0)
            await asyncio.wait_for(scheduler.run([self.target()], emit, stop), 3)
        self.assertAlmostEqual(planned[1] - planned[0], -9000, delta=50)
