"""Join an offline approval to trusted local bindings before activating a schedule."""

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import socket
import time
import uuid

from capabilities import VERSION
from config import Rejected, _fields, _identifier, _integer, _read, load_policy, validate


def bindings(policy_path, candidate_path, local_path):
    policy = load_policy(policy_path)
    approved = validate(candidate_path, policy)
    if "mysql" not in policy.configured:
        raise Rejected("policy.configured_dependencies", "missing_mysql", "运行策略必须声明 MySQL")
    doc = _read(local_path, "local")
    _fields(doc, "local", ("schema_version", "probe_id", "mysql", "targets"))
    _integer(doc["schema_version"], "local.schema_version", (1, 1))
    probe = _identifier(doc["probe_id"], "local.probe_id")
    db = doc["mysql"]
    _fields(db, "local.mysql", ("unix_socket", "user", "database"))
    for field in ("user", "database"):
        _identifier(db[field], "local.mysql." + field)
    path = db["unix_socket"]
    if (not isinstance(path, str) or not path.startswith("/") or "\x00" in path
            or len(path.encode("utf-8", errors="replace")) > 107 or not path.isprintable()):
        raise Rejected("local.mysql.unix_socket", "invalid_socket", "需要本机套接字绝对路径")
    targets = {t["target_id"]: t for t in approved["targets"]}
    if not isinstance(doc["targets"], list) or len(doc["targets"]) != len(targets):
        raise Rejected("local.targets", "invalid_binding", "须为每个获准目标提供唯一绑定")
    bound = []
    for i, entry in enumerate(doc["targets"]):
        at = f"local.targets[{i}]"
        _fields(entry, at, ("target_id", "service_id", "port", "path", "healthy_code", "stale_ms"))
        key = _identifier(entry["target_id"], at + ".target_id")
        target = targets.pop(key, None)
        if not target or entry["service_id"] != target["service_id"]:
            raise Rejected(at, "invalid_binding", "目标与获准的服务不匹配或重复")
        _integer(entry["port"], at + ".port", (1, 65535))
        _integer(entry["healthy_code"], at + ".healthy_code", (200, 299))
        _integer(entry["stale_ms"], at + ".stale_ms", (1, 604_800_000))
        route = entry["path"]
        if (not isinstance(route, str) or not re.fullmatch(r"/[A-Za-z0-9_./~-]{0,255}", route)
                or "//" in route or {".", ".."}.intersection(route.split("/"))):
            raise Rejected(at + ".path", "invalid_path", "需要固定绝对路径，不允许 URL 或查询串")
        bound.append({**target, **entry})
    config = {"probe_id": probe, "revision": approved["revision"], "capability_version": VERSION,
              "targets": sorted(bound, key=lambda t: t["target_id"])}
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    return config, hashlib.sha256(encoded).hexdigest(), db


def report(event, as_json):
    if as_json:
        print(json.dumps(event, ensure_ascii=False, separators=(",", ":")), flush=True)
    elif event["event"] == "activated":
        print(f"已激活 {event['probe_id']} 配置版本 {event['revision']} · {event['config_hash']}", flush=True)
    elif event["event"] == "observation":
        print(f"{event['target_id']} #{event['sequence']} {event['status']} ({event['reason']}) "
              f"· 最近有效 {event['last_valid_status'] or '未知'} · {event['freshness']} "
              f"· 最近成功时间(ms) {event['last_success_ms']} "
              f"· MySQL {event['database']} · 未确认 {event['unconfirmed']} "
              f"· {event['observation_id']}", flush=True)
    else:
        print(event["status"], flush=True)


class History:
    """Last valid health is separate from attempt quality and database health."""

    def __init__(self, previous):
        self.valid_at = previous.get("last_valid_ms")
        self.status = previous.get("last_valid_status")
        self.success = previous.get("last_success_ms")

    def record(self, sample, now):
        if sample["status"] in ("HEALTHY", "UNHEALTHY"):
            self.valid_at = sample["observed_ms"]
            self.status = sample["status"]
            if self.status == "HEALTHY":
                self.success = self.valid_at
        fresh = self.valid_at is not None and 0 <= now - self.valid_at < sample["stale_ms"]
        return {"last_valid_status": self.status, "last_success_ms": self.success,
                "last_valid_ms": self.valid_at, "freshness": "FRESH" if fresh else "STALE"}


async def watch(config, sequence, previous, store, output):
    import scheduler
    import storage

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    histories = {t["target_id"]: History(previous.get(t["target_id"], {})) for t in config["targets"]}
    unconfirmed = failures = 0
    retry_at = 0

    async def emit(target, planned_ms, result):
        nonlocal sequence, unconfirmed, failures, retry_at
        sequence += 1
        sample = {
            "observation_id": str(uuid.uuid4()), "probe_id": config["probe_id"],
            "sequence": sequence, "revision": config["revision"],
            "service_id": target["service_id"], "target_id": target["target_id"],
            "planned_ms": planned_ms,
            "stale_ms": target["stale_ms"], **result,
        }
        committed = False
        if loop.time() >= retry_at:
            try:
                await asyncio.to_thread(store.append, sample)
            except storage.Unavailable:
                failures = min(failures + 1, 6)
                retry_at = loop.time() + 0.25 * 2 ** failures
            else:
                failures = 0
                committed = True
        if not committed:
            unconfirmed += 1
        summary = histories[target["target_id"]].record(sample, time.time_ns() // 1_000_000)
        output({"event": "observation", **sample, **summary, "committed": committed,
                "database": "OK" if committed else "DB_DEGRADED", "unconfirmed": unconfirmed})

    await scheduler.run(config["targets"], emit, stop)


def serve(args):
    config, digest, db = bindings(args.policy[0], args.config, args.local[0])
    password = os.environ.get("PROBING_MYSQL_PASSWORD")
    if not password:
        raise Rejected("local.mysql", "missing_secret", "未设置本机 MySQL 凭据")
    try:
        import storage
    except ModuleNotFoundError as exc:
        if exc.name != "pymysql":
            raise
        raise Rejected("local.mysql", "missing_driver", "请使用包含数据库驱动的 Probe 归档") from None

    def output(event):
        report(event, args.json)

    probe = config["probe_id"]
    # Linux abstract addresses disappear when the owning process exits.
    with socket.socket(socket.AF_UNIX) as lock:
        try:
            lock.bind("\0probing." + probe)
        except OSError:
            raise Rejected("local.probe_id", "already_running", "无法取得本机探针的单实例锁") from None
        store = storage.Store(**db, password=password)
        audit = logging.getLogger("storage.audit")
        sink = logging.StreamHandler()
        audit.addHandler(sink)
        try:
            if args.init_db:
                store.initialize()
            sequence = store.activate(probe, config["revision"], digest, config)
            previous = store.history(probe, config["revision"])
            output({"event": "activated", "probe_id": probe, "revision": config["revision"],
                    "config_hash": digest, "sequence": sequence})
            asyncio.run(watch(config, sequence, previous, store, output))
        except storage.Conflict as exc:
            raise Rejected("config.revision", exc.code, "版本或观测与已有记录冲突") from None
        except storage.Unavailable:
            output({"event": "startup", "status": "DB_DEGRADED", "activated": None})
            return 1
        finally:
            audit.removeHandler(sink)
            sink.close()
            store.close()
    return 0
