"""Process-local telemetry. Never part of an observation or its durable key."""

import resource
import time


def _resources():
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF)
    except (OSError, ValueError):
        return None, None
    # Linux reports the high water mark in KiB, not current allocated bytes.
    return int((usage.ru_utime + usage.ru_stime) * 1000), usage.ru_maxrss


class Health:
    """One run, mutated on the event loop only. Snapshots hold no live state."""

    def __init__(self, concurrency):
        self.started = time.monotonic_ns()
        self.concurrency = concurrency
        self.in_flight = 0
        self.peak = 0
        self.timeouts = 0
        self.skipped = 0
        self.retries = 0
        self._last_write = None
        self.retry_ms = 0
        self.database = "NOT_CHECKED"
        self.revision = None
        self.phase = "STARTING"

    def started_check(self):
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)

    def database_reply(self, status, sample, action):
        # One FIFO consumer. Once the head changes, this process cannot retry the old head.
        key = sample["sequence"], sample["observation_id"]
        if action in ("first_write", "resubmitted"):
            if self._last_write == key:
                self.retries += 1
            self._last_write = key
        if status is not None:
            self.database = status

    def snapshot(self):
        cpu, rss = _resources()
        return {
            "phase": self.phase, "active_revision": self.revision,
            "uptime_ms": (time.monotonic_ns() - self.started) // 1_000_000,
            "cpu_ms": cpu, "peak_rss_kib": rss,
            "in_flight": self.in_flight, "peak_in_flight": self.peak,
            "concurrency_limit": self.concurrency, "timeout_count": self.timeouts,
            "skipped_count": self.skipped, "database": self.database,
            "db_retry_count": self.retries, "retry_ms": self.retry_ms,
        }
