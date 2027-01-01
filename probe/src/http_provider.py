"""One bounded HTTP GET against an already authorized IPv4 loopback target."""

import asyncio
import re
from contextlib import suppress

from capabilities import TIMEOUT_MS


_LIMIT = 64 * 1024
_STATUS = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2}) [\t\x20-\x7e\x80-\xff]*")
_HEADER = re.compile(rb"([!#$%&'*+.^_\x60|~0-9A-Za-z-]+):([\t\x20-\x7e\x80-\xff]*)")


class _TooLarge(Exception):
    pass


def _request(port, path):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError
    if (not isinstance(path, str) or len(path) > _LIMIT
            or not re.fullmatch(r"/(?!/)[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*", path)):
        raise ValueError
    return (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Accept-Encoding: identity\r\nConnection: close\r\n\r\n").encode("ascii")


def _framing(lines):
    """Only retain framing fields. Ambiguous framing cannot establish health."""
    fields = {}
    for line in lines:
        match = _HEADER.fullmatch(line)
        if not match:
            raise ValueError
        name = match[1].lower()
        if name in (b"content-length", b"transfer-encoding"):
            if fields:
                raise ValueError
            fields[name] = match[2].strip(b" \t")
    return fields


class _Response:
    """Track cumulative framing and payload limits, including bytes read ahead."""

    def __init__(self, reader):
        self.reader = reader
        self.buffer = bytearray()
        self.metadata_left = _LIMIT
        self.body_left = _LIMIT

    async def metadata(self, separator=b"\r\n"):
        # StreamReader.readuntil applies its limit per call. Here even unfinished
        # fields must fit the budget left by interim responses and chunk framing.
        start = 0
        while (index := self.buffer.find(separator, start)) < 0:
            available = self.metadata_left - len(self.buffer)
            if available <= 0:
                raise _TooLarge
            start = max(0, len(self.buffer) - len(separator) + 1)
            part = await self.reader.read(min(8192, available))
            if not part:
                raise ValueError
            self.buffer.extend(part)
        end = index + len(separator)
        self.metadata_left -= end
        field = bytes(self.buffer[:index])
        del self.buffer[:end]
        return field

    async def discard(self, size):
        if size > self.body_left:
            raise _TooLarge
        self.body_left -= size
        buffered = min(size, len(self.buffer))
        del self.buffer[:buffered]
        if size > buffered:
            await self.reader.readexactly(size - buffered)

    async def chunks(self):
        while True:
            line = await self.metadata()
            match = re.fullmatch(rb"([0-9a-fA-F]+)(?:;[\t\x20-\x7e]+)?", line)
            if not match:
                raise ValueError
            size = int(match[1], 16)
            if size == 0:
                break
            await self.discard(size)
            if await self.metadata():
                raise ValueError
        while trailer := await self.metadata():
            if _framing([trailer]):
                raise ValueError


async def _response(reader):
    response = _Response(reader)
    while True:
        header = await response.metadata(b"\r\n\r\n")
        status, *lines = header.split(b"\r\n")
        match = _STATUS.fullmatch(status)
        if not match:
            raise ValueError
        code = int(match[1])
        fields = _framing(lines)
        if code >= 200:
            break
        if code == 101 or fields:
            raise ValueError

    length = fields.get(b"content-length")
    encoding = fields.get(b"transfer-encoding")
    if length is not None and not length.isdigit():
        raise ValueError
    if encoding is not None and (encoding.lower() != b"chunked" or status.startswith(b"HTTP/1.0")):
        raise ValueError
    if code == 204 and fields:
        raise ValueError
    if code in (204, 304):
        return code
    if encoding is not None:
        await response.chunks()
    elif length is not None:
        await response.discard(int(length.lstrip(b"0") or b"0"))
    else:
        # A close-delimited response is complete only at EOF, even at the limit.
        remaining = _LIMIT - len(response.buffer)
        response.buffer.clear()
        while part := await reader.read(min(8192, remaining + 1)):
            remaining -= len(part)
            if remaining < 0:
                raise _TooLarge
    return code


async def _check(target, provider, tls_context=None):
    """Run one bounded loopback request with optional verified TLS."""
    loop = asyncio.get_running_loop()
    start = loop.time()

    def result(status, reason, code=None):
        return {"status": status, "reason": reason, "http_status": code,
                "duration_ms": int((loop.time() - start) * 1000)}

    writer = None
    try:
        port = target["port"]
        request = _request(port, target["path"])
        expected = target["healthy_code"]
        timeout = target["budget"]["timeout_ms"]
        if (target["provider"] != provider or type(expected) is not int or not 200 <= expected <= 599
                or type(timeout) is not int or not TIMEOUT_MS[0] <= timeout <= TIMEOUT_MS[1]):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return result("UNAVAILABLE", "invalid_target")

    deadline = start + timeout / 1000
    try:
        async with asyncio.timeout_at(deadline):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", port, limit=_LIMIT, ssl=tls_context,
                server_hostname="127.0.0.1" if tls_context is not None else None)
            try:
                writer.write(request)
                await writer.drain()
                code = await _response(reader)
            finally:
                writer.close()
                if tls_context is None:
                    with suppress(OSError):
                        await writer.wait_closed()
                else:
                    try:
                        if await reader.read(1):
                            raise ValueError
                        await writer.wait_closed()
                    except BaseException:
                        writer.transport.abort()
                        raise
        if loop.time() >= deadline:
            return result("UNAVAILABLE", "timeout")
    except TimeoutError:
        if writer is not None:
            writer.transport.abort()
            with suppress(BaseException):
                await writer.wait_closed()
        return result("UNAVAILABLE", "timeout")
    except asyncio.CancelledError:
        if writer is not None:
            writer.transport.abort()
            with suppress(BaseException):
                await writer.wait_closed()
        raise
    except _TooLarge:
        return result("UNAVAILABLE", "response_too_large")
    except (asyncio.IncompleteReadError, ValueError):
        return result("UNAVAILABLE", "invalid_response")
    except OSError:
        return result("UNAVAILABLE", "network_error")

    if code == expected:
        return result("HEALTHY", "http_ok", code)
    return result("UNHEALTHY", "http_status", code)


async def check(target):
    """Return only the observation summary for a plain HTTP target."""
    return await _check(target, "http")
