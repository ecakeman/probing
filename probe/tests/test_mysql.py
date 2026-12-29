"""P1-B acceptance against the CI zipapp and isolated MySQL, without Client."""

import json
import os
import selectors
import signal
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

import capabilities

APP = Path(capabilities.__file__).resolve().parent
PASSWORD = "probing-test"  # CI fixture only; injected into the child via env.
PROBE_ID = "integration"
INTERVAL_MS = 1000
TIMEOUT_MS = 200
TIMEOUT_EOF_MS = 700
FIELDS = (
    "observation_id", "probe_id", "sequence", "target_id", "service_id", "revision",
    "planned_ms", "observed_ms", "status", "reason", "http_status", "duration_ms", "stale_ms",
)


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
            # Finish any request admitted under the previous mode before the
            # phase changes. A restarted Probe must not inherit its response.
            if not self.lock.wait_for(lambda: not self.request_active, timeout=1):
                raise AssertionError("Previous HTTP request did not finish before the next phase")
            self.mode = mode
            self.phase += 1
            # A fixture generation marker is independent of UTC clock corrections.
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
            generation = self.server.phase
            self.server.session_requests += 1
            ordinal = self.server.session_requests
            self.server.requests.append((self.server.session, ordinal, generation, mode))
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
        temp = tempfile.TemporaryDirectory(prefix="b-", dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.link = self.root / "db.sock"
        self.link.symlink_to(self.socket)
        self.server = ControlledHTTP()
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve, daemon=True)
        thread.start()
        self.addCleanup(self.stop_http, thread)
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
        self.local.write_text(json.dumps({
            "schema_version": 1, "probe_id": PROBE_ID, "mysql": {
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

    def stop_http(self, thread):
        self.server.stopping.set()
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive(), "HTTP fixture failed to stop")

    def write_config(self, revision):
        self.config.write_text(json.dumps({
            "schema_version": 1, "revision": revision, "targets": [{
                "target_id": "health-1", "provider": "http", "interval_ms": INTERVAL_MS,
                "timeout_ms": TIMEOUT_MS, "evidence_bytes": 64,
            }],
        }), encoding="utf-8")

    def start(self, initialize=False):
        self.assertLess(time.monotonic(), self.deadline)
        command = [sys.executable, "-I", "-S", "-B", "-Werror", str(APP), "run",
                   str(self.config), "--policy", str(self.policy), "--local", str(self.local),
                   "--json"]
        if initialize:
            command.append("--init-db")
        fixture_session = self.server.begin_session()
        proc = JsonProcess(command, self.root, self.deadline)
        proc.fixture_session = fixture_session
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
        self.assertEqual(event.get("revision"), 7)
        self.assertIs(type(event.get("sequence")), int)
        proc.activation_sequence = event["sequence"]
        digest = event.get("config_hash")
        self.assertIsInstance(digest, str)
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        return digest

    def observation(self, proc, phase, mode, status, database="OK"):
        deadline = time.monotonic() + 4
        while True:
            event = proc.next_event(deadline)
            if event.get("event") == "observation":
                self.assertTrue(set(FIELDS).issubset(event))
                self.assertIs(type(event["planned_ms"]), int)
                if event["status"] in ("HEALTHY", "UNHEALTHY"):
                    self.assertEqual(event["last_valid_status"], event["status"])
                    success_ms = event["last_success_ms"]
                    self.assertIs(type(success_ms), int)
                    self.assertGreater(success_ms, 0)
                    if event["status"] == "HEALTHY":
                        # UTC wall-clock corrections may move backward during a
                        # check, so compare identities rather than time order.
                        self.assertEqual(success_ms, event["observed_ms"])
                    elif self.last_valid is not None:
                        # UTC wall time may move backward when the system clock
                        # is corrected. An unhealthy sample must still preserve
                        # the last recorded success exactly.
                        self.assertEqual(success_ms, self.last_valid[1],
                                         "An unhealthy sample changed last success")
                    self.last_valid = (event["status"], success_ms)
                ordinal = sum(1 for prior in proc.history
                              if prior.get("event") == "observation"
                              and prior["sequence"] > proc.activation_sequence
                              and prior["sequence"] <= event["sequence"]
                              and prior["status"] != "SKIPPED")
                request = self.server.request_for(proc.fixture_session, ordinal)
                if event["status"] == status and request == (phase, mode):
                    break
        self.assertEqual(event.get("database"), database)
        self.assertEqual(event["status"], status)
        self.assertIs(event["committed"], database == "OK")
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
        self.last_sequence = event["sequence"]
        self.assertEqual((event["probe_id"], event["target_id"], event["service_id"],
                          event["revision"], event["stale_ms"]),
                         (PROBE_ID, "health-1", "api", 7, 3000))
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
        ordinal = sum(1 for prior in proc.history
                      if prior.get("event") == "observation"
                      and prior["sequence"] > proc.activation_sequence
                      and prior["sequence"] <= event["sequence"]
                      and prior["status"] != "SKIPPED")
        self.assertEqual(self.server.request_for(proc.fixture_session, ordinal), (phase, mode),
                         "The observation did not match this phase's HTTP request")
        self.check_durable(event)
        return event

    def check_durable(self, event):
        # Two different keys must identify exactly one identical sample; when
        # degraded neither key may exist while the real fixture remains online.
        columns = ", ".join(f"`{field}`" for field in FIELDS)
        expected = tuple(event[field] for field in FIELDS)
        for clause, args in (("observation_id=%s", (event["observation_id"],)),
                             ("probe_id=%s AND `sequence`=%s", (PROBE_ID, event["sequence"]))):
            rows = self.query("SELECT " + columns + " FROM observations WHERE " + clause, args)
            self.assertEqual(len(rows), int(event["committed"]), "Unexpected durable row count")
            if rows:
                for field, persisted, observed in zip(FIELDS, rows[0], expected, strict=True):
                    self.assertTrue(persisted == observed, f"MySQL differs in {field}")

    def max_sequence(self):
        return self.query("SELECT MAX(`sequence`) FROM observations WHERE probe_id=%s",
                          (PROBE_ID,))[0][0]

    def test_real_http_mysql_restart_rejection_and_outage(self):
        # An unavailable socket must prevent activation and any HTTP request.
        self.link.unlink()
        startup_outage = self.start()
        startup = startup_outage.next_event(time.monotonic() + 4)
        self.assertEqual(startup, {"event": "startup", "status": "DB_DEGRADED",
                                   "activated": None})
        startup_outage.finish(1)
        self.assertFalse(any(session == startup_outage.fixture_session
                             for session, *_ in self.server.requests))
        self.link.symlink_to(self.socket)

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
        self.observation(proc, self.server.switch(200), 200, "HEALTHY", "DB_DEGRADED")
        self.link.symlink_to(self.socket)
        self.observation(proc, self.server.switch(200), 200, "HEALTHY")
        proc.finish(0, terminate=True)
        self.assertLess(time.monotonic(), self.deadline)
