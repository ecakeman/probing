"""Read-only reporting. No clients, connections or active configuration."""

import os
import sys

from capabilities import DEPENDENCIES, capabilities


def diagnose(configured=()):
    host = os.uname()
    runtime = sys.version_info[:2]
    supported = host.sysname == "Linux" and host.machine == "x86_64" and runtime == (3, 12)
    return {
        **capabilities(),
        "status": "ok" if supported else "unsupported_runtime",
        "scope": "local_preflight",
        "runtime": {"os": host.sysname, "arch": host.machine,
                    "python": f"{runtime[0]}.{runtime[1]}"},
        "checks": {
            name: "not_checked" if name in configured else "not_configured"
            for name in DEPENDENCIES
        },
    }
