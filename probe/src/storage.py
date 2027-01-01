"""MySQL persistence for one Probe's validated configurations and observations."""

import contextlib
import json
import logging
import socket
import sys
import threading
import time

import pymysql
from pymysql.constants import ER

from capabilities import VERSION

_audit = logging.getLogger(__name__ + ".audit")
_audit.addHandler(logging.NullHandler())


class Unavailable(Exception):
    """The caller cannot assume that the operation was committed."""

    code = "db_unavailable"


class Conflict(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


_TABLES = (
    """CREATE TABLE IF NOT EXISTS config_revisions (
        probe_id VARCHAR(64) NOT NULL,
        revision BIGINT NOT NULL CHECK (revision > 0),
        digest VARCHAR(128) NOT NULL,
        config LONGTEXT NOT NULL CHECK (JSON_VALID(config)),
        capability_version VARCHAR(64) NOT NULL,
        created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        activated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY (probe_id, revision)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin""",
    """CREATE TABLE IF NOT EXISTS probe_status (
        probe_id VARCHAR(64) PRIMARY KEY,
        active_revision BIGINT NOT NULL DEFAULT 0,
        last_sequence BIGINT NOT NULL DEFAULT 0,
        observation_count BIGINT NOT NULL DEFAULT 0,
        gap_count BIGINT GENERATED ALWAYS AS (last_sequence - observation_count),
        last_contact TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
        last_success_ms BIGINT,
        target_status JSON NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin""",
    """CREATE TABLE IF NOT EXISTS observations (
        observation_id VARCHAR(36) PRIMARY KEY,
        probe_id VARCHAR(64) NOT NULL,
        `sequence` BIGINT NOT NULL CHECK (`sequence` > 0),
        target_id VARCHAR(64) NOT NULL,
        service_id VARCHAR(64) NOT NULL,
        revision BIGINT NOT NULL,
        planned_ms BIGINT NOT NULL,
        observed_ms BIGINT NOT NULL,
        status ENUM('HEALTHY','UNHEALTHY','UNAVAILABLE','SKIPPED') NOT NULL,
        reason VARCHAR(64) NOT NULL,
        http_status SMALLINT UNSIGNED,
        duration_ms BIGINT UNSIGNED NOT NULL,
        stale_ms BIGINT UNSIGNED NOT NULL,
        UNIQUE (probe_id, `sequence`),
        FOREIGN KEY (probe_id, revision) REFERENCES config_revisions (probe_id, revision)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin""",
)

_COLUMNS = """observation_id, probe_id, `sequence`, target_id, service_id, revision, planned_ms,
              observed_ms, status, reason, http_status, duration_ms, stale_ms"""
_INSERT = f"""INSERT INTO observations ({_COLUMNS}) VALUES (
    %(observation_id)s, %(probe_id)s, %(sequence)s, %(target_id)s, %(service_id)s,
    %(revision)s, %(planned_ms)s, %(observed_ms)s, %(status)s, %(reason)s,
    %(http_status)s, %(duration_ms)s, %(stale_ms)s
)"""


def _observation_conflict(sample):
    _audit.warning("observation_conflict observation_id=%s sequence=%s",
                   sample["observation_id"], sample["sequence"])
    return Conflict("observation_conflict")


def _record_target(targets, sample):
    """Advance each cursor independently, even if delivery is out of order."""
    target = targets.setdefault(sample["target_id"], {})
    sequence = sample["sequence"]
    status = sample["status"]
    observed = sample["observed_ms"]
    if sequence > target.get("last_attempt_sequence", 0):
        target.update(service_id=sample["service_id"], last_attempt_sequence=sequence,
                      last_attempt_ms=observed, last_attempt_status=status, last_reason=sample["reason"])
    if status in ("HEALTHY", "UNHEALTHY") and sequence > target.get("last_valid_sequence", 0):
        target.update(last_valid_sequence=sequence, last_valid_ms=observed,
                      last_valid_status=status, stale_ms=sample["stale_ms"])
    if status == "HEALTHY" and sequence > target.get("last_success_sequence", 0):
        target.update(last_success_sequence=sequence, last_success_ms=observed)


class Store:
    def __init__(self, *, unix_socket, user, password, database):
        self._socket = unix_socket
        self._options = dict(user=user, password=password, database=database)
        self._closed = False
        self._streams = set()
        self._guard = threading.Lock()

    def close(self):
        """Interrupt blocked I/O. An interrupted transaction is never an acknowledgement."""
        with self._guard:
            self._closed = True
            for stream in self._streams:
                stream.interrupt()

    @contextlib.contextmanager
    def _connected(self):
        with _Stream(self._guard) as stream:
            stream.settimeout(1)
            stream.connect(self._socket)
            with self._guard:
                if self._closed:
                    raise Cancelled(Cancelled.code)
                self._streams.add(stream)
            try:
                yield stream
            finally:
                with self._guard:
                    self._streams.discard(stream)

    @contextlib.contextmanager
    def _transaction(self):
        # Own the socket before connect: a failed connect must also close its descriptor.
        recognized = None
        try:
            with self._connected() as stream:
                db = pymysql.connect(**self._options, defer_connect=True, autocommit=False,
                                     read_timeout=3, write_timeout=3,
                                     cursorclass=pymysql.cursors.DictCursor)
                failure = None
                try:
                    db.connect(sock=stream)
                    try:
                        with db.cursor() as cursor:
                            try:
                                yield cursor
                            except Conflict as error:
                                recognized = error
                                raise
                        db.commit()
                    except BaseException as error:
                        failure = error
                        # Preserve the domain exception (especially Conflict)
                        # even if rollback loses the socket concurrently.
                        try:
                            db.rollback()
                        except BaseException:
                            _audit.warning("mysql_rollback_failed while preserving transaction error")
                        raise
                finally:
                    pending_exception = sys.exc_info()[0] is not None
                    try:
                        db.close()
                    except BaseException:
                        if failure is None and not pending_exception:
                            raise
                        _audit.warning("mysql_close_failed while preserving transaction error")
        # PyMySQL can also raise RuntimeError for a missing authentication dependency.
        except BaseException as error:
            if recognized is not None:
                raise recognized from None
            if isinstance(error, (pymysql.MySQLError, OSError, UnicodeError, RuntimeError)):
                raise Unavailable(Unavailable.code) from None
            raise

    def initialize(self):
        """Explicit setup only. MySQL commits DDL separately, so every step is repeatable."""
        with self._transaction() as cursor:
            for statement in _TABLES:
                cursor.execute(statement)

    def activate(self, probe_id, revision, digest, config):
        canonical = json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self._transaction() as cursor:
            # Both first activation and subsequent writers serialize on this Probe row.
            cursor.execute("""INSERT INTO probe_status (probe_id, target_status) VALUES (%s, JSON_OBJECT())
                              ON DUPLICATE KEY UPDATE probe_id = probe_id""", (probe_id,))
            cursor.execute("""SELECT active_revision, last_sequence FROM probe_status
                              WHERE probe_id = %s FOR UPDATE""", (probe_id,))
            current = cursor.fetchone()
            if revision < current["active_revision"]:
                raise Conflict("stale_revision")
            if revision == current["active_revision"]:
                cursor.execute("""SELECT digest, config FROM config_revisions
                                  WHERE probe_id = %s AND revision = %s""", (probe_id, revision))
                if cursor.fetchone() != {"digest": digest, "config": canonical}:
                    raise Conflict("revision_conflict")
            else:
                cursor.execute("""INSERT INTO config_revisions
                                  (probe_id, revision, digest, config, capability_version)
                                  VALUES (%s, %s, %s, %s, %s)""",
                               (probe_id, revision, digest, canonical, VERSION))
                cursor.execute("""UPDATE probe_status SET active_revision = %s,
                                  last_success_ms = NULL, target_status = JSON_OBJECT()
                                  WHERE probe_id = %s""", (revision, probe_id))
            return current["last_sequence"]

    def history(self, probe_id, revision):
        with self._transaction() as cursor:
            cursor.execute("""SELECT target_status FROM probe_status
                              WHERE probe_id = %s AND active_revision = %s""", (probe_id, revision))
            row = cursor.fetchone()
            if not row:
                raise Conflict("stale_revision")
            return json.loads(row["target_status"])

    def verify(self, sample):
        """Read both identities after indeterminate delivery, without inserting."""
        with self._transaction() as cursor:
            cursor.execute(f"SELECT {_COLUMNS} FROM observations WHERE observation_id=%s",
                           (sample["observation_id"],))
            by_id = cursor.fetchone()
            cursor.execute(f"SELECT {_COLUMNS} FROM observations WHERE probe_id=%s AND `sequence`=%s",
                           (sample["probe_id"], sample["sequence"]))
            by_sequence = cursor.fetchone()
            if by_id is None and by_sequence is None:
                return False
            if by_id == sample and by_sequence == sample:
                return True
            raise _observation_conflict(sample)

    def append(self, sample):
        probe_id = sample["probe_id"]
        with self._transaction() as cursor:
            cursor.execute("""SELECT active_revision, target_status FROM probe_status
                              WHERE probe_id = %s FOR UPDATE""", (probe_id,))
            current = cursor.fetchone()
            if not current or sample["revision"] > current["active_revision"]:
                raise _observation_conflict(sample)
            try:
                cursor.execute(_INSERT, sample)
            except pymysql.IntegrityError as error:
                if error.args[0] == ER.DUP_ENTRY:
                    cursor.execute(f"""SELECT {_COLUMNS} FROM observations
                                       WHERE observation_id = %s FOR SHARE""",
                                   (sample["observation_id"],))
                    if cursor.fetchone() == sample:
                        return
                elif error.args[0] != ER.NO_REFERENCED_ROW_2:
                    raise
                raise _observation_conflict(sample) from None

            # Late revisions contribute to the restart cursor, never to active target health.
            cursor.execute("""UPDATE probe_status SET last_sequence = GREATEST(last_sequence, %s),
                              observation_count = observation_count + 1 WHERE probe_id = %s""",
                           (sample["sequence"], probe_id))
            if sample["revision"] == current["active_revision"]:
                targets = json.loads(current["target_status"])
                _record_target(targets, sample)
                latest = max(targets.values(), key=lambda target: target.get("last_success_sequence", 0))
                cursor.execute("""UPDATE probe_status SET target_status = %s, last_success_ms = %s
                                  WHERE probe_id = %s""",
                               (json.dumps(targets), latest.get("last_success_ms"), probe_id))


class Cancelled(Unavailable):
    """Store.close interrupted delivery locally. No new database verdict."""


class _Stream(socket.socket):
    """Cancel between bounded waits, without manufacturing a socket error via shutdown."""

    def __init__(self, guard):
        super().__init__(socket.AF_UNIX)
        self._guard = guard
        self._interrupted = False

    def interrupt(self):
        self._interrupted = True

    def _transfer(self, deadline, operation, *args):
        # Only the I/O owner touches the socket. A later close cannot change
        # an EOF, transport error or expired driver deadline into cancellation.
        timeout = self.gettimeout()
        try:
            while True:
                with self._guard:
                    if self._interrupted:
                        raise Cancelled(Cancelled.code)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out")
                self.settimeout(min(remaining, 0.05))
                try:
                    return operation(*args)
                except TimeoutError as error:
                    # Retry only our short wait, never a kernel ETIMEDOUT.
                    if error.errno is not None or time.monotonic() >= deadline:
                        raise
        finally:
            self.settimeout(timeout)

    def recv_into(self, *args):
        return self._transfer(time.monotonic() + self.gettimeout(), super().recv_into, *args)

    def sendall(self, data, flags=0):
        # A sendall timeout hides partial progress. Send only the remaining
        # bytes on each attempt and retain one deadline for the whole packet.
        deadline = time.monotonic() + self.gettimeout()
        pending = memoryview(data).cast("B")
        while pending:
            sent = self._transfer(deadline, super().send, pending, flags)
            if not sent:
                raise ConnectionError("socket closed during write")
            pending = pending[sent:]
