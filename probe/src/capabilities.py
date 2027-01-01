"""Built-in provider and preflight capabilities."""

VERSION = "0.2.0-dev"
SCHEMA_VERSION = 1
VALIDATORS = ("http", "https")
DEPENDENCIES = ("mysql", "smtp")
MAX_INPUT = 64 * 1024
MAX_TARGETS = 64
# Bounds for the offline format, not production sampling defaults.
INTERVAL_MS = (1_000, 86_400_000)
TIMEOUT_MS = (1, 60_000)
EVIDENCE_BYTES = (0, 65_536)


def capabilities():
    return {
        "version": VERSION,
        "schema_version": SCHEMA_VERSION,
        "offline": True,
        "validation_providers": list(VALIDATORS),
        "sampling_providers": ["http", "https"],
        "sampling_scope": "loopback_only",
        "limits": {
            "input_bytes": MAX_INPUT,
            "targets": MAX_TARGETS,
            "interval_ms": list(INTERVAL_MS),
            "timeout_ms": list(TIMEOUT_MS),
            "evidence_bytes": list(EVIDENCE_BYTES),
        },
    }
