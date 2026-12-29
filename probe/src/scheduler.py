"""Periodic HTTP checks for one active target list."""

import asyncio
import time
from itertools import count

import http_provider
from capabilities import MAX_TARGETS


def _now_ms():
    return time.monotonic_ns() // 1_000_000


async def run(targets, emit, stop, *, concurrency=4):
    """Run on a fixed cadence, with at most one outstanding job per target."""
    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("concurrency must be a positive integer")
    if len(targets) > MAX_TARGETS or len({t["target_id"] for t in targets}) != len(targets):
        raise ValueError("too many or duplicate targets")
    if not targets or stop.is_set():
        return

    intervals = [t["budget"]["interval_ms"] for t in targets]
    if any(type(ms) is not int or ms <= 0 for ms in intervals):
        raise ValueError("interval_ms must be a positive integer")

    due = []
    turns = count()
    priority = [next(turns) for _ in targets]
    checking = set()
    pending = {}
    jobs = set()
    output = asyncio.Lock()

    async def observe(index, planned_ms, admitted):
        if stop.is_set():
            return
        target = targets[index]
        if admitted:
            try:
                result = await http_provider.check(target)
            finally:
                checking.remove(index)
        else:
            result = {"status": "SKIPPED", "reason": "concurrency_limit",
                      "http_status": None, "duration_ms": 0}
        # Capture completion before a slow DB writer can delay this result.
        result = {**result, "observed_ms": time.time_ns() // 1_000_000}
        # The sink can assign probe-wide sequences without concurrent writes.
        async with output:
            if not stop.is_set():
                try:
                    await emit(target, planned_ms, result)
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
                if due[index] > now:
                    continue
                interval = intervals[index]
                # Resume on the latest tick after a pause, without a catch-up burst.
                planned = now - (now - due[index]) % interval
                due[index] = planned + interval
                if index in pending:
                    # This target already has an admitted observation waiting on
                    # HTTP or persistence. Record the missed cadence explicitly.
                    jobs.add(asyncio.create_task(observe(index, epoch_offset + planned, False)))
                    continue
                admitted = len(checking) < concurrency
                if admitted:
                    checking.add(index)
                    priority[index] = next(turns)
                task = asyncio.create_task(observe(index, epoch_offset + planned, admitted))
                jobs.add(task)
                if admitted:
                    pending[index] = task

            delay = max(0, min(due) - _now_ms()) / 1000
            done, _ = await asyncio.wait([stopping, *jobs], timeout=delay,
                               return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is stopping:
                    continue
                jobs.remove(task)
                for index, current in list(pending.items()):
                    if current is task:
                        del pending[index]
                        break
                task.result()
    finally:
        remaining = [stopping, *jobs]
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)
