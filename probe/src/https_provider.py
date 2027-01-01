"""One verified HTTPS GET against an authorized IPv4 loopback target."""

import ssl

import http_provider


async def check(target):
    """Use the host trust store and require an IP-address certificate identity."""
    return await http_provider._check(target, "https", ssl.create_default_context())
