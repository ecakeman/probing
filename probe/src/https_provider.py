"""One verified HTTPS GET against an authorized IPv4 loopback target."""

import asyncio
import ssl

import http_provider


def _context_from_paths(cafile, capath):
    """Build a client context from an explicit system CA source."""
    if not cafile and not capath:
        raise ssl.SSLError("system CA locations unavailable")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=cafile, capath=capath)
    return context


def _system_context():
    """Load OpenSSL's compiled Linux CA locations, ignoring process overrides."""
    paths = ssl.get_default_verify_paths()
    return _context_from_paths(paths.openssl_cafile, paths.openssl_capath)


async def check(target):
    """Use compiled host CA locations and require the loopback IP identity."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        context = _system_context()
    except (OSError, ssl.SSLError):
        return {"status": "UNAVAILABLE", "reason": "tls_trust_unavailable",
                "http_status": None, "duration_ms": int((loop.time() - started) * 1000)}
    return await http_provider._check(target, "https", context)
