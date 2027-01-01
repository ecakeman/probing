"""Join an offline approval to trusted local bindings before activating a schedule."""

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import signal
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from capabilities import VERSION
from config import Rejected, _fields, _identifier, _integer, _read, load_policy, validate
from health import Health


def bindings(policy_path, candidate_path, local_path):
    policy = load_policy(policy_path)
    approved = validate(candidate_path, policy)
    if "mysql" not in policy.configured:
        raise Rejected("policy.configured_dependencies", "missing_mysql", "运行策略必须声明 MySQL")
    doc = _read(local_path, "local")
    _fields(doc, "local", ("schema_version", "probe_id", "mysql", "targets", "journal"))
    _integer(doc["schema_version"], "local.schema_version", (1, 1))
    probe = _identifier(doc["probe_id"], "local.probe_id")
    journal = doc["journal"]
    _fields(journal, "local.journal", ("path", "max_bytes", "ttl_ms"))
    path = journal["path"]
    if (not isinstance(path, str) or not os.path.isabs(path) or not path.isprintable()
            or os.path.normpath(path) != path or len(path.encode()) > 4095):
        raise Rejected("local.journal.path", "invalid_path", "需要私有目录内的本机绝对路径")
    _integer(journal["max_bytes"], "local.journal.max_bytes", (65536, 1 << 30))
    _integer(journal["ttl_ms"], "local.journal.ttl_ms", (1, 604_800_000))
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
    return config, hashlib.sha256(encoded).hexdigest(), db, journal


def replay_one(journal, store, now_ms, pool=None, *, receipt=None, notify=None):
    """A failed or ambiguous MySQL commit must leave the original envelope intact."""
    import storage

    def local(operation, *args):
        if pool is None:  # Caller owns the SQLite connection.
            return operation(*args)
        return pool.submit(operation, *args).result()

    sample = local(journal.claim, now_ms)
    if sample is not None:
        retain_head = False
        try:
            action = "verified"
            try:
                in_flight = local(lambda: journal.needs_verification)
                if not (in_flight and store.verify(sample)):
                    action = "resubmitted" if in_flight else "first_write"
                    store.append(sample)
            except storage.Conflict:
                if notify:
                    notify(None, sample, action)
                # A conflict is terminal evidence. Persist the exact head before
                # releasing it so TTL, restart, or a new revision cannot bypass it.
                retain_head = True
                try:
                    local(journal.block, sample, "observation_conflict")
                except BaseException:
                    logging.getLogger("storage.audit").warning(
                        "observation_conflict journal_block_failed observation_id=%s sequence=%s",
                        sample["observation_id"], sample["sequence"])
                    raise
                error = storage.Conflict("observation_conflict")
                error.replay_blocked = True
                raise error from None
            except storage.Unavailable as error:
                # Local cancellation leaves the head protected without a database reply.
                if notify and not isinstance(error, storage.Cancelled):
                    notify("DB_DEGRADED", sample, action)
                raise
            # Count a completed attempt before a local ACK can fail.
            if notify:
                notify("OK", sample, action)
            # A local ACK failure must not undo a known MySQL result. Publish
            # the receipt to the caller even when this function raises.
            if receipt is not None:
                receipt.update(sample=sample, action=action, verified_only=action == "verified",
                               journal_acked=False)
            local(journal.ack, sample)
            if receipt is not None:
                receipt["journal_acked"] = True
        finally:
            if not retain_head:
                local(journal.release)
    return sample


def receipt_stats(journal, receipt):
    from journal import JournalError

    try:
        return journal.stats(now_ms(), expire=receipt["journal_acked"])
    except JournalError:
        if receipt["journal_acked"]:
            raise
        # Preserve the original ACK error when the journal is unreadable too.
        return None


def delivery_detail(receipt):
    sample = receipt["sample"]
    action = {"verified": "verified", "resubmitted": "submitted", "first_write": "written"}[receipt["action"]]
    detail = {"action": action, "observation_id": sample["observation_id"],
              "sequence": sample["sequence"], "revision": sample["revision"], "committed": True}
    if not receipt["journal_acked"]:
        detail["ack_failed"] = True
    return detail


def replay_event(receipt, stats):
    sample = receipt["sample"]
    event = {"event": "replay", "observation_id": sample["observation_id"],
             "sequence": sample["sequence"], "revision": sample["revision"], "committed": True,
             "action": receipt["action"], "verified_only": receipt["verified_only"],
             "journal_acked": receipt["journal_acked"]}
    event["delivery"] = delivery_detail(receipt)
    if stats is not None:
        event["journal"] = stats
    return event


def report(event, as_json):
    if as_json:
        print(json.dumps(event, ensure_ascii=False, separators=(",", ":")), flush=True)
        return
    if event["event"] == "activated":
        print(f"已激活 {event['probe_id']} 配置版本 {event['revision']} · {event['config_hash']}", flush=True)
    elif event["event"] == "observation":
        admission = "已入队" if event["accepted_by_journal"] else "拒绝入队"
        pending = event["unconfirmed"] if event["unconfirmed"] is not None else "未知"
        detail = ""
        if event.get("delivery", {}).get("action") == "written":
            detail = f"· 已提交 配置版本 {event['revision']} "
        elif event["unconfirmed"] is None:
            detail = f"· 配置版本 {event['revision']} "
        print(f"{event['target_id']} #{event['sequence']} {event['status']} ({event['reason']}) "
              f"· 最近有效 {event['last_valid_status'] or '未知'} · {event['freshness']} "
              f"· 最近成功时间(ms) {event['last_success_ms']} "
              f"· MySQL {event['database']} · 本次{'已确认' if event['committed'] else '未确认'} "
              f"· {admission} · 积压 {pending} "
              f"{detail}· {event['observation_id']}", flush=True)
    elif event["event"] == "replay":
        action = {"verified": "已确认原记录", "first_write": "积压记录已首次写入",
                  "resubmitted": "已补交"}[event["action"]]
        print(f"{action} #{event['sequence']} 配置版本 {event['revision']} · {event['observation_id']}", flush=True)
    elif event.get("possible_gap"):
        print(event["status"], event["reason"], "本机日志不可用，可能有数据缺口，已停止采样", flush=True)
    else:
        print(event["status"], event.get("reason", ""), flush=True)
    if event.get("journal_acked") is False:
        print("MySQL 已确认，本机日志 ACK 未确认", flush=True)
    if event.get("secondary_reason"):
        print("附加错误", event["secondary_reason"], flush=True)
    if "journal" in event:
        info = event["journal"]
        print(f"待补交 {info['pending']} · 最久等待(ms) {info['oldest_age_ms']} "
              f"· 容量拒收 {info['capacity_count']} · 过期 {info['expired_count']} "
              f"· 累计缺口 {info['gap_count']} · 原因 {info['last_gap'] or '无'}", flush=True)
        if info.get("blocked"):
            print(f"补交阻断 #{info['blocked_sequence']} · {info['blocked_reason']}", flush=True)
        if "limit_bytes" in info:
            print(f"日志主文件(B) {_reading(info['file_bytes'])}/{info['limit_bytes']} "
                  f"· 回滚文件(B) {_reading(info['rollback_bytes'])} · TTL(ms) {info['ttl_ms']}", flush=True)
    if "health" in event:
        h = event["health"]
        print(f"Probe {h['phase']} · 活动版本 {_reading(h['active_revision'])} "
              f"· 运行(ms) {h['uptime_ms']} · CPU累计(ms) {_reading(h['cpu_ms'])} "
              f"· 峰值内存(KiB) {_reading(h['peak_rss_kib'])} "
              f"· 在途 {h['in_flight']}/{h['concurrency_limit']} 峰值 {h['peak_in_flight']} "
              f"· 超时 {h['timeout_count']} · 并发满跳过 {h['skipped_count']} "
              f"· MySQL {h['database']} · 已重试 {h['db_retry_count']} · 退避(ms) {h['retry_ms']}", flush=True)


def _reading(value):
    return "未知" if value is None else value


class History:
    """Last valid health is separate from attempt quality and database health."""

    def __init__(self, previous):
        self.valid_at = previous.get("last_valid_ms")
        self.status = previous.get("last_valid_status")
        self.success = previous.get("last_success_ms")
        self.valid_sequence = previous.get("last_valid_sequence", 0)
        self.success_sequence = previous.get("last_success_sequence", 0)

    def record(self, sample, now):
        sequence = sample["sequence"]
        if sample["status"] in ("HEALTHY", "UNHEALTHY") and sequence > self.valid_sequence:
            self.valid_sequence = sequence
            self.valid_at = sample["observed_ms"]
            self.status = sample["status"]
        if sample["status"] == "HEALTHY" and sequence > self.success_sequence:
            self.success_sequence = sequence
            self.success = sample["observed_ms"]
        fresh = self.valid_at is not None and 0 <= now - self.valid_at < sample["stale_ms"]
        return {"last_valid_status": self.status, "last_success_ms": self.success,
                "last_valid_ms": self.valid_at, "freshness": "FRESH" if fresh else "STALE"}


def now_ms():
    return time.time_ns() // 1_000_000


class _JournalWorker:
    """Serialize the failure boundary with SQLite, including already queued calls."""

    def __init__(self, pool, journal, stop):
        self.pool = pool
        self.journal = journal
        self.loop = asyncio.get_running_loop()
        self.stop = stop
        self.first_error = None
        self.write_failed = False
        self.stats_failed = False

    def submit(self, operation, *args):
        return self.pool.submit(self._run, operation, *args)

    def _fail(self, error):
        if self.first_error is None:
            self.first_error = error
            self.loop.call_soon_threadsafe(self.stop.set)

    def _run(self, operation, *args):
        from journal import JournalError

        # Permit release of the in-memory claim and mandatory conflict
        # protection for an already attempted delivery, never a new put.
        if self.write_failed and operation not in (self.journal.release, self.journal.block):
            raise JournalError(self.first_error.code)
        try:
            return operation(*args)
        except JournalError as error:
            self.write_failed = True
            self._fail(error)
            raise

    def _stats(self):
        from journal import ExpiryError, JournalError

        if self.stats_failed:
            return None
        try:
            # After a failed write even a snapshot must skip TTL deletion.
            if self.write_failed:
                return self.journal.stats(now_ms(), expire=False)
            return self.journal.stats(now_ms())
        except JournalError as error:
            self.stats_failed = True
            if isinstance(error, ExpiryError):
                self.write_failed = True
            self._fail(error)
            return None

    async def stats(self):
        return await self.loop.run_in_executor(self.pool, self._stats)


async def watch(config, sequence, previous, store, output, journal, pool, health=None):
    import scheduler
    import storage

    if health is None:
        health = Health(scheduler.CONCURRENCY)
        health.database = "OK"
        health.phase = "RUNNING"
        health.revision = config["revision"]
    stop = asyncio.Event()
    worker = _JournalWorker(pool, journal, stop)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    histories = {t["target_id"]: History(previous.get(t["target_id"], {})) for t in config["targets"]}
    wake = asyncio.Event()
    wake.set()
    failures = 0
    backoff = 0
    reported_gaps = 0
    display = asyncio.Lock()
    # Hold at most one schedule's worth of results for immediate confirmation. The
    # durable FIFO, never this display buffer, owns all delivery attempts.
    waiting = {}

    def publish(event):
        # A pending admission can finish before either task returns to watch.
        if stop.is_set():
            health.phase = "STOPPING"
            health.retry_ms = 0
        output(event)

    def database_reply(status, sample, action):
        nonlocal failures, backoff
        health.database_reply(status, sample, action)
        if status == "DB_DEGRADED" and not stop.is_set():
            # An admission may hold display when the reply arrives. Publish
            # the selected delay with the failure, before the next snapshot.
            failures = min(6, failures + 1)
            backoff = random.uniform(0.125, 0.25) * 2 ** failures
            health.retry_ms = round(backoff * 1000)

    def notify(status, sample, action):
        loop.call_soon_threadsafe(database_reply, status, sample, action)

    def observation(sample, stats, *, committed=False, queued=True, **details):
        summary = histories[sample["target_id"]].record(sample, now_ms())
        publish({"event": "observation", **sample, **summary, "committed": committed,
                 "database": health.database,
                 "unconfirmed": stats["pending"] if stats is not None else None,
                 "accepted_by_journal": queued, **({"journal": stats} if stats is not None else {}), **details})

    def flush_waiting(stats):
        for sample in waiting.values():
            observation(sample, stats)
        waiting.clear()

    async def admit(sample):
        async with display:
            accepted = await asyncio.wrap_future(worker.submit(journal.put, sample, now_ms()))
            if failures or not accepted or len(waiting) >= len(histories):
                stats = await worker.stats()
                flush_waiting(stats)
                observation(sample, stats, queued=accepted)
            else:
                waiting[sample["sequence"]] = sample
            wake.set()

    async def emit(target, planned_ms, result):
        nonlocal sequence
        sequence += 1
        sample = {
            "observation_id": str(uuid.uuid4()), "probe_id": config["probe_id"],
            "sequence": sequence, "revision": config["revision"],
            "service_id": target["service_id"], "target_id": target["target_id"],
            "planned_ms": planned_ms, "stale_ms": target["stale_ms"], **result,
        }

        # Cancellation of a scheduler job must not detach a SQLite write
        # from the local result. Finish admission without waiting for MySQL.
        admission = asyncio.create_task(admit(sample))
        try:
            await asyncio.wait([admission])
        finally:
            await admission

    async def confirmed(receipt):
        nonlocal failures
        row = receipt["sample"]
        async with display:
            failures = 0
            stats = None
            try:
                stats = await worker.stats()
            finally:
                # Even if reading the journal fails, report the database fact.
                if waiting.pop(row["sequence"], None) is not None:
                    details = {"journal_acked": receipt["journal_acked"]}
                    if not receipt["journal_acked"]:
                        details["delivery"] = delivery_detail(receipt)
                    observation(row, stats, committed=True, **details)
                else:
                    if row["revision"] == config["revision"] and row["target_id"] in histories:
                        histories[row["target_id"]].record(row, now_ms())
                    publish(replay_event(receipt, stats))

    async def drain():
        nonlocal reported_gaps
        while not stop.is_set():
            await wake.wait()
            if stop.is_set():
                return
            wake.clear()
            health.retry_ms = 0
            receipt = {}
            try:
                await asyncio.to_thread(replay_one, journal, store, now_ms(), worker, receipt=receipt, notify=notify)
            except storage.Cancelled:
                return  # Shutdown flushes unconfirmed samples with the last known state.
            except storage.Unavailable:
                async with display:
                    stats = await worker.stats()
                    # A failed backlog write may have no new observation to carry
                    # the database verdict when shutdown cancels the first GET.
                    had_waiting = bool(waiting)
                    flush_waiting(stats)
                    stopping = stop.is_set()
                    if not stopping or not had_waiting:
                        publish({"event": "recovery", "status": "DB_DEGRADED",
                                 "retry_ms": 0 if stopping else health.retry_ms,
                                 **({"journal": stats} if stats is not None else {})})
                    if stopping:
                        return
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except TimeoutError:
                    pass
                wake.set()
                continue
            finally:
                if receipt:
                    await confirmed(receipt)
            if receipt:
                wake.set()
                continue
            async with display:
                stats = await worker.stats()
                if stats is None:
                    return
                if not stats["pending"] and waiting:
                    flush_waiting(stats)  # Expired before delivery.
                if stats["gap_count"] > reported_gaps:
                    reported_gaps = stats["gap_count"]
                    publish({"event": "recovery", "status": health.database,
                            "journal": stats})

    replay = asyncio.create_task(drain())
    schedule = asyncio.create_task(scheduler.run(config["targets"], emit, stop, health=health))
    tasks = (schedule, replay)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        health.phase = "STOPPING"
        health.retry_ms = 0
        store.close()
        # Wake idle delivery, interrupt MySQL via close(), and let both
        # workers finish any SQLite transaction and surface its result.
        wake.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        if waiting:
            # Unsent rows are unconfirmed, not evidence of a database outage.
            flush_waiting(await worker.stats())
        if worker.first_error is not None:
            raise worker.first_error
        for task in tasks:
            if not task.cancelled():
                task.result()


def serve(args):
    import scheduler
    from journal import Journal, JournalError

    config, digest, db, options = bindings(args.policy[0], args.config, args.local[0])
    password = os.environ.get("PROBING_MYSQL_PASSWORD")
    if not password:
        raise Rejected("local.mysql", "missing_secret", "未设置本机 MySQL 凭据")
    try:
        import storage
    except ModuleNotFoundError as exc:
        if exc.name != "pymysql":
            raise
        raise Rejected("local.mysql", "missing_driver", "请使用包含数据库驱动的 Probe 归档") from None

    health = Health(scheduler.CONCURRENCY)

    def output(event):
        report({**event, "health": health.snapshot()}, args.json)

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
        preserve_error = False
        detail = {}
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                journal = pool.submit(Journal, probe_id=probe, **options).result()
                try:
                    blocked = pool.submit(journal.blocked_info).result()
                    if blocked is not None:
                        raise JournalError("blocked_" + blocked["reason"])
                    if pool.submit(journal.recovery_pending).result():
                        # Reconcile the original delivery before activating a new revision.
                        receipt = {}
                        try:
                            replay_one(journal, store, now_ms(), pool, receipt=receipt,
                                       notify=health.database_reply)
                        finally:
                            if receipt:
                                stats = None
                                try:
                                    stats = pool.submit(receipt_stats, journal, receipt).result()
                                finally:
                                    output(replay_event(receipt, stats))
                    if args.init_db:
                        store.initialize()
                    sequence = store.activate(probe, config["revision"], digest, config)
                    health.database = "OK"
                    health.revision = config["revision"]
                    sequence = max(sequence, pool.submit(lambda: journal.cursor).result())
                    previous = store.history(probe, config["revision"])
                    health.phase = "RUNNING"
                    output({"event": "activated", "probe_id": probe, "revision": config["revision"],
                            "config_hash": digest, "sequence": sequence,
                            "journal": pool.submit(journal.stats, now_ms()).result()})
                    asyncio.run(watch(config, sequence, previous, store, output, journal, pool, health))
                except storage.Unavailable:
                    # Journal cleanup can fail too. Its terminal report must still
                    # reflect the database failure that preceded it.
                    health.database = "DB_DEGRADED"
                    raise
                except (JournalError, storage.Conflict) as exc:
                    preserve_error = isinstance(exc, JournalError) or getattr(exc, "replay_blocked", False)
                    raise
                finally:
                    try:
                        pool.submit(journal.close).result()
                    except JournalError:
                        if not preserve_error:
                            raise
                        detail["secondary_reason"] = "journal_close_failed"
        except JournalError as exc:
            health.phase = "FAILED"
            health.retry_ms = 0
            blocked = exc.code == "blocked_observation_conflict"
            output({"event": "recovery",
                    "status": "FAILED" if blocked else "JOURNAL_ERROR",
                    "reason": exc.code, "possible_gap": False if blocked else True, **detail})
            return 1
        except storage.Conflict as exc:
            if getattr(exc, "replay_blocked", False):
                health.phase = "FAILED"
                health.retry_ms = 0
                output({"event": "recovery", "status": "FAILED",
                        "reason": "blocked_observation_conflict", "possible_gap": False, **detail})
                return 1
            raise Rejected("config.revision", exc.code, "版本或观测与已有记录冲突") from None
        except storage.Unavailable:
            health.phase = "FAILED"
            output({"event": "startup", "status": "DB_DEGRADED", "activated": None})
            return 1
        finally:
            audit.removeHandler(sink)
            sink.close()
            store.close()
    return 0
