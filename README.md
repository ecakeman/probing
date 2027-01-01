# 探诊 · Probing

探诊面向自管服务器的运维人员。客户服务器上的 **Probe** 负责监测、诊断和邮件提醒；工作电脑上的 **Client** 用来配置和查看证据。关掉 Client，Probe 仍应独立运行。厂商只分发更新。

**当前可用：Probe 离线预检、本机 HTTP 观测与断库补交。** Ubuntu 24.04 LTS amd64，Python 3.12。预检只需标准库；前台采样还需 PyMySQL 1.2.4 和本机 MySQL 8.4。本批不含 Client 或安装包。

在仓库根目录执行：

~~~sh
python3.12 -I -S -B probe/src capabilities
python3.12 -I -S -B probe/src diagnose --json
~~~

无需启动服务。自检的 `status=ok` 只表示本机内核类型、架构和 Python 版本符合预检要求。无策略时，MySQL 和 SMTP 都显示 `not_configured`；如在策略中声明了依赖，显示 `not_checked`。两种状态都没有连接依赖。

**试一次配置校验**：把以下两段分别保存到本地临时目录的 `policy.json` 和 `candidate.json`（UTF-8）。示例中的服务和目标只是标识，没有网络地址。实际使用时，策略应由管理员独立提供并保管；校验结果只对所给策略成立。

~~~json
{
  "schema_version": 1,
  "configured_dependencies": ["mysql"],
  "targets": [{
    "service_id": "api", "target_id": "health-1", "provider": "http",
    "min_interval_ms": 5000, "max_timeout_ms": 2000, "max_evidence_bytes": 512
  }]
}
~~~

~~~json
{
  "schema_version": 1, "revision": 7,
  "targets": [{
    "target_id": "health-1", "provider": "http",
    "interval_ms": 5000, "timeout_ms": 1500, "evidence_bytes": 256
  }]
}
~~~

将路径替换为实际文件路径：

~~~sh
python3.12 -I -S -B probe/src validate /tmp/candidate.json --policy /tmp/policy.json
python3.12 -I -S -B probe/src diagnose --policy /tmp/policy.json --json
~~~

应看到「配置版本 7 校验通过，未激活」，目标 `api/health-1`，间隔 5000 ms、超时 1500 ms、证据上限 256 字节。把候选超时改为 2001，再运行校验，预期指向 `config.targets[0].timeout_ms` 并以 2 退出。校验不改变配置，不代表目标可达。所有命令支持 `--json`；协议和限制见产品研究 §10.1。

**运行一次本机观测链路**：先在隔离环境准备可读的本地 HTTP 健康端点和专用的测试数据库。以下示例沿用上面两份输入，并由管理员单独提供 `local.json`。端点固定在 127.0.0.1，示例将 200 视为合格。路径和端口不接受候选配置覆盖。

~~~json
{
  "schema_version": 1, "probe_id": "local-probe",
  "journal": {"path": "/var/lib/probing/private/recovery.db", "max_bytes": 1048576, "ttl_ms": 600000},
  "mysql": {"unix_socket": "/run/mysqld/mysqld.sock", "user": "probing", "database": "probing"},
  "targets": [{
    "target_id": "health-1", "service_id": "api", "port": 8080,
    "path": "/health", "healthy_code": 200, "stale_ms": 15000
  }]
}
~~~

先将 `journal.path` 改为本机专用路径，预建由运行用户持有、权限为 `0700` 的目录。文件由 Probe 以 `0600` 创建，禁用链接和网络共享。沿用 B 的配置时须补上 `journal`，保留原 `probe_id` 和数据库。示例中的 1 MiB 仅限 SQLite 主文件，另留回滚文件空间；十分钟从每条记录入队时起算。两项均为测试值。

在专用 Python 3.12 虚拟环境中安装 `PyMySQL==1.2.4`。用本机受控的环境变量 `PROBING_MYSQL_PASSWORD` 提供密码，不写入 JSON 或命令行。首轮显式加 `--init-db` 建缺少的表，需要该库的建表与引用权限；常规运行省略此选项，使用仅能查询、插入和更新业务表的账户。将路径替换为实际文件：

~~~sh
python3.12 -I -B probe/src run candidate.json --policy policy.json --local local.json --init-db --json
~~~

启动时核对配置版本和摘要。相同版本可按原内容重启，改端口、路径、阈值或预算须递增版本。运行中每行一个事件，按 Ctrl+C 停止。`HEALTHY`、`UNHEALTHY` 是本次有效观测；超时为 `UNAVAILABLE`。`DB_DEGRADED` 表示数据库未确认，不能用来判断服务故障。启动时必须能连接 MySQL。运行中断库时先查看 `journal.pending` 和 `oldest_age_ms`。重启要用原日志路径。恢复时按原 ID 核账，冷启动的 `replay` 可能先于 `activated`。查看 `replay.action`：`verified` 是只读确认原记录，`first_write` 是积压记录首次写入，`resubmitted` 才是按原 ID 补交。`verified_only` 仅在只读确认时为 `true`，不能单凭 `false` 判定补交。`committed=false` 时不能认作已落库。`committed=true` 且 `journal_acked=false` 表示 MySQL 已确认、本机清理未确认；按日志故障保全现场，重启后先核对原件，勿手工重复写入。停机时尚未交付的其他样本会单独报未确认，不代表数据库故障。

日志满时保留旧项、拒收新项；到期移除并累计 `gap_count`，用 `last_gap` 区分 `capacity` 与 `ttl`。`JOURNAL_ERROR` 表示无法可靠继续，可能有缺口。停用自动拉起，保全原目录（含 `recovery.db-guard`、阻断旁文件及 SQLite 文件）、队首、游标与告警。交付前会同步绑定当前队首和本次尝试的故障位；原位标记和其他通道全部拒写时，重启无法区分无痕冲突与普通丢回执。须先恢复并核验介质，按 MySQL 两种唯一键、原件和审计记录人工对账，明确处置及缺口后再用原路径恢复。不要删除日志或用旧版覆盖游标。

同一 observation ID 或 Probe/序号出现异内容时会审计 ID 与序号并持久阻断队首；阻断表行与受保护的 `recovery.db-blocked` 旁文件必须逐项一致并共同指向真实队首，任一缺失、截断或不一致都按 `JOURNAL_ERROR` 失败关闭。阻断标记写入失败也必须保留现场并报错。阻断项不会因 TTL、停机、重启或换 revision 被清理，也不会让后续队列项绕过。出现 `blocked_observation_conflict`/`JOURNAL_ERROR` 后停止并非零退出，人工核对原 Probe、MySQL 两侧唯一键、日志主旁文件、阻断旁文件、游标与缺口；只有确认原行已提交或同内容幂等后，才能按受控流程清除阻断。

### 在本机排查采样延迟

每条 `run` 事件都带有输出时刻的 `health`。目标返回 200 时，即使数据库断开，也能同时看到 `HEALTHY` 和 `DB_DEGRADED`。看 `retry_ms` 了解本轮退避，恢复后对照进程累计重试 `db_retry_count` 和积压 `journal.pending`。主文件到达 `limit_bytes` 后仍可能复用空闲页，实际拒收看 `capacity_count`。

比较 `in_flight`、`peak_in_flight` 和 `concurrency_limit`，查看超时 `timeout_count` 和并发满跳过 `skipped_count` 是否增长。同目标忙单列为 `target_busy`。`cpu_ms` 是进程累计 CPU 毫秒，`peak_rss_kib` 是峰值驻留内存 KiB。读数不可用时文本显示“未知”，JSON 为 `null`。详见[产品研究 §10.2](research/PROBING_PRODUCT_RESEARCH.md)。

| 按顺序阅读 | 用它回答什么 |
| --- | --- |
| [决策登记表](research/PROBING_DECISION_REGISTER.md) | 哪些决定已冻结？本次修改依据什么？如何同步维护？ |
| [产品研究与验收](research/PROBING_PRODUCT_RESEARCH.md) | 谁负责、数据去哪、属于哪个阶段、怎样证明行为正确？ |
| [更新与发布](research/PROBING_UPDATE_RELEASE_AND_ROLLOUT.md) | PR 怎么验证、何时能发包、升级失败如何恢复？ |

提交变更前请读 [仓库工作规则](AGENTS.md)。任何修改都随同一 PR 记录三份文档的影响；没有依据、没有同步或没有验证的改动不合入。
