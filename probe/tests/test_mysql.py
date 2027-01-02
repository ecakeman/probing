"""P1-B/C/D acceptance against the CI zipapp and isolated MySQL, without Client."""

import json
import os
import shutil
import selectors
import signal
import ssl
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

import capabilities

APP = Path(capabilities.__file__).resolve().parent
PASSWORD = "probing-test"  # CI fixture only; injected into the child via env.
INTERVAL_MS = 1000
TIMEOUT_MS = 200
TIMEOUT_EOF_MS = 700
FIELDS = (
    "observation_id", "probe_id", "sequence", "target_id", "service_id", "revision",
    "planned_ms", "observed_ms", "status", "reason", "http_status", "duration_ms", "stale_ms",
)


def epoch_ms():
    return time.time_ns() // 1_000_000


class JsonProcess:
    """Read both pipes without blocking, with one deadline across all phases."""

    def __init__(self, command, cwd, deadline):
        self.deadline = deadline
        self.buffer = bytearray()
        self.events = deque()
        self.history = []
        self.total = 0
        self.selector = selectors.DefaultSelector()
        self.proc = None
        try:
            self.proc = subprocess.Popen(
                command, cwd=cwd, env={**os.environ, "PROBING_MYSQL_PASSWORD": PASSWORD},
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0,
            )
            for stream in (self.proc.stdout, self.proc.stderr):
                os.set_blocking(stream.fileno(), False)
                self.selector.register(stream, selectors.EVENT_READ)
        except BaseException:
            self.close()
            raise

    def pump(self, deadline):
        remaining = min(deadline, self.deadline) - time.monotonic()
        if remaining <= 0:
            raise AssertionError("Probe output/exit deadline exceeded")
        for key, _ in self.selector.select(min(0.05, remaining)):
            try:
                chunk = os.read(key.fileobj.fileno(), 8192)
            except BlockingIOError:
                continue
            if not chunk:
                self.selector.unregister(key.fileobj)
                continue
            if key.fileobj is self.proc.stderr:
                raise AssertionError("Probe emitted unexpected stderr")
            self.total += len(chunk)
            if self.total > 1 << 16:
                raise AssertionError("Probe output exceeded test budget")
            self.buffer.extend(chunk)
            while b"\n" in self.buffer:
                line, _, tail = self.buffer.partition(b"\n")
                self.buffer[:] = tail
                if PASSWORD.encode() in line:
                    raise AssertionError("Probe printed the fixture password")
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    raise AssertionError("Probe stdout is not JSON lines") from None
                if not isinstance(event, dict):
                    raise AssertionError("Probe event must be an object")
                self.events.append(event)
                self.history.append(event)

    def next_event(self, deadline):
        while not self.events:
            if not self.selector.get_map():
                raise AssertionError("Probe closed its pipes before the expected event")
            self.pump(deadline)
        if time.monotonic() >= min(deadline, self.deadline):
            raise AssertionError("Probe event deadline exceeded")
        return self.events.popleft()

    def finish(self, expected, terminate=False):
        if terminate:
            if self.proc.poll() is not None:
                raise AssertionError("Probe exited before SIGTERM")
            self.proc.terminate()
        deadline = time.monotonic() + 2
        while self.proc.poll() is None or self.selector.get_map():
            self.pump(deadline)
        if self.proc.returncode != expected:
            raise AssertionError(f"Probe exited {self.proc.returncode}, expected {expected}")
        if self.buffer:
            raise AssertionError("Probe stdout ended with an incomplete JSON line")

    def close(self):
        try:
            if self.proc is not None and self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=1)
        finally:
            self.selector.close()
            if self.proc is not None:
                self.proc.stdout.close()
                self.proc.stderr.close()


class ControlledHTTP(HTTPServer):
    timeout = 0.05

    def __init__(self):
        self.mode = 200
        self.phase = 0
        self.session = 0
        self.session_requests = 0
        self.lock = threading.Condition()
        self.request_active = False
        self.stopping = threading.Event()
        self.requests = []
        super().__init__(("127.0.0.1", 0), HealthHandler)

    def serve(self):
        while not self.stopping.is_set():
            self.handle_request()

    def shutdown_request(self, request):
        if isinstance(request, ssl.SSLSocket):
            try:
                request.unwrap().close()
                return
            except OSError:
                pass
        super().shutdown_request(request)

    def process_request(self, request, client_address):
        with self.lock:
            self.request_active = True
        try:
            super().process_request(request, client_address)
        finally:
            with self.lock:
                self.request_active = False
                self.lock.notify_all()

    def switch(self, mode):
        with self.lock:
            if not self.lock.wait_for(lambda: not self.request_active, timeout=1):
                raise AssertionError("Previous HTTP request did not finish before the next phase")
            self.mode = mode
            self.phase += 1
            return self.phase

    def begin_session(self):
        with self.lock:
            self.session += 1
            self.session_requests = 0
            return self.session

    def request_for(self, session, ordinal):
        with self.lock:
            return next(((phase, mode) for request_session, request_ordinal, phase, mode
                         in self.requests if request_session == session and request_ordinal == ordinal), None)


class HealthHandler(BaseHTTPRequestHandler):
    timeout = 0.5  # Bound an incomplete request during cleanup.

    def do_GET(self):
        with self.server.lock:
            mode = self.server.mode
            self.server.session_requests += 1
            self.server.requests.append((self.server.session, self.server.session_requests,
                                         self.server.phase, mode))
        if self.path == "/health" and mode == "timeout":
            self.server.stopping.wait(TIMEOUT_EOF_MS / 1000)
            return
        self.send_response(mode if self.path == "/health" else 404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class MySQLAcceptanceTest(unittest.TestCase):
    def setUp(self):
        # Missing infrastructure fails; mandatory CI tests cannot be skipped.
        self.assertEqual(APP.suffix, ".pyz", "Acceptance requires CI's built zipapp")
        self.assertTrue(os.environ.get("PROBING_TEST_SOCKET"), "CI MySQL socket is required")
        self.socket = Path(os.environ["PROBING_TEST_SOCKET"])
        self.assertTrue(self.socket.is_absolute() and self.socket.is_socket(),
                        "CI fixture must supply an absolute Unix socket path")
        self.deadline = time.monotonic() + 32  # Reserve the rest of 40s for cleanup.
        self.probe_id = "integration-" + uuid4().hex[:10]
        self.revision = 7
        temp = tempfile.TemporaryDirectory(prefix="b-", dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.link = self.root / "db.sock"
        self.link.symlink_to(self.socket)
        self.server = ControlledHTTP()
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve, daemon=True)
        thread.start()
        self.addCleanup(self.stop_http, self.server, thread)
        self.server_thread = thread
        self.policy = self.root / "policy.json"
        self.config = self.root / "config.json"
        self.local = self.root / "local.json"
        self.policy.write_text(json.dumps({
            "schema_version": 1, "configured_dependencies": ["mysql"], "targets": [{
                "target_id": "health-1", "service_id": "api", "provider": "http",
                "min_interval_ms": INTERVAL_MS, "max_timeout_ms": TIMEOUT_MS,
                "max_evidence_bytes": 64,
            }],
        }), encoding="utf-8")
        self.write_config(7)
        # TemporaryDirectory is private; every process reads the same path and identity.
        self.journal = {"path": str(self.root / "recovery.sqlite3"), "max_bytes": 1 << 20,
                        "ttl_ms": 600_000}
        self.local.write_text(json.dumps({
            "schema_version": 1, "probe_id": self.probe_id, "journal": self.journal, "mysql": {
                "unix_socket": str(self.link), "user": "probing", "database": "probing",
            }, "targets": [{
                "target_id": "health-1", "service_id": "api",
                "port": self.server.server_port, "path": "/health",
                "healthy_code": 200, "stale_ms": 3000,
            }],
        }), encoding="utf-8")
        self.last_sequence = 0
        self.last_valid = None  # Compare with the actual last observation, even across restarts.
        self.ids = set()

    def stop_http(self, server, thread):
        server.stopping.set()
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive(), "HTTP fixture failed to stop")

    def write_config(self, revision, provider="http"):
        self.config.write_text(json.dumps({
            "schema_version": 1, "revision": revision, "targets": [{
                "target_id": "health-1", "provider": provider, "interval_ms": INTERVAL_MS,
                "timeout_ms": TIMEOUT_MS, "evidence_bytes": 64,
            }],
        }), encoding="utf-8")

    def install_temporary_https_server(self):
        executable = shutil.which("openssl")
        self.assertIsNotNone(executable, "OpenSSL is required for temporary HTTPS acceptance")
        def command(*arguments):
            subprocess.run([executable, *arguments], cwd=self.root, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        command("req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", "acceptance-ca.key", "-out", "acceptance-ca.pem",
                "-days", "1", "-subj", "/CN=Temporary Acceptance CA")
        command("req", "-newkey", "rsa:2048", "-nodes",
                "-keyout", "acceptance-server.key", "-out", "acceptance-server.csr",
                "-subj", "/CN=127.0.0.1")
        extension = self.root / "acceptance-server.ext"
        extension.write_text("basicConstraints=critical,CA:FALSE\n"
                             "keyUsage=critical,digitalSignature,keyEncipherment\n"
                             "extendedKeyUsage=serverAuth\n"
                             "subjectAltName=IP:127.0.0.1\n", encoding="ascii")
        command("x509", "-req", "-in", "acceptance-server.csr",
                "-CA", "acceptance-ca.pem", "-CAkey", "acceptance-ca.key",
                "-CAcreateserial", "-out", "acceptance-server.pem",
                "-days", "1", "-extfile", str(extension))
        self.stop_http(self.server, self.server_thread)
        self.server = ControlledHTTP()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.root / "acceptance-server.pem",
                                self.root / "acceptance-server.key")
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.tls_context = context
        command("req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", "acceptance-untrusted.key", "-out", "acceptance-untrusted.pem",
                "-days", "1", "-subj", "/CN=127.0.0.1",
                "-addext", "subjectAltName=IP:127.0.0.1")
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve, daemon=True)
        thread.start()
        self.addCleanup(self.stop_http, self.server, thread)
        self.server_thread = thread
        local = json.loads(self.local.read_text(encoding="utf-8"))
        local["targets"][0]["port"] = self.server.server_port
        self.local.write_text(json.dumps(local), encoding="utf-8")
        return self.root / "acceptance-ca.pem"

    def start(self, initialize=False, *, trust_bundle=None):
        self.assertLess(time.monotonic(), self.deadline)
        command = [sys.executable, "-I", "-S", "-B", "-Werror", str(APP), "run",
                   str(self.config), "--policy", str(self.policy), "--local", str(self.local),
                   "--json"]
        if trust_bundle is not None:
            launcher = self.root / "test_entry.py"
            launcher.write_text(
                "import runpy, ssl, sys\n"
                "bundle, app, *args = sys.argv[1:]\n"
                "sys.path.insert(0, app)\n"
                "import https_provider\n"
                "context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)\n"
                "context.load_verify_locations(cafile=bundle)\n"
                "https_provider._system_context = lambda: context\n"
                "sys.argv = [app, *args]\n"
                "runpy.run_path(app, run_name='__main__')\n", encoding="utf-8")
            command = [sys.executable, "-I", "-S", "-B", "-Werror", str(launcher),
                       str(trust_bundle), str(APP), "run", str(self.config), "--policy",
                       str(self.policy), "--local", str(self.local), "--json"]
        if initialize:
            command.append("--init-db")
        proc_session = self.server.begin_session()
        proc = JsonProcess(command, self.root, self.deadline)
        proc.fixture_session = proc_session
        proc.activation_sequence = None
        self.addCleanup(proc.close)
        return proc

    def query(self, sql, args):
        # CI bundles the pinned driver; use SELECT directly on the real socket,
        # independently of Store, the runtime's connection and its test link.
        import pymysql

        def expired(*_):
            raise AssertionError("Independent MySQL SELECT deadline exceeded")

        remaining = min(2, self.deadline - time.monotonic())
        self.assertGreater(remaining, 0, "MySQL query exceeded test deadline")
        previous = signal.signal(signal.SIGALRM, expired)
        try:
            signal.setitimer(signal.ITIMER_REAL, remaining)
            with pymysql.connect(unix_socket=str(self.socket), user="probing", password=PASSWORD,
                                 database="probing", connect_timeout=1, read_timeout=1,
                                 write_timeout=1, autocommit=True) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(sql, args)
                    return cursor.fetchall()
        except pymysql.MySQLError:
            raise AssertionError("Independent MySQL SELECT failed") from None
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def activate(self, proc):
        event = proc.next_event(time.monotonic() + 4)
        self.assertEqual(event.get("event"), "activated")
        self.assertEqual(event.get("revision"), self.revision)
        self.check_journal_stats(event)
        health = event["health"]
        self.assertEqual((health["phase"], health["active_revision"], health["database"]),
                         ("RUNNING", self.revision, "OK"))
        for field in ("in_flight", "peak_in_flight", "timeout_count", "skipped_count", "db_retry_count", "retry_ms"):
            self.assertEqual(health[field], 0, field)
        self.prev_health = health
        proc.activation_sequence = event.get("sequence")
        digest = event.get("config_hash")
        self.assertIsInstance(digest, str)
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        return digest

    def observation(self, proc, boundary, mode, status, database="OK", *,
                    deadline=None, expected_sequence=None):
        if deadline is None:
            deadline = min(self.deadline, time.monotonic() + 4)
        while True:
            event = proc.next_event(deadline)
            health = event["health"]
            for field in ("cpu_ms", "uptime_ms", "peak_rss_kib", "timeout_count", "db_retry_count"):
                self.assertGreaterEqual(health[field], self.prev_health[field], field)
            self.prev_health = health
            if event.get("event") == "replay":
                self.assertIs(event.get("committed"), True)
                self.assertEqual((health["database"], health["retry_ms"]), ("OK", 0))
                self.check_journal_stats(event)
                continue  # Replay reports are not new observations or proof of a commit.
            if event.get("event") == "recovery":
                self.assertIn(event.get("status"), ("OK", "DB_DEGRADED"))
                self.assertEqual(health["database"], event["status"])
                if "retry_ms" in event:
                    self.assertEqual(event["retry_ms"], health["retry_ms"])
                    self.assertTrue(250 <= health["retry_ms"] <= 16_000)
                self.check_journal_stats(event)
                continue
            self.assertEqual(event.get("event"), "observation")
            self.assertEqual(health["database"], event["database"])
            self.assertEqual((health["peak_in_flight"], health["skipped_count"]), (1, 0))
            if event["reason"] == "timeout":
                self.assertGreater(health["timeout_count"], 0)
            self.assertIs(event.get("accepted_by_journal"), True)
            self.assertTrue(set(FIELDS).issubset(event))
            self.assertIs(type(event["planned_ms"]), int)
            self.check_journal_stats(event)
            ordinal = sum(1 for prior in proc.history if prior.get("event") == "observation"
                          and prior["sequence"] > proc.activation_sequence
                          and prior["sequence"] <= event["sequence"]
                          and prior["status"] != "SKIPPED")
            request = self.server.request_for(proc.fixture_session, ordinal)
            if mode == "tls_rejected":
                self.assertIsNone(request, "Untrusted TLS must fail before an HTTP GET")
            else:
                self.assertIsNotNone(request, "Missing HTTP request generation")
                self.assertEqual(request, (boundary, mode), "HTTP request generation/session mismatch")
            if event["status"] in ("HEALTHY", "UNHEALTHY"):
                self.assertEqual(event["last_valid_status"], event["status"])
                success_ms = event["last_success_ms"]
                self.assertIs(type(success_ms), int)
                self.assertGreater(success_ms, 0)
                if event["status"] == "HEALTHY":
                    # UTC may step backwards. Identity and order come from the
                    # request index and sequence; success time belongs to this row.
                    self.assertEqual(success_ms, event["observed_ms"])
                elif self.last_valid is not None:
                    self.assertEqual(success_ms, self.last_valid[1])
                self.last_valid = (event["status"], success_ms)
            elif event["status"] == "UNAVAILABLE" and self.last_valid is not None:
                self.assertEqual(event["last_valid_status"], self.last_valid[0])
                self.assertEqual(event["last_success_ms"], self.last_valid[1])
            if event["status"] == status and (
                    request == (boundary, mode) or mode == "tls_rejected" and request is None):
                break
        actual_database = event.get("database")
        self.assertIn(actual_database, ("OK", "DB_DEGRADED"))
        if database is not None:
            self.assertEqual(actual_database, database)
        self.assertEqual(event["status"], status)
        self.assertIs(event["committed"], actual_database == "OK")
        http_status = mode if type(mode) is int else None
        self.assertIs(type(event["http_status"]), type(http_status))
        self.assertEqual(event["http_status"], http_status)
        identifier = uuid.UUID(event["observation_id"])
        self.assertEqual(identifier.version, 4)
        self.assertEqual(str(identifier), event["observation_id"])
        self.assertNotIn(identifier, self.ids)
        self.ids.add(identifier)
        for name in ("sequence", "revision", "observed_ms", "duration_ms", "stale_ms"):
            self.assertIs(type(event[name]), int, name)
        self.assertGreater(event["sequence"], self.last_sequence)
        if expected_sequence is not None:
            self.assertEqual(event["sequence"], expected_sequence,
                             "First new observation must follow the stopped journal cursor")
        self.last_sequence = event["sequence"]
        self.assertEqual((event["probe_id"], event["target_id"], event["service_id"],
                          event["revision"], event["stale_ms"]),
            (self.probe_id, "health-1", "api", self.revision, 3000))
        # Wall-clock corrections can move UTC observed time before the planned
        # timestamp; cadence ordering is asserted by the monotonic scheduler.
        # Do not compare UTC observations with the current wall clock; NTP/RTC
        # corrections are allowed. Monotonic scheduler ordering is checked above.
        self.assertGreaterEqual(event["duration_ms"], 0)
        self.assertLess(event["duration_ms"], INTERVAL_MS)
        if mode == "timeout":
            self.assertGreaterEqual(event["duration_ms"], TIMEOUT_MS - 20)
            # Allow runner jitter, but rule out waiting for the fixture's EOF.
            self.assertLessEqual(event["duration_ms"], TIMEOUT_MS + 150,
                                 "HTTP timeout exceeded its budget plus test tolerance")
            self.assertIsNotNone(self.last_valid, "Timeout needs a prior valid observation")
            previous_status, previous_success_ms = self.last_valid
            self.assertEqual(event["last_valid_status"], previous_status)
            self.assertIs(type(event["last_success_ms"]), int)
            self.assertEqual(event["last_success_ms"], previous_success_ms)
        self.assertIsInstance(event["reason"], str)
        self.assertRegex(event["reason"], r"^[a-z][a-z0-9_]*$")
        # A buffered unconfirmed event may already have been replayed if
        # the link is up; absence is only required during a forced outage.
        if event["committed"] or database == "DB_DEGRADED":
            self.check_durable(event, count=int(event["committed"]))
        return event

    def check_journal_stats(self, event):
        health = event["health"]
        self.assertGreater(health["peak_rss_kib"], 0)
        self.assertGreaterEqual(health["cpu_ms"], 0)
        self.assertEqual(health["concurrency_limit"], 4)
        self.assertTrue(0 <= health["in_flight"] <= health["peak_in_flight"])
        stats = event.get("journal")
        self.assertIsInstance(stats, dict)
        self.assertEqual(stats["ttl_ms"], self.journal["ttl_ms"])
        self.assertEqual(stats["limit_bytes"], self.journal["max_bytes"])
        self.assertTrue(0 < stats["file_bytes"] <= stats["limit_bytes"])
        self.assertGreaterEqual(stats["rollback_bytes"], 0)
        self.assertTrue({"pending", "gap_count", "oldest_age_ms", "last_gap"} <= stats.keys())
        self.assertIs(type(stats["pending"]), int)
        self.assertGreaterEqual(stats["pending"], 0)
        self.assertIs(type(stats["gap_count"]), int)
        self.assertEqual(stats["gap_count"], 0, "The short outage must not lose samples")
        self.assertIsInstance(stats["last_gap"], (str, type(None)))
        if stats["pending"] or stats["oldest_age_ms"] is not None:
            self.assertIs(type(stats["oldest_age_ms"]), int)
            self.assertGreaterEqual(stats["oldest_age_ms"], 0)
        if event.get("database") == "DB_DEGRADED":
            self.assertGreater(stats["pending"], 0, "The unconfirmed sample was not queued")

    def check_durable(self, event, *, count):
        # Two different keys must identify exactly one identical sample; when
        # degraded neither key may exist while the real fixture remains online.
        columns = ", ".join(f"`{field}`" for field in FIELDS)
        expected = tuple(event[field] for field in FIELDS)
        for clause, args in (("observation_id=%s", (event["observation_id"],)),
                             ("probe_id=%s AND `sequence`=%s", (event["probe_id"], event["sequence"]))):
            rows = self.query("SELECT " + columns + " FROM observations WHERE " + clause, args)
            self.assertEqual(len(rows), count, "Unexpected durable row count")
            if rows:
                for field, persisted, observed in zip(FIELDS, rows[0], expected, strict=True):
                    self.assertTrue(persisted == observed, f"MySQL differs in {field}")

    def wait_for_recovery(self, proc, *samples, first=None, deadline=None):
        if deadline is None:
            deadline = min(self.deadline, time.monotonic() + 4)
        if first is not None and not first["committed"]:
            samples += (first,)  # New samples queued during startup must survive too.
        for sample in samples:
            # The original key must appear independently of stdout and new samples.
            while time.monotonic() < deadline:
                rows = self.query("SELECT observation_id FROM observations WHERE observation_id=%s",
                                  (sample["observation_id"],))
                if rows:
                    self.check_durable(sample, count=1)
                    self.assertLess(time.monotonic(), deadline, "Replay exceeded its deadline")
                    break
                self.assertIsNone(proc.proc.poll(), "Probe exited before replay reached MySQL")
                proc.pump(deadline)
            else:
                self.fail(f"Observation {sample['observation_id']} did not reach MySQL "
                          "before the replay deadline")

        # Recovery may emit unconfirmed observations before it catches up. Use
        # buffered events too; don't require a fresh tick after the SELECTs.
        while first is None or not first["committed"]:
            first = self.observation(proc, self.server.phase, 200, "HEALTHY", database=None, deadline=deadline)

    def stopped_journal_state(self, proc):
        from journal import Journal

        # The Probe has fully exited. Never open the single-writer journal concurrently.
        self.assertEqual(proc.proc.poll(), 0)
        self.assertTrue(Path(self.journal["path"]).is_file(), "No persisted journal after SIGTERM")
        journal = Journal(**self.journal, probe_id=self.probe_id)
        try:
            stats = journal.stats(epoch_ms())
            self.assertIs(type(stats["gap_count"]), int)
            self.assertEqual(stats["gap_count"], 0, "The short outage must not lose samples")
            self.assertIs(type(stats["pending"]), int)
            self.assertIs(type(journal.cursor), int)
            return journal.cursor, stats["pending"]
        finally:
            journal.close()

    def stop_and_check_drained(self, proc):
        proc.finish(0, terminate=True)
        cursor, pending = self.stopped_journal_state(proc)
        self.assertEqual(pending, 0, "Recovery left unacknowledged samples in the journal")
        maximum = self.max_sequence()
        self.assertIs(type(maximum), int)
        self.assertGreaterEqual(maximum, self.last_sequence)
        self.assertEqual(cursor, maximum, "Drained journal cursor must match MySQL")
        self.last_sequence = maximum

    def max_sequence(self):
        return self.query("SELECT MAX(`sequence`) FROM observations WHERE probe_id=%s",
                          (self.probe_id,))[0][0]

    def probe_snapshot(self):
        """Capture every persisted column for this Probe from all affected tables."""
        snapshot = []
        for table, order in (("config_revisions", "revision"),
                             ("probe_status", "probe_id"),
                             ("observations", "`sequence`")):
            rows = self.query(f"SELECT * FROM {table} WHERE probe_id=%s ORDER BY {order}",
                              (self.probe_id,))
            snapshot.append((table, tuple(tuple(row) for row in rows)))
        return tuple(snapshot)

    def test_startup_outage_exits_without_activation_or_http(self):
        self.link.unlink()  # Only this fixture's link, never the MySQL socket.
        for initialize in (False, True):
            with self.subTest(initialize=initialize):
                proc = self.start(initialize=initialize)
                event = proc.next_event(time.monotonic() + 4)
                self.assertEqual(event.pop("health")["database"], "DB_DEGRADED")
                self.assertEqual(event, {"event": "startup", "status": "DB_DEGRADED", "activated": None})
                proc.finish(1)
                self.assertFalse(proc.events, "Startup outage emitted extra events")
                self.assertEqual(self.server.requests, [], "Probe sampled before activation")

    def test_sigterm_after_claim_preserves_known_database_unless_connect_fails(self):
        import io
        from types import SimpleNamespace
        from unittest.mock import patch

        import journal
        import runtime
        import storage

        claim, close = journal.Journal.claim, storage.Store.close
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        args = SimpleNamespace(config=self.config, policy=[self.policy], local=[self.local],
                               init_db=True, json=True)
        for offline, expected in ((False, "OK"), (True, "DB_DEGRADED")):
            with self.subTest(offline=offline):
                local = json.loads(self.local.read_text())
                local["probe_id"] = "stop-" + uuid4().hex
                local["journal"]["path"] = str(self.root / (expected + ".db"))
                self.local.write_text(json.dumps(local))
                self.write_config(7)
                closed = threading.Event()

                def interrupt(queue, now):
                    sample = claim(queue, now)
                    if sample:
                        if offline:
                            self.link.unlink()
                        os.kill(os.getpid(), signal.SIGTERM)
                        self.assertTrue(closed.wait(2))
                    return sample

                def shutdown(store):
                    close(store)
                    closed.set()

                with (patch.dict(os.environ, PROBING_MYSQL_PASSWORD=PASSWORD),
                      patch.object(journal.Journal, "claim", interrupt),
                      patch.object(storage.Store, "close", shutdown),
                      patch("sys.stdout", new_callable=io.StringIO) as out):
                    self.assertEqual(runtime.serve(args), 0)
                active, row = map(json.loads, out.getvalue().splitlines())
                self.assertEqual(active["health"]["database"], "OK")
                self.assertEqual((row["database"], row["health"]["database"]), (expected, expected))
                self.assertEqual(row["health"]["phase"], "STOPPING")
                self.assertEqual((row["health"]["retry_ms"], row["health"]["db_retry_count"]), (0, 0))
                self.assertEqual((row["status"], row["committed"], row["unconfirmed"]), ("HEALTHY", False, 1))
                self.check_durable(row, count=0)
                if offline:
                    self.link.symlink_to(self.socket)
                # A stale revision prevents new sampling after cold reconciliation.
                self.write_config(6)
                restarted = self.start()
                restarted.finish(2)
                replay, rejection = restarted.history
                self.assertEqual(rejection["code"], "stale_revision")
                self.assertEqual(replay["observation_id"], row["observation_id"])
                self.assertEqual(replay["action"], "resubmitted")
                self.assertTrue(replay["journal_acked"])
                self.assertEqual(replay["journal"]["pending"], 0)
                self.check_durable(row, count=1)

    def test_real_http_mysql_restart_rejection_and_outage(self):
        proc = self.start(initialize=True)
        digest = self.activate(proc)
        self.observation(proc, self.server.switch(200), 200, "HEALTHY")
        self.observation(proc, self.server.switch(503), 503, "UNHEALTHY")
        self.observation(proc, self.server.switch("timeout"), "timeout", "UNAVAILABLE")
        proc.finish(0, terminate=True)

        boundary = self.server.switch("timeout")
        # Read the durable high water mark after SIGTERM, including any sample
        # committed during shutdown rather than just the event consumed above.
        maximum = self.max_sequence()
        self.assertIs(type(maximum), int)
        self.assertGreaterEqual(maximum, self.last_sequence)
        self.last_sequence = maximum
        proc = self.start()
        self.assertEqual(self.activate(proc), digest)
        self.observation(proc, boundary, "timeout", "UNAVAILABLE")
        self.observation(proc, self.server.switch(200), 200, "HEALTHY")
        proc.finish(0, terminate=True)
        maximum = self.max_sequence()

        self.write_config(6)
        rejected = self.start()
        rejection = rejected.next_event(time.monotonic() + 4)
        self.assertEqual((rejection.get("status"), rejection.get("code")),
                         ("rejected", "stale_revision"))
        self.assertNotIn(rejection.get("event"), ("activated", "observation"))
        rejected.finish(2)
        self.assertFalse(rejected.events, "Stale revision emitted additional events")
        self.assertEqual(self.max_sequence(), maximum, "Stale revision changed observations")
        self.last_sequence = maximum

        self.write_config(7)
        proc = self.start()
        self.assertEqual(self.activate(proc), digest)
        self.observation(proc, self.server.switch(200), 200, "HEALTHY")
        self.link.unlink()  # Only remove our link; never touch the original socket.
        online = self.observation(proc, self.server.switch(200), 200, "HEALTHY", "DB_DEGRADED")
        self.link.symlink_to(self.socket)
        self.wait_for_recovery(proc, online)
        self.assertEqual((self.prev_health["database"], self.prev_health["retry_ms"]), ("OK", 0))
        self.assertGreater(self.prev_health["db_retry_count"], 0)
        self.stop_and_check_drained(proc)

        # Verify online recovery on disk before a different process can drain it.
        proc = self.start()
        self.assertEqual(self.activate(proc), digest)
        self.observation(proc, self.server.phase, 200, "HEALTHY")
        self.link.unlink()
        offline = self.observation(proc, self.server.switch(200), 200, "HEALTHY", "DB_DEGRADED")
        proc.finish(0, terminate=True)
        # Keep the socket link absent through shutdown and verify the original
        # observation again via the independent connection before restarting.
        self.check_durable(offline, count=0)
        cursor, pending = self.stopped_journal_state(proc)
        self.assertGreater(pending, 0, "No pending sample survived SIGTERM")
        self.assertGreaterEqual(cursor, offline["sequence"])
        maximum = self.max_sequence()
        self.assertIs(type(maximum), int)
        self.assertGreater(cursor, maximum, "Outage must advance the cursor beyond MySQL")
        self.last_sequence = cursor

        self.link.symlink_to(self.socket)
        proc = self.start()
        replay = proc.next_event(time.monotonic() + 4)
        self.assertEqual(replay["event"], "replay")
        for key in ("observation_id", "sequence", "revision"):
            self.assertEqual(replay[key], offline[key])
        self.assertIs(replay["committed"], True)
        self.assertEqual(replay["action"], "resubmitted")
        self.assertIs(replay["verified_only"], False)
        self.assertIs(replay["journal_acked"], True)
        self.assertEqual(replay["delivery"]["action"], "submitted")
        self.assertEqual(replay["health"]["db_retry_count"], 0)
        self.check_journal_stats(replay)
        self.assertEqual(self.activate(proc), digest)
        deadline = min(self.deadline, time.monotonic() + 4)
        # Take the first new observation, even if it was already buffered.
        first = self.observation(proc, self.server.phase, 200, "HEALTHY", database=None,
                                 expected_sequence=cursor + 1, deadline=deadline)
        self.wait_for_recovery(proc, offline, first=first, deadline=deadline)
        self.stop_and_check_drained(proc)
        self.check_durable(online, count=1)
        self.check_durable(offline, count=1)
        self.assertEqual([e for e in proc.history if e.get("event") == "replay"
                          and e["observation_id"] == offline["observation_id"]], [replay])
        self.assertLess(time.monotonic(), self.deadline)

    def test_https_keeps_http_revision_contract_and_replays_mysql_outage(self):
        proc = self.start(initialize=True)
        digest = self.activate(proc)
        self.observation(proc, self.server.switch(200), 200, "HEALTHY")
        proc.finish(0, terminate=True)
        proc = self.start()
        self.assertEqual(self.activate(proc), digest)
        self.observation(proc, self.server.switch(200), 200, "HEALTHY")
        proc.finish(0, terminate=True)

        policy = json.loads(self.policy.read_text(encoding="utf-8"))
        policy["targets"][0]["provider"] = "https"
        self.policy.write_text(json.dumps(policy), encoding="utf-8")
        self.write_config(7, provider="https")
        previous_requests = len(self.server.requests)
        before_conflict = self.probe_snapshot()
        rejected = self.start()
        rejection = rejected.next_event(time.monotonic() + 4)
        self.assertEqual((rejection.get("status"), rejection.get("code")),
                         ("rejected", "revision_conflict"))
        rejected.finish(2)
        self.assertEqual(len(self.server.requests), previous_requests,
                         "Changed provider at the same revision must make zero requests")
        self.assertEqual(self.max_sequence(), self.last_sequence)
        self.assertEqual(self.probe_snapshot(), before_conflict,
                         "revision_conflict changed persisted configuration, health, or observations")

        self.revision = 8
        self.write_config(self.revision, provider="https")
        trust_bundle = self.install_temporary_https_server()
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(trust_bundle), "SSL_CERT_DIR": ""}):
            proc = self.start(trust_bundle=trust_bundle)
            https_digest = self.activate(proc)
            healthy = self.observation(proc, self.server.switch(200), 200, "HEALTHY")
            self.assertEqual(healthy["http_status"], 200)
            unhealthy = self.observation(proc, self.server.switch(503), 503, "UNHEALTHY")
            self.assertEqual(unhealthy["http_status"], 503)

            # Switch certificate identity after the successful HTTPS requests.
            self.tls_context.load_cert_chain(self.root / "acceptance-untrusted.pem",
                                             self.root / "acceptance-untrusted.key")
            rejected = self.observation(proc, self.server.switch("tls_rejected"),
                                        "tls_rejected", "UNAVAILABLE")
            self.assertIsNone(rejected["http_status"])

            boundary = self.server.switch("tls_rejected")
            self.link.unlink()
            offline = self.observation(proc, boundary, "tls_rejected", "UNAVAILABLE",
                                       "DB_DEGRADED")
            proc.finish(0, terminate=True)
            self.check_durable(offline, count=0)
            cursor, pending = self.stopped_journal_state(proc)
            self.assertGreater(pending, 0)
            self.assertGreaterEqual(cursor, offline["sequence"])
            maximum = self.max_sequence()
            self.assertGreater(cursor, maximum)
            self.last_sequence = cursor

            self.link.symlink_to(self.socket)
            proc = self.start()
            replay = proc.next_event(time.monotonic() + 4)
            self.assertEqual(replay["event"], "replay")
            self.assertEqual((replay["observation_id"], replay["sequence"], replay["revision"]),
                             (offline["observation_id"], offline["sequence"], self.revision))
            self.assertIs(replay["committed"], True)
            self.assertEqual((replay["action"], replay["journal_acked"],
                              replay["delivery"]["action"]), ("resubmitted", True, "submitted"))
            self.check_journal_stats(replay)
            self.assertEqual(self.activate(proc), https_digest)
            self.stop_and_check_drained(proc)
            self.check_durable(offline, count=1)
            self.assertLess(time.monotonic(), self.deadline)

    def test_legacy_full_journal_refuses_startup_without_mutation_or_probe(self):
        """A full pre-block-table journal is preserved and refused before activation/HTTP."""
        probe_id = "old-full-" + uuid4().hex[:12]
        path = self.root / "legacy-full.db"
        db = sqlite3.connect(path)
        db.execute("PRAGMA page_size=4096")
        db.execute("PRAGMA max_page_count=16")
        db.execute("CREATE TABLE state (probe TEXT, cursor INTEGER, pending INTEGER, capacity INTEGER, expired INTEGER, last_gap TEXT) STRICT")
        db.execute("INSERT INTO state VALUES (?,0,0,0,0,NULL)", (probe_id,))
        db.execute("CREATE TABLE queue (seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, body TEXT NOT NULL, enqueued INTEGER NOT NULL) STRICT")
        db.execute("CREATE INDEX expiry ON queue(enqueued)")
        seq = 0
        while True:
            seq += 1
            identity = str(uuid4())
            body = json.dumps({"target_id": "health-1", "service_id": "api", "revision": 7,
                               "planned_ms": 1000 + seq, "observed_ms": 1001 + seq,
                               "status": "HEALTHY", "reason": "http_ok", "http_status": 200,
                               "duration_ms": 1, "stale_ms": 3000}, sort_keys=True, separators=(",", ":"))
            try:
                with db:
                    db.execute("INSERT INTO queue VALUES (?, ?, ?, 0)", (seq, identity, body))
                    db.execute("UPDATE state SET cursor=?, pending=pending+1", (seq,))
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
                    raise
                seq -= 1
                break
        self.assertEqual(db.execute("PRAGMA page_count").fetchone()[0], 16)
        db.close()
        path.chmod(0o600)
        before = path.read_bytes()
        info = path.stat()
        with self.server.lock:
            request_count = len(self.server.requests)
        self.local.write_text(json.dumps({
            "schema_version": 1, "probe_id": probe_id,
            "journal": {"path": str(path), "max_bytes": 65536, "ttl_ms": 1},
            "mysql": {"unix_socket": str(self.link), "user": "probing", "database": "probing"},
            "targets": [{"target_id": "health-1", "service_id": "api",
                           "port": self.server.server_port, "path": "/health",
                           "healthy_code": 200, "stale_ms": 3000}],
        }), encoding="utf-8")
        proc = self.start()
        failure = proc.next_event(time.monotonic() + 2)
        self.assertEqual((failure.get("event"), failure.get("status"), failure.get("possible_gap")),
                         ("recovery", "JOURNAL_ERROR", True))
        self.assertEqual(failure.get("reason"), "disk_full")
        proc.finish(1)
        self.assertFalse(any(event.get("event") == "activated" for event in proc.history))
        with self.server.lock:
            self.assertEqual(len(self.server.requests), request_count)
        self.assertEqual(path.read_bytes(), before)
        after = path.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (info.st_size, info.st_mtime_ns))
