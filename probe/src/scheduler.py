"""Periodic HTTP checks for one active target list."""

import asyncio
import time
from collections import deque
from itertools import count

import http_provider
import https_provider
from capabilities import MAX_TARGETS
from health import Health


CONCURRENCY = 4
# Allow an observation and two skipped ticks through a short write stall.
_MAX_JOBS_PER_TARGET = 3


def _now_ms():
    return time.monotonic_ns() // 1_000_000


async def run(targets, emit, stop, *, concurrency=CONCURRENCY, health=None):
    """Bound outstanding results and admit at most one GET per target at a time."""
    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("concurrency must be a positive integer")
    if len(targets) > MAX_TARGETS or len({t["target_id"] for t in targets}) != len(targets):
        raise ValueError("too many or duplicate targets")
    if not targets or stop.is_set():
        return

    intervals = [t["budget"]["interval_ms"] for t in targets]
    if any(type(ms) is not int or ms <= 0 for ms in intervals):
        raise ValueError("interval_ms must be a positive integer")

    if health is None:
        health = Health(concurrency)
    else:
        health.concurrency = concurrency

    due = []
    turns = count()
    priority = [next(turns) for _ in targets]
    checking = set()
    jobs = {}
    outstanding = [0] * len(targets)
    output = asyncio.Lock()
    ready = deque()

    async def observe(index, planned_ms, skip_reason):
        if stop.is_set():
            return
        target = targets[index]
        if skip_reason is None:
            health.started_check()
            try:
                provider = http_provider if target.get("provider", "http") == "http" else https_provider
                result = await provider.check(target)
            finally:
                checking.remove(index)
                health.in_flight -= 1
            if result["reason"] == "timeout":
                health.timeouts += 1
        else:
            # A slow write on one target is not saturation of the GET slots.
            if skip_reason == "concurrency_limit":
                health.skipped += 1
            result = {"status": "SKIPPED", "reason": skip_reason,
                      "http_status": None, "duration_ms": 0}
        # Capture completion before a slow DB writer can delay this result.
        result = {**result, "observed_ms": time.time_ns() // 1_000_000}
        # Keep completed results in FIFO order even if the lock wait is cancelled.
        # Each still occupies one of the target's outstanding jobs.
        ready.append((target, planned_ms, result))
        async with output:
            if not stop.is_set():
                try:
                    await emit(*ready.popleft())
                except Exception:
                    # Close admission before another task takes the output lock.
                    stop.set()
                    raise

    stopping = asyncio.create_task(stop.wait())
    try:
        while not stop.is_set():
            now = _now_ms()
            if not due:
                # Anchor the initial tick to this same clock pair. Sampling
                # monotonic milliseconds twice can straddle a rounding boundary.
                due = [now] * len(targets)
            # Refresh the wall-clock conversion, never the monotonic cadence.
            epoch_offset = time.time_ns() // 1_000_000 - now
            # Only admitted targets move to the back. A full round of skips must
            # not restore the same winners when several targets share a period.
            for index in sorted(range(len(targets)), key=priority.__getitem__):
                if due[index] > now or outstanding[index] >= _MAX_JOBS_PER_TARGET:
                    continue
                interval = intervals[index]
                # Resume on the latest tick after a pause, without a catch-up burst.
                planned = now - (now - due[index]) % interval
                due[index] = planned + interval
                # All prior observations, including SKIPPED writes, count until
                # their emit task completes. Completion order cannot unblock a
                # target while an older GET or output is still outstanding.
                if outstanding[index] > 0:
                    skip_reason = "target_busy"
                elif len(checking) >= concurrency:
                    skip_reason = "concurrency_limit"
                else:
                    skip_reason = None
                admitted = skip_reason is None
                if admitted:
                    checking.add(index)
                    priority[index] = next(turns)
                task = asyncio.create_task(observe(index, epoch_offset + planned, skip_reason))
                jobs[task] = index
                outstanding[index] += 1

            # Full targets resume on completion. Their overdue timers must not spin.
            next_due = min((tick for tick, size in zip(due, outstanding)
                            if size < _MAX_JOBS_PER_TARGET), default=None)
            delay = None if next_due is None else max(0, next_due - _now_ms()) / 1000
            done, _ = await asyncio.wait([stopping, *jobs], timeout=delay,
                                         return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is stopping:
                    continue
                index = jobs.pop(task)
                outstanding[index] -= 1
                task.result()
    finally:
        remaining = [stopping, *jobs]
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)
        # Cancellation may race an emit task finishing its local journal write.
        # Do not turn a late write failure into a clean scheduler shutdown.
        for task in remaining:
            if not task.cancelled():
                task.result()

    # The sink defers read-only telemetry failures until this FIFO drains.
    # A write failure propagates through task.result() or writer.result()
    # and ends admission immediately. Give each completed result the same
    # cancellation contract as the active writer: start admission, then
    # cancel at the first suspension. The journal finishes its local work
    # in finally, while a stalled sink cannot hold shutdown indefinitely.
    loop = asyncio.get_running_loop()
    while ready:
        writer = asyncio.create_task(emit(*ready.popleft()))
        loop.call_soon(writer.cancel)
        await asyncio.gather(writer, return_exceptions=True)
        if not writer.cancelled():
            writer.result()
