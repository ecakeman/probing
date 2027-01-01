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
from uuid import UUID, uuid4

from config import _unique


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SIDECARS = ("-journal", "-wal", "-shm", "-blocked", "-guard")
_EMPTY_GUARD = b"0" + bytes(40)
_audit = logging.getLogger("storage.audit")
_audit.addHandler(logging.NullHandler())
_FIELDS = {"observation_id", "probe_id", "sequence", "target_id", "service_id", "revision",
           "planned_ms", "observed_ms", "status", "reason", "http_status", "duration_ms", "stale_ms"}


class JournalError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class ExpiryError(JournalError):
    """Failure in the writable part of a stats request."""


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
    return db, limit * page_size


def _size(path, *, missing=None):
    """A failed telemetry read must not interrupt the writer or follow links."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return missing
    except OSError:
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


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


def _guard_record(row, attempt):
    # Only the first byte is overwritten in the failure path. The rest binds
    # it to the delivery whose full envelope is checked against the FIFO head.
    return b"0" + row[0].to_bytes(8) + UUID(row[1]).bytes + UUID(attempt).bytes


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
        marker_path = Path(str(self._path) + "-blocked")
        self._guard_path = Path(str(self._path) + "-guard")
        with _errors(), ExitStack() as resources:
            marker_present = marker_path.exists()
            guard_present = self._guard_path.exists()
            if (marker_present or guard_present) and (not self._path.exists() or self._path.stat().st_size == 0):
                raise JournalError("blocked_evidence_incomplete")
            db, self._limit = _open(Path(path), max_bytes, resources)
            self._db = db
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
                elif db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='blocked'").fetchone():
                    pass
                elif marker_present:
                    # Do not mutate an old database until its sidecar has been
                    # read and cross-checked by blocked_info().
                    pass
                else:
                    db.execute("""CREATE TABLE IF NOT EXISTS blocked (seq INTEGER PRIMARY KEY, id TEXT NOT NULL,
                                  body TEXT NOT NULL, reason TEXT NOT NULL) STRICT""")
                if db.execute("SELECT probe FROM state LIMIT 2").fetchall() != [(probe_id,)]:
                    raise JournalError("probe_mismatch")
            # Reserve space before filling the queue, including at its page ceiling.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery'").fetchone():
                if guard_present or marker_present:
                    raise JournalError("blocked_evidence_incomplete")
                db.execute("""CREATE TABLE delivery (slot INTEGER PRIMARY KEY,
                    seq INTEGER, id TEXT, body TEXT, attempt TEXT, phase TEXT, reserve TEXT) STRICT""")
                with db:
                    db.execute("INSERT INTO delivery VALUES (1,NULL,NULL,NULL,NULL,NULL,?)",
                               (" " * 2048,))
            if db.execute("SELECT slot FROM delivery").fetchall() != [(1,)]:
                raise JournalError("blocked_evidence_incomplete")
            # Keep a private, allocated byte open before any MySQL operation.
            # Even if SQLite cannot commit and a new marker cannot be created,
            # an in-place failure latch does not need a new directory entry.
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                self._guard = os.open(self._guard_path, flags)
            except FileNotFoundError:
                if marker_present or db.execute("SELECT 1 FROM delivery WHERE seq IS NOT NULL OR phase IS NOT NULL").fetchone():
                    raise JournalError("blocked_evidence_incomplete") from None
                self._guard = os.open(self._guard_path, flags | os.O_CREAT | os.O_EXCL, 0o600)
                resources.callback(os.close, self._guard)
                if os.write(self._guard, _EMPTY_GUARD) != len(_EMPTY_GUARD):
                    raise JournalError("journal_io")
            else:
                resources.callback(os.close, self._guard)
            _private_file(os.fstat(self._guard))
            os.fsync(self._guard)
            self._sync_directory()
            self._claimed = None
            self._failed = False
            self._verify = False
            self._resources = resources.pop_all()

    @property
    def cursor(self):
        with _errors():
            return self._db.execute("SELECT cursor FROM state").fetchone()[0]

    def _expire(self, now_ms):
        if not _integer(now_ms):
            raise JournalError("invalid_time")
        self.blocked_info()
        # Bound each rollback journal when a long outage expires a backlog at once.
        batch = 256
        while True:
            with self._db as db:
                count = db.execute("""DELETE FROM queue WHERE seq IN (
                    SELECT seq FROM queue WHERE enqueued <= ? AND seq != ?
                      AND NOT EXISTS (SELECT 1 FROM blocked)
                      AND NOT EXISTS (SELECT 1 FROM delivery WHERE seq IS NOT NULL)
                      ORDER BY enqueued LIMIT ?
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

    def recovery_pending(self):
        with _errors():
            return self._db.execute("SELECT seq FROM delivery").fetchone()[0] is not None

    @property
    def needs_verification(self):
        return self._verify

    def claim(self, now_ms):
        if self._inflight:
            raise JournalError("journal_busy")
        info = self.blocked_info()
        if info is not None:
            raise JournalError("blocked_" + info["reason"])
        sample = self.peek(now_ms)
        if sample is not None:
            row = _pack(sample, self._probe)
            with _errors():
                self._verify = self.recovery_pending()
                if self._verify:
                    attempt = self._db.execute("SELECT attempt FROM delivery").fetchone()[0]
                else:
                    attempt = self._prepare(row)
                self._claimed = (row, attempt)
            self._inflight = sample["sequence"]
        return sample

    def _prepare(self, row):
        attempt = str(uuid4())
        with _errors():
            with self._db as db:
                db.execute("""UPDATE delivery SET seq=?, id=?, body=?, attempt=?,
                              phase='preparing', reserve=? WHERE slot=1""",
                           (*row, attempt, str(os.fstat(self._guard).st_ino)))
            record = _guard_record(row, attempt)
            if os.pwrite(self._guard, record, 0) != len(record):
                raise JournalError("blocked_guard_write")
            os.fsync(self._guard)
            self._sync_directory()
            with self._db as db:
                db.execute("UPDATE delivery SET phase='inflight' WHERE slot=1")
                self.blocked_info()
        return attempt

    def _sync_directory(self):
        directory = os.open(self._path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def blocked_info(self):
        """Verify the actual head, independent completion and both conflict records."""
        with _errors():
            info = os.fstat(self._guard)
            _private_file(info)
            guard = os.pread(self._guard, len(_EMPTY_GUARD) + 1, 0)
            if (self._failed or not os.path.samestat(info, self._guard_path.lstat())
                    or len(guard) != len(_EMPTY_GUARD) or guard[:1] != b"0"):
                raise JournalError("blocked_evidence_incomplete")
        marker = Path(str(self._path) + "-blocked")
        value = None
        try:
            with marker.open("r", encoding="utf-8") as stream:
                value = json.load(stream, object_pairs_hook=_unique)
            if (not isinstance(value, dict)
                    or set(value) != {"format", "sequence", "observation_id", "reason", "body", "attempt"}
                    or not _integer(value["format"], 3, 3)
                    or not _integer(value["sequence"], 1)):
                raise JournalError("blocked_marker_invalid")
        except FileNotFoundError:
            pass
        except (ValueError, RecursionError, OSError):
            raise JournalError("blocked_marker_invalid") from None
        with _errors():
            table = self._db.execute("SELECT seq,id,body,reason FROM blocked ORDER BY seq").fetchall()
            delivery = self._db.execute("SELECT seq,id,body,attempt,phase,reserve FROM delivery WHERE slot=1").fetchone()
            head = self._db.execute("SELECT seq,id,body FROM queue ORDER BY seq LIMIT 1").fetchone()
            if delivery is None:
                raise JournalError("blocked_evidence_incomplete")
            if delivery[4] is None:
                if delivery[:4] != (None,) * 4 or delivery[5] != " " * 2048:
                    raise JournalError("blocked_evidence_incomplete")
            elif (delivery[:3] != head or delivery[5] != str(info.st_ino)
                  or not isinstance(delivery[3], str) or guard != _guard_record(head, delivery[3])):
                raise JournalError("blocked_evidence_mismatch")
            phase = delivery[4]
            if value is None and not table and phase in (None, "inflight"):
                return None
            if value is None or len(table) != 1 or phase != "complete":
                raise JournalError("blocked_evidence_incomplete")
            expected = {"format": 3, "sequence": delivery[0], "observation_id": delivery[1],
                        "body": delivery[2], "attempt": delivery[3], "reason": table[0][3]}
            if value != expected or table[0][:3] != head or table[0][3] != "observation_conflict":
                raise JournalError("blocked_evidence_mismatch")
            return {"sequence": head[0], "observation_id": head[1], "reason": table[0][3]}

    def block(self, sample, reason="observation_conflict"):
        """Complete only after the conflict row and sidecar are independently durable."""
        row = _pack(sample, self._probe)
        marker = Path(str(self._path) + "-blocked")
        if self._claimed is None:
            # Direct callers must use the same preparation as replay_one.
            info = self.blocked_info()
            with _errors():
                head = self._db.execute("SELECT seq,id,body FROM queue ORDER BY seq LIMIT 1").fetchone()
                if head != row:
                    raise JournalError("block_mismatch")
                if info is not None:
                    if info["reason"] != reason:
                        raise JournalError("blocked_evidence_mismatch")
                    return
                if self.recovery_pending():
                    attempt = self._db.execute("SELECT attempt FROM delivery").fetchone()[0]
                else:
                    attempt = self._prepare(row)
        else:
            # No fallible read before attempting to record a known conflict.
            claimed, attempt = self._claimed
            if claimed != row:
                raise JournalError("block_mismatch")
        intent_error = None
        try:
            with _errors(), self._db as db:
                changed = db.execute("""UPDATE delivery SET phase='conflict_pending'
                    WHERE slot=1 AND phase='inflight' AND seq=? AND id=? AND body=? AND attempt=?
                    AND seq=(SELECT min(seq) FROM queue)""", (*row, attempt))
                if changed.rowcount != 1:
                    raise JournalError("blocked_evidence_mismatch")
            with _errors(), self._db as db:
                db.execute("UPDATE delivery SET phase='conflict' WHERE slot=1")
        except JournalError as error:
            intent_error = error
            self._failed = True
            # A failed first UPDATE or COMMIT can leave only ordinary inflight
            # state. Latch the failure even when creating -blocked will fail.
            # Never let failure of one channel skip the independent marker.
            try:
                if os.pwrite(self._guard, b"1", 0) != 1:
                    raise OSError("short guard write")
                os.fsync(self._guard)
            except OSError:
                intent_error = JournalError("blocked_guard_write")
        payload = json.dumps({"format": 3, "sequence": row[0], "observation_id": row[1],
                              "reason": reason, "body": row[2], "attempt": attempt},
                             sort_keys=True, separators=(",", ":"))
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            self._sync_directory()
        except FileExistsError:
            self.blocked_info()
            raise JournalError("blocked_evidence_incomplete") from None
        except OSError:
            raise JournalError("blocked_marker_write") from None
        if intent_error is not None:
            raise intent_error
        with _errors(), self._db as db:
            db.execute("INSERT INTO blocked VALUES (?,?,?,?)", (*row, reason))
        # This independent completion record is written only after successful
        # sidecar/directory sync and the blocked row's committed transaction.
        with _errors(), self._db as db:
            db.execute("UPDATE delivery SET phase='complete' WHERE slot=1")
        self.blocked_info()
        self._claimed = None

    def release(self):
        self._inflight = 0
        self._claimed = None

    def ack(self, sample):
        """Call only after MySQL confirmed this exact observation."""
        row = _pack(sample, self._probe)
        if self.blocked_info() is not None:
            raise JournalError("blocked_observation_conflict")
        with _errors(), self._db as db:
            deleted = db.execute("""DELETE FROM queue WHERE seq=? AND id=? AND body=?
                                    AND seq=(SELECT min(seq) FROM queue)""", row)
            if deleted.rowcount != 1:
                raise JournalError("ack_mismatch")
            db.execute("UPDATE state SET pending=pending-1")
            db.execute("""UPDATE delivery SET seq=NULL,id=NULL,body=NULL,attempt=NULL,
                          phase=NULL,reserve=? WHERE slot=1""", (" " * 2048,))

    def stats(self, now_ms, *, expire=True):
        if expire:
            try:
                with _errors():
                    self._expire(now_ms)
            except JournalError as error:
                raise ExpiryError(error.code) from error
        with _errors():
            pending, capacity, expired, reason = self._db.execute(
                "SELECT pending, capacity, expired, last_gap FROM state").fetchone()
            oldest = self._db.execute("SELECT min(enqueued) FROM queue").fetchone()[0]
            blocked = self._db.execute("SELECT seq, id, reason FROM blocked ORDER BY seq LIMIT 1").fetchone()
            return {"pending": pending, "gap_count": capacity + expired, "last_gap": reason,
                    "capacity_count": capacity, "expired_count": expired,
                    "file_bytes": _size(self._path), "limit_bytes": self._limit,
                    "rollback_bytes": _size(str(self._path) + "-journal", missing=0), "ttl_ms": self._ttl,
                    "oldest_age_ms": max(0, now_ms - oldest) if oldest is not None else 0,
                    "blocked": blocked is not None,
                    "blocked_sequence": blocked[0] if blocked else None,
                    "blocked_reason": blocked[2] if blocked else None}

    def close(self):
        with _errors():
            self._resources.close()
