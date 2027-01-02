"""Exercise verified HTTPS behavior with temporary loopback certificates."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import suppress
from unittest.mock import patch

import https_provider
import http_provider
from runtime import History
import scheduler


OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
LIMIT = 65_536


class HttpsTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        executable = shutil.which("openssl")
        if executable is None:
            raise RuntimeError("OpenSSL is required to create temporary HTTPS test certificates")
        cls.temp = tempfile.TemporaryDirectory(prefix="probing-https-")
        cls.root = Path(cls.temp.name)
        cls.openssl = executable
        cls.make_certificates()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @classmethod
    def command(cls, *arguments):
        subprocess.run([cls.openssl, *arguments], cwd=cls.root, check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)

    @classmethod
    def make_certificates(cls):
        cls.command("req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", "ca.key", "-out", "ca.pem", "-days", "1",
                    "-subj", "/CN=Temporary Probing HTTPS Test CA")
        for name, subject, identity in (("valid", "127.0.0.1", "IP:127.0.0.1"),
                                        ("wrong_identity", "localhost", "DNS:localhost")):
            cls.command("req", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", name + ".key", "-out", name + ".csr",
                        "-subj", "/CN=" + subject)
            extension = cls.root / (name + ".ext")
            extension.write_text("basicConstraints=critical,CA:FALSE\n"
                                 "keyUsage=critical,digitalSignature,keyEncipherment\n"
                                 "extendedKeyUsage=serverAuth\n"
                                 "subjectAltName=" + identity + "\n", encoding="ascii")
            cls.command("x509", "-req", "-in", name + ".csr", "-CA", "ca.pem",
                        "-CAkey", "ca.key", "-CAcreateserial", "-out", name + ".pem",
                        "-days", "1", "-extfile", str(extension))
        cls.command("req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", "untrusted.key", "-out", "untrusted.pem",
                    "-days", "1", "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1")

    async def asyncSetUp(self):
        self.servers = []
        self.writers = []
        self.releases = []
        self.loop = asyncio.get_running_loop()
        self.old_exception_handler = self.loop.get_exception_handler()
        def expected_peer_abort(loop, context):
            if (context.get("message") == "Error on transport creation for incoming connection"
                    and isinstance(context.get("exception"), ConnectionResetError)):
                return
            if self.old_exception_handler:
                self.old_exception_handler(loop, context)
            else:
                loop.default_exception_handler(context)
        self.loop.set_exception_handler(expected_peer_abort)

    async def asyncTearDown(self):
        for release in self.releases:
            release.set()
        for server in self.servers:
            server.close()
        for writer in self.writers:
            writer.close()
        for server in self.servers:
            await asyncio.wait_for(server.wait_closed(), 2)
        self.loop.set_exception_handler(self.old_exception_handler)

    def target(self, port, *, timeout=500, **changes):
        return {"service_id": "api", "target_id": "health", "provider": "https",
                "budget": {"interval_ms": 1000, "timeout_ms": timeout, "evidence_bytes": 0},
                "port": port, "path": "/health", "healthy_code": 200,
                "stale_ms": 5000, **changes}

    def trust(self):
        host = ssl.get_default_verify_paths()
        fixture = host._replace(openssl_cafile=str(self.root / "ca.pem"), openssl_capath=None)
        return patch.object(https_provider.ssl, "get_default_verify_paths", return_value=fixture)

    def test_system_context_uses_compiled_host_ca_paths(self):
        paths = ssl.get_default_verify_paths()
        expected = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        expected.load_verify_locations(cafile=paths.openssl_cafile, capath=paths.openssl_capath)
        expected_roots = sorted(hashlib.sha256(cert).digest() for cert in expected.get_ca_certs(binary_form=True))
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(self.root / "ca.pem"),
                                     "SSL_CERT_DIR": str(self.root)}):
            actual = https_provider._system_context()
        actual_roots = sorted(hashlib.sha256(cert).digest() for cert in actual.get_ca_certs(binary_form=True))
        self.assertEqual(actual_roots, expected_roots)
        self.assertGreater(len(actual_roots), 0)
        self.assertTrue(actual.check_hostname)
        self.assertEqual(actual.verify_mode, ssl.CERT_REQUIRED)

    async def test_caller_ca_overrides_are_ignored_in_fresh_subprocesses(self):
        port = await self.tls_server()
        cert_directory = self.root / "caller-ca-dir"
        cert_directory.mkdir()
        shutil.copyfile(self.root / "ca.pem", cert_directory / "caller-ca.pem")
        self.command("rehash", str(cert_directory))
        app = str(Path(https_provider.__file__).resolve().parent)
        script = ("import asyncio, json, sys\n"
                  f"sys.path.insert(0, {app!r})\n"
                  "import https_provider\n"
                  "target = {'provider': 'https', 'port': int(sys.argv[1]), 'path': '/health', "
                  "'healthy_code': 200, 'budget': {'timeout_ms': 500}}\n"
                  "print(json.dumps(asyncio.run(https_provider.check(target))))\n")
        for variable, value in (("SSL_CERT_FILE", str(self.root / "ca.pem")),
                                ("SSL_CERT_DIR", str(cert_directory))):
            with self.subTest(variable=variable):
                environment = os.environ.copy()
                environment.pop("SSL_CERT_FILE", None)
                environment.pop("SSL_CERT_DIR", None)
                environment[variable] = value
                child = await asyncio.to_thread(
                    subprocess.run, [sys.executable, "-I", "-S", "-B",
                                     "-c", script, str(port)],
                    env=environment, capture_output=True, text=True, timeout=5, check=False)
                self.assertEqual(child.returncode, 0, child.stderr)
                self.assertEqual(child.stderr, "")
                result = json.loads(child.stdout)
                self.assertEqual((result["status"], result["http_status"]),
                                 ("UNAVAILABLE", None))
                self.assertNotIn("HEALTHY", child.stdout)

    async def tls_server(self, certificate="valid", *, behavior=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.root / (certificate + ".pem"),
                                self.root / (certificate + ".key"))
        async def serve(reader, writer):
            self.writers.append(writer)
            try:
                await reader.readuntil(b"\r\n\r\n")
                if behavior:
                    await behavior(reader, writer)
                else:
                    writer.write(OK)
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                pass
            finally:
                writer.close()
                with suppress(ConnectionError, OSError):
                    await writer.wait_closed()

        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
        self.servers.append(server)
        return server.sockets[0].getsockname()[1]

    async def verify(self, port, status, reason, code=None, **changes):
        with self.trust():
            result = await https_provider.check(self.target(port, **changes))
        self.assertEqual((result["status"], result["reason"], result["http_status"]),
                         (status, reason, code))
        self.assertIs(type(result["duration_ms"]), int)
        return result

    async def test_trusted_statuses_and_redirect_are_not_followed(self):
        port = await self.tls_server()
        await self.verify(port, "HEALTHY", "http_ok", 200)
        async def busy(reader, writer):
            writer.write(b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        await self.verify(await self.tls_server(behavior=busy), "UNHEALTHY", "http_status", 503)
        async def redirect(reader, writer):
            writer.write(b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        port = await self.tls_server(behavior=redirect)
        before = len(self.servers)
        await self.verify(port, "UNHEALTHY", "http_status", 302)
        self.assertEqual(len(self.servers), before)

    async def test_untrusted_certificate_and_wrong_ip_identity_fail_without_leaking_details(self):
        for certificate in ("untrusted", "wrong_identity"):
            with self.subTest(certificate=certificate):
                port = await self.tls_server(certificate)
                with self.trust():
                    result = await https_provider.check(self.target(port))
                self.assertEqual((result["status"], result["http_status"]), ("UNAVAILABLE", None))
                self.assertIn(result["reason"], ("network_error", "invalid_response"))
                self.assertNotIn("Temporary Probing", repr(result))
                self.assertNotIn("certificate", repr(result).lower())

    async def test_plaintext_handshake_failure_and_stalled_handshake(self):
        async def plain(reader, writer):
            await reader.read(1)
            writer.close()
        async def track_plain(reader, writer):
            self.writers.append(writer)
            await plain(reader, writer)
        server = await asyncio.start_server(track_plain, "127.0.0.1", 0)
        self.servers.append(server)
        await self.verify(server.sockets[0].getsockname()[1], "UNAVAILABLE", "network_error")

        accepted = asyncio.Event()
        release = asyncio.Event()
        self.releases.append(release)
        async def stall(reader, writer):
            self.writers.append(writer)
            accepted.set()
            await release.wait()
        server = await asyncio.start_server(stall, "127.0.0.1", 0)
        self.servers.append(server)
        started = time.monotonic()
        result = await self.verify(server.sockets[0].getsockname()[1], "UNAVAILABLE", "timeout",
                                   timeout=120)
        self.assertLess(time.monotonic() - started, 0.8)
        self.assertLessEqual(result["duration_ms"], 500)
        release.set()

    async def test_response_limit_and_total_deadline(self):
        async def too_large(reader, writer):
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 65537\r\n\r\n")
            await writer.drain()
        await self.verify(await self.tls_server(behavior=too_large), "UNAVAILABLE", "response_too_large")

        async def slow(reader, writer):
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\n")
            await writer.drain()
            await asyncio.sleep(1)
        started = time.monotonic()
        result = await self.verify(await self.tls_server(behavior=slow), "UNAVAILABLE", "timeout",
                                   timeout=120)
        self.assertLess(time.monotonic() - started, 0.8)
        self.assertLessEqual(result["duration_ms"], 500)

    async def test_tls_close_success_and_close_only_timeout(self):
        port = await self.tls_server()
        await self.verify(port, "HEALTHY", "http_ok", 200)

        response_complete = asyncio.Event()
        close_waiting = asyncio.Event()
        release_close = asyncio.Event()
        self.releases.append(release_close)
        original_response = http_provider._response
        original_wait_closed = asyncio.StreamWriter.wait_closed
        first_client_close = True
        async def response_complete_after_read(reader):
            code = await original_response(reader)
            response_complete.set()
            return code
        async def hold_client_close(writer):
            nonlocal first_client_close
            is_server = writer in self.writers
            if not is_server and first_client_close:
                first_client_close = False
                close_waiting.set()
                await release_close.wait()
            await original_wait_closed(writer)
        started = time.monotonic()
        with (self.trust(), patch.object(http_provider, "_response", response_complete_after_read),
              patch.object(asyncio.StreamWriter, "wait_closed", hold_client_close)):
            task = asyncio.create_task(https_provider.check(self.target(port, timeout=180)))
            await asyncio.wait_for(response_complete.wait(), 1)
            await asyncio.wait_for(close_waiting.wait(), 1)
            result = await task
        elapsed = time.monotonic() - started
        release_close.set()
        self.assertEqual((result["status"], result["reason"], result["http_status"]),
                         ("UNAVAILABLE", "timeout", None))
        self.assertGreaterEqual(elapsed, 0.12)
        self.assertLess(elapsed, 0.8)
        self.assertLessEqual(result["duration_ms"], 500)
        history = History({})
        previous = history.record({"sequence": 1, "status": "HEALTHY",
                                   "observed_ms": 100, "stale_ms": 5000}, 100)
        current = history.record({"sequence": 2, "status": result["status"],
                                  "observed_ms": 200, "stale_ms": 5000}, 200)
        self.assertEqual(current, previous)
        self.assertEqual((current["last_valid_status"], current["last_success_ms"]),
                         ("HEALTHY", 100))

    async def test_cancellation_aborts_in_flight_tls(self):
        accepted = asyncio.Event()
        release = asyncio.Event()
        self.releases.append(release)
        async def stall(reader, writer):
            accepted.set()
            await release.wait()
        port = await self.tls_server(behavior=stall)
        with self.trust():
            task = asyncio.create_task(https_provider.check(self.target(port, timeout=5000)))
            await asyncio.wait_for(accepted.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        release.set()

    async def test_scheduler_runs_https_concurrently(self):
        release = asyncio.Event()
        self.releases.append(release)
        stop = asyncio.Event()
        observed = []
        async def slow(reader, writer):
            await release.wait()
            writer.write(OK)
            await writer.drain()
        async def emit(target, planned_ms, result):
            observed.append((target["target_id"], result["status"]))
            if target["target_id"] == "fast":
                release.set()
            if len(observed) == 2:
                stop.set()
        slow_port = await self.tls_server(behavior=slow)
        fast_port = await self.tls_server()
        targets = [self.target(slow_port, target_id="slow"), self.target(fast_port, target_id="fast")]
        with self.trust():
            await asyncio.wait_for(scheduler.run(targets, emit, stop, concurrency=2), 2)
        self.assertCountEqual(observed, [("slow", "HEALTHY"), ("fast", "HEALTHY")])
