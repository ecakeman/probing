"""Offline v1 input contract. Policy and candidate are parsed independently."""

import json
import os
import re
import stat
from dataclasses import dataclass

from capabilities import (
    DEPENDENCIES, EVIDENCE_BYTES, INTERVAL_MS, MAX_INPUT, MAX_TARGETS,
    SCHEMA_VERSION, TIMEOUT_MS, VALIDATORS, capabilities,
)


class Rejected(ValueError):
    """Only static schema paths, numeric indices and fixed messages leave this module."""

    def __init__(self, field, code, message):
        super().__init__(message)
        self.field = field
        self.code = code


@dataclass(frozen=True)
class Policy:
    targets: dict
    configured: tuple[str, ...]


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _invalid_number(_):
    raise ValueError("not an integer")


def _parse_integer(token):
    # The largest integer in v1 is a signed 64-bit revision.
    if len(token.lstrip("-")) > 19:
        raise ValueError("oversized integer")
    return int(token)


def _read(path, source):
    # Open once, reject non-regular inputs without waiting for a FIFO writer.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(MAX_INPUT + 1)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        raise Rejected(source, "unreadable", "需要可读的本地普通文件") from None
    if len(data) > MAX_INPUT:
        raise Rejected(source, "too_large", f"文件不能超过 {MAX_INPUT} 字节")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_int=_parse_integer,
                          parse_constant=_invalid_number, parse_float=_invalid_number)
    except json.JSONDecodeError as error:
        raise Rejected(source, "invalid_json", f"JSON 语法错误：第 {error.lineno} 行第 {error.colno} 列") from None
    except (ValueError, RecursionError):
        raise Rejected(source, "invalid_json", "需要 UTF-8 JSON，键不能重复，数值仅限整数") from None


def _fields(obj, at, required, optional=()):
    if not isinstance(obj, dict):
        raise Rejected(at, "invalid_type", "需要 JSON 对象")
    for position, key in enumerate(obj, 1):
        if key not in required and key not in optional:
            raise Rejected(at, "unknown_field", f"第 {position} 个字段未定义")
    for key in required:
        if key not in obj:
            raise Rejected(f"{at}.{key}", "missing_field", "缺少必填字段")


def _identifier(value, at):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise Rejected(at, "invalid_id", "需要 1–64 位字母数字标识，非首位允许短横线和下划线")
    return value


def _integer(value, at, bounds):
    low, high = bounds
    if type(value) is not int:
        raise Rejected(at, "invalid_type", "需要整数")
    if value < low:
        raise Rejected(at, "out_of_range", "低于允许的下限")
    if value > high:
        raise Rejected(at, "out_of_range", "超过允许的上限")


def _targets(doc, source, fields):
    if type(doc["schema_version"]) is not int or doc["schema_version"] != SCHEMA_VERSION:
        raise Rejected(f"{source}.schema_version", "unsupported_schema", "只支持版本 1")
    targets = doc["targets"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        raise Rejected(f"{source}.targets", "invalid_targets", f"需要 1 至 {MAX_TARGETS} 个目标")
    seen = set()
    for index, target in enumerate(targets):
        at = f"{source}.targets[{index}]"
        _fields(target, at, ("target_id", "provider", *fields))
        identifier = _identifier(target["target_id"], f"{at}.target_id")
        if identifier in seen:
            raise Rejected(f"{at}.target_id", "duplicate_target", "目标不能重复")
        seen.add(identifier)
        if target["provider"] not in VALIDATORS:
            raise Rejected(f"{at}.provider", "unsupported_provider", "不支持此校验能力")
        yield identifier, target, at


def load_policy(path):
    doc = _read(path, "policy")
    _fields(doc, "policy", ("schema_version", "targets"), ("configured_dependencies",))
    configured = doc.get("configured_dependencies", [])
    if (not isinstance(configured, list) or len(configured) > len(DEPENDENCIES)
            or any(name not in DEPENDENCIES for name in configured)
            or len(set(configured)) != len(configured)):
        raise Rejected("policy.configured_dependencies", "invalid_dependencies",
                       "仅允许不重复的 mysql、smtp 名称")
    grants = {}
    fields = ("service_id", "min_interval_ms", "max_timeout_ms", "max_evidence_bytes")
    for identifier, grant, at in _targets(doc, "policy", fields):
        _identifier(grant["service_id"], f"{at}.service_id")
        _integer(grant["min_interval_ms"], f"{at}.min_interval_ms", INTERVAL_MS)
        _integer(grant["max_timeout_ms"], f"{at}.max_timeout_ms", TIMEOUT_MS)
        _integer(grant["max_evidence_bytes"], f"{at}.max_evidence_bytes", EVIDENCE_BYTES)
        grants[identifier] = grant
    return Policy(grants, tuple(configured))


def validate(path, policy):
    doc = _read(path, "config")
    _fields(doc, "config", ("schema_version", "revision", "targets"))
    _integer(doc["revision"], "config.revision", (1, 2**63 - 1))
    approved = []
    fields = ("interval_ms", "timeout_ms", "evidence_bytes")
    for identifier, target, at in _targets(doc, "config", fields):
        grant = policy.targets.get(identifier)
        if not grant or target["provider"] != grant["provider"]:
            raise Rejected(f"{at}.target_id", "not_allowed", "目标与能力组合未获授权")
        _integer(target["interval_ms"], f"{at}.interval_ms",
                 (grant["min_interval_ms"], INTERVAL_MS[1]))
        _integer(target["timeout_ms"], f"{at}.timeout_ms",
                 (TIMEOUT_MS[0], min(grant["max_timeout_ms"], target["interval_ms"] - 1)))
        _integer(target["evidence_bytes"], f"{at}.evidence_bytes",
                 (0, grant["max_evidence_bytes"]))
        approved.append({
            "service_id": grant["service_id"], "target_id": grant["target_id"],
            "provider": grant["provider"], "budget": {k: target[k] for k in fields},
        })
    return {**capabilities(), "status": "validated", "activated": False,
            "revision": doc["revision"], "targets": approved}
