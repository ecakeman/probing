"""Measure the running probe without changing target or replay semantics."""

import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import scheduler
from health import Health
from journal import Journal
from runtime import report


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_slot_measures_checks_not_waiting_writes(self):
        stop = asyncio.Event()
        release = asyncio.Event()
        counters = Health(scheduler.CONCURRENCY)
        targets = [dict(target_id=str(i), budget={"interval_ms": 60_000}) for i in range(3)]
        snapshots = []

        async def slow(target):
            await release.wait()
            return dict(status="UNAVAILABLE", reason="timeout", http_status=None, duration_ms=200)

        async def emit(target, planned_ms, result):
            snapshots.append((result["status"], counters.snapshot()))
            if len(snapshots) == 2:
                release.set()
            elif len(snapshots) == 3:
                stop.set()

        with patch("http_provider.check", slow):
            await asyncio.wait_for(scheduler.run(targets, emit, stop, concurrency=1, health=counters), 2)

        self.assertEqual([s for s, _ in snapshots], ["SKIPPED", "SKIPPED", "UNAVAILABLE"])
        self.assertEqual([h["in_flight"] for _, h in snapshots], [1, 1, 0])
        self.assertEqual([h["skipped_count"] for _, h in snapshots], [1, 2, 2])
        self.assertEqual([h["timeout_count"] for _, h in snapshots], [0, 0, 1])
        self.assertEqual(snapshots[-1][1]["peak_in_flight"], 1)
        self.assertEqual(snapshots[-1][1]["concurrency_limit"], 1)

    async def test_shutdown_releases_in_flight_without_creating_attempts(self):
        stop = asyncio.Event()
        counters = Health(1)

        async def interrupted(target):
            stop.set()
            await asyncio.Event().wait()

        target = dict(target_id="pending", budget={"interval_ms": 60_000})
        with patch("http_provider.check", interrupted):
            await asyncio.wait_for(scheduler.run([target], self.fail, stop, concurrency=1, health=counters), 2)
        h = counters.snapshot()
        self.assertEqual((h["peak_in_flight"], h["in_flight"], h["timeout_count"], h["skipped_count"]),
                         (1, 0, 0, 0))

    def test_process_units_and_measured_zero(self):
        usage = SimpleNamespace(ru_utime=0, ru_stime=0, ru_maxrss=0)
        with (patch("health.resource.getrusage", return_value=usage),
              patch("health.time.monotonic_ns", side_effect=[10, 10, 123_000_010])):
            counters = Health(4)
            initial = counters.snapshot()
            usage.ru_utime, usage.ru_stime, usage.ru_maxrss = 0.5, 0.25, 1024
            later = counters.snapshot()
        self.assertEqual((initial["uptime_ms"], initial["cpu_ms"], initial["peak_rss_kib"]), (0, 0, 0))
        self.assertEqual((later["uptime_ms"], later["cpu_ms"], later["peak_rss_kib"]), (123, 750, 1024))
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            report(dict(event="recovery", status="OK", health=initial), False)
        self.assertIn("CPU累计(ms) 0 · 峰值内存(KiB) 0", out.getvalue())

    def test_missing_metrics_are_unknown_and_do_not_stop_the_writer(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "recovery.db"
            queue = Journal(path=path, max_bytes=65_537, ttl_ms=5000, probe_id="worker")
            try:
                with (patch("journal.os.lstat", side_effect=PermissionError("private-directory")),
                      patch("health.resource.getrusage", side_effect=OSError("private-host"))):
                    stats = queue.stats(0)
                    h = Health(4).snapshot()
                restored = queue.stats(1)
                self.assertEqual(restored["file_bytes"], path.stat().st_size)
                self.assertEqual(restored["rollback_bytes"], 0)
            finally:
                queue.close()

        self.assertIsNone(stats["file_bytes"])
        self.assertIsNone(stats["rollback_bytes"])
        self.assertEqual(stats["limit_bytes"], 65_536)
        self.assertIsNone(h["cpu_ms"])
        self.assertIsNone(h["peak_rss_kib"])
        event = dict(event="recovery", status="OK", health=h, journal=stats)
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            report(event, True)
        self.assertEqual(json.loads(out.getvalue()), event)
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            report(event, False)
        for label in ("CPU累计(ms) 未知", "峰值内存(KiB) 未知", "在途 0/4", "回滚文件(B) 未知",
                      "日志主文件(B) 未知/65536", "TTL(ms) 5000", "已重试 0"):
            self.assertIn(label, out.getvalue())
        self.assertNotIn("private-", out.getvalue())
