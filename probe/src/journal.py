"""Single-writer recovery queue. MySQL owns the acknowledged observations."""

import errno
import fcntl
import json
import logging
import os
import re
import sqlite3
import stat
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from uuid import UUID


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SIDECARS = ("-journal", "-wal", "-shm", "-blocked")
_audit = logging.getLogger("storage.audit")
_audit.addHandler(logging.NullHandler())
_FIELDS = {"observation_id", "probe_id", "sequence", "target_id", "service_id", "revision",
           "planned_ms", "observed_ms", "status", "reason", "http_status", "duration_ms", "stale_ms"}


class JournalError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@contextmanager
def _errors():
    try:
        yield
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 255
        if code == sqlite3.SQLITE_FULL:
            raise JournalError("disk_full") from None
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise JournalError("journal_busy") from None
        raise JournalError("journal_io") from None
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise JournalError("disk_full") from None
        raise JournalError("journal_io") from None
    except (ValueError, OverflowError, RecursionError):
        raise JournalError("journal_io") from None


def _private_file(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise JournalError("unsafe_path")


def _open(path, max_bytes, resources):
    parent = path.parent
    if (not path.is_absolute() or ".." in path.parts or path.name.endswith(_SIDECARS)
            or any(p.is_symlink() for p in path.parents)):
        raise JournalError("unsafe_path")
    directory = parent.stat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid()
            or stat.S_IMODE(directory.st_mode) != 0o700):
        raise JournalError("unsafe_path")
    # A crash can leave a hot rollback journal. Only SQLite may recover it.
    for suffix in ("", *_SIDECARS):
        try:
            _private_file(os.lstat(str(path) + suffix))
        except FileNotFoundError:
            pass
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    resources.callback(os.close, fd)
    info = os.fstat(fd)
    _private_file(info)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise JournalError("journal_busy") from None
    uri = path.as_uri() + "?mode=rw"
    db = resources.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0)))
    if not os.path.samestat(info, path.lstat()):
        raise JournalError("unsafe_path")
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA locking_mode=EXCLUSIVE")
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
        raise JournalError("invalid_journal")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA journal_size_limit=0")
    db.execute("PRAGMA secure_delete=ON")
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    limit = max_bytes // page_size
    applied = db.execute(f"PRAGMA max_page_count={limit}").fetchone()[0]
    if path.stat().st_size > max_bytes or applied != limit:
        raise JournalError("capacity_too_small")
    return db


def _integer(value, low=0, high=2**63 - 1):
    return type(value) is int and low <= value <= high


def _pack(sample, probe_id):
    if not isinstance(sample, dict) or sample.keys() != _FIELDS or sample["probe_id"] != probe_id:
        raise JournalError("invalid_sample")
    if (not all(isinstance(sample[key], str) and _ID.fullmatch(sample[key])
                for key in ("target_id", "service_id", "reason", "observation_id"))
            or not _integer(sample["sequence"], 1) or not _integer(sample["revision"], 1)
            or not all(_integer(sample[key]) for key in ("planned_ms", "observed_ms", "duration_ms"))
            or not _integer(sample["stale_ms"], 1, 604_800_000)
            or sample["status"] not in ("HEALTHY", "UNHEALTHY", "UNAVAILABLE", "SKIPPED")
            or sample["http_status"] is not None and not _integer(sample["http_status"], 100, 599)):
        raise JournalError("invalid_sample")
    try:
        observation = UUID(sample["observation_id"])
    except ValueError:
        raise JournalError("invalid_sample") from None
    if observation.version != 4 or str(observation) != sample["observation_id"]:
        raise JournalError("invalid_sample")
    body = sample.copy()
    del body["probe_id"]
    sequence = body.pop("sequence")
    identity = body.pop("observation_id")
    return sequence, identity, json.dumps(body, sort_keys=True, separators=(",", ":"))


class Journal:
    def __init__(self, *, path, max_bytes, ttl_ms, probe_id):
        if (not isinstance(path, (str, Path))
                or not isinstance(probe_id, str) or not _ID.fullmatch(probe_id)
                or not _integer(max_bytes, 65536, 1 << 30) or not _integer(ttl_ms, 1, 604_800_000)):
            raise JournalError("invalid_config")
        self._probe = probe_id
        self._path = Path(path)
        self._ttl = ttl_ms
        self._inflight = 0
        with _errors(), ExitStack() as resources:
            self._db = db = _open(Path(path), max_bytes, resources)
            empty = db.execute("PRAGMA page_count").fetchone()[0] == 0
            with db:
                db.execute("BEGIN EXCLUSIVE")
                if empty:
                    # Keep a dedicated metadata page writable even at the page limit.
                    db.execute("""CREATE TABLE state (probe TEXT, cursor INTEGER, pending INTEGER,
                                  capacity INTEGER, expired INTEGER, last_gap TEXT) STRICT""")
                    db.execute("INSERT INTO state VALUES (?, 0, 0, 0, 0, NULL)", (probe_id,))
                    db.execute("""CREATE TABLE queue (seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
                                  body TEXT NOT NULL, enqueued INTEGER NOT NULL) STRICT""")
                    db.execute("CREATE INDEX expiry ON queue(enqueued)")
                    db.execute("""CREATE TABLE blocked (seq INTEGER PRIMARY KEY, id TEXT NOT NULL,
                                  body TEXT NOT NULL, reason TEXT NOT NULL) STRICT""")
                else:
                    db.execute("""CREATE TABLE IF NOT EXISTS blocked (seq INTEGER PRIMARY KEY, id TEXT NOT NULL,
                                  body TEXT NOT NULL, reason TEXT NOT NULL) STRICT""")
                if db.execute("SELECT probe FROM state LIMIT 2").fetchall() != [(probe_id,)]:
                    raise JournalError("probe_mismatch")
            self._resources = resources.pop_all()

    @property
    def cursor(self):
        with _errors():
            return self._db.execute("SELECT cursor FROM state").fetchone()[0]

    def _expire(self, now_ms):
        if not _integer(now_ms):
            raise JournalError("invalid_time")
        # Bound each rollback journal when a long outage expires a backlog at once.
        batch = 256
        while True:
            with self._db as db:
                count = db.execute("""DELETE FROM queue WHERE seq IN (
                    SELECT seq FROM queue WHERE enqueued <= ? AND seq != ?
                      AND seq NOT IN (SELECT seq FROM blocked) ORDER BY enqueued LIMIT ?
                )""", (now_ms - self._ttl, self._inflight, batch)).rowcount
                if count:
                    db.execute("""UPDATE state SET pending=pending-?, expired=expired+?, last_gap='ttl'""",
                               (count, count))
            if count < batch:
                return

    def put(self, sample, now_ms):
        row = _pack(sample, self._probe)
        sequence = row[0]

        def conflict():
            _audit.warning("observation_conflict observation_id=%s sequence=%s", row[1], sequence)
            return JournalError("observation_conflict")

        with _errors():
            self._expire(now_ms)
            if sequence <= self.cursor:
                existing = self._db.execute("SELECT seq, id, body FROM queue WHERE seq=?", (sequence,))
                if existing.fetchone() == row:
                    return True
                raise conflict()
            try:
                with self._db as db:
                    db.execute("INSERT INTO queue VALUES (?, ?, ?, ?)", (*row, now_ms))
                    db.execute("UPDATE state SET cursor=?, pending=pending+1", (sequence,))
            except sqlite3.IntegrityError:
                raise conflict() from None
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
                    raise
                # SQLITE_FULL may roll back the transaction itself. Record the loss separately.
                with self._db as db:
                    db.execute("""UPDATE state SET cursor=?, capacity=capacity+1, last_gap='capacity'""",
                               (sequence,))
                return False
            return True

    def peek(self, now_ms):
        with _errors():
            self._expire(now_ms)
            row = self._db.execute("SELECT seq, id, body FROM queue ORDER BY seq LIMIT 1").fetchone()
            if row is None:
                return None
            body = json.loads(row[2])
            if not isinstance(body, dict):
                raise JournalError("invalid_journal")
            sample = dict(body, probe_id=self._probe, sequence=row[0], observation_id=row[1])
            if _pack(sample, self._probe) != row:
                raise JournalError("invalid_journal")
            return sample

    def claim(self, now_ms):
        if self._inflight:
            raise JournalError("journal_busy")
        sample = self.peek(now_ms)
        if sample is not None:
            with _errors():
                blocked = self._db.execute("SELECT reason FROM blocked WHERE seq=? AND id=?",
                                           (sample["sequence"], sample["observation_id"])).fetchone()
            if blocked is not None:
                raise JournalError("blocked_" + blocked[0])
            self._inflight = sample["sequence"]
        return sample

    def blocked_info(self):
        """Read a persisted conflict without expiring or mutating the queue."""
        marker = Path(str(self._path) + "-blocked")
        marker_row = None
        try:
            with marker.open("r", encoding="utf-8") as stream:
                value = json.load(stream)
            if (not isinstance(value, dict) or set(value) != {"sequence", "observation_id", "reason", "body"}
                    or type(value["sequence"]) is not int or not isinstance(value["observation_id"], str)
                    or not isinstance(value["reason"], str) or not isinstance(value["body"], str)):
                raise JournalError("blocked_marker_invalid")
            marker_row = (value["sequence"], value["observation_id"], value["body"], value["reason"])
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, UnicodeError, ValueError, OSError):
            raise JournalError("blocked_marker_invalid") from None
        with _errors():
            table_row = self._db.execute("SELECT seq, id, body, reason FROM blocked ORDER BY seq LIMIT 1").fetchone()
            if marker_row is None and table_row is None:
                return None
            if marker_row is None or table_row is None or tuple(table_row) != marker_row:
                raise JournalError("blocked_evidence_incomplete")
            head = self._db.execute("SELECT seq, id, body FROM queue ORDER BY seq LIMIT 1").fetchone()
            if head != table_row[:3]:
                raise JournalError("blocked_evidence_mismatch")
            return {"sequence": table_row[0], "observation_id": table_row[1],
                    "reason": table_row[3]}

    def block(self, sample, reason="observation_conflict"):
        """Persist a terminal conflict so TTL/restart cannot bypass its head."""
        row = _pack(sample, self._probe)
        marker = Path(str(self._path) + "-blocked")
        payload = json.dumps({"sequence": row[0], "observation_id": row[1],
                              "reason": reason, "body": row[2]}, sort_keys=True, separators=(",", ":"))
        with _errors(), self._db as db:
            head = db.execute("SELECT seq, id, body FROM queue ORDER BY seq LIMIT 1").fetchone()
            if head != row:
                raise JournalError("block_mismatch")
            db.execute("INSERT OR IGNORE INTO blocked VALUES (?, ?, ?, ?)", (*row, reason))
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            fd = None
        except OSError:
            raise JournalError("blocked_marker_write") from None
        if fd is not None:
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                raise JournalError("blocked_marker_write") from None

    def release(self):
        self._inflight = 0

    def ack(self, sample):
        """Call only after MySQL confirmed this exact observation."""
        row = _pack(sample, self._probe)
        with _errors(), self._db as db:
            deleted = db.execute("""DELETE FROM queue WHERE seq=? AND id=? AND body=?
                                    AND seq=(SELECT min(seq) FROM queue)""", row)
            if deleted.rowcount != 1:
                raise JournalError("ack_mismatch")
            db.execute("UPDATE state SET pending=pending-1")

    def stats(self, now_ms):
        with _errors():
            self._expire(now_ms)
            pending, capacity, expired, reason = self._db.execute(
                "SELECT pending, capacity, expired, last_gap FROM state").fetchone()
            oldest = self._db.execute("SELECT min(enqueued) FROM queue").fetchone()[0]
            blocked = self._db.execute("SELECT seq, id, reason FROM blocked ORDER BY seq LIMIT 1").fetchone()
            return {"pending": pending, "gap_count": capacity + expired, "last_gap": reason,
                    "capacity_count": capacity, "expired_count": expired,
                    "oldest_age_ms": max(0, now_ms - oldest) if oldest is not None else 0,
                    "blocked": blocked is not None,
                    "blocked_sequence": blocked[0] if blocked else None,
                    "blocked_reason": blocked[2] if blocked else None}

    def close(self):
        with _errors():
            self._resources.close()
