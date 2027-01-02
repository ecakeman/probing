# 探诊（Probing）产品研究与验收基线

**审阅状态：** 绿地重建产品/架构评审稿；不是已完成实现，也不是代码审计结论
**研究日期：** 2026-12-26 UTC；基线对齐：2026-12-28 UTC
**目标：** 为独立的 Probing 项目重新定义产品边界、运行合同、数据与更新路径，并给出可复核的竞品证据和实施门槛。
**适用范围：** 产品定义、阶段顺序与验收；开发前先读决策登记表 §5。
**决策索引：** 见 [PROBING_DECISION_REGISTER.md](PROBING_DECISION_REGISTER.md)，后续只按增量决策维护。

## 1. 结论

[ecakeman/probing](https://github.com/ecakeman/probing) 从空仓库独立起步。下文把历史研究、已定决策与待验证的能力分开；当前进度以仓库提交、检查与验收证据为准。

按最新讨论，本报告把 **Probing 服务端**定义为安装在客户服务器/客户网络节点上的常驻业务节点，而不只是一个采集进程。它运行 Probe、服务配置、业务状态、Episode/诊断任务、知识检索和通知发送；客户 MySQL 保存业务记录与索引。工作电脑上的 **Client** 只作为连接、配置和展示界面，不是服务运行的依赖。出问题时由客户服务器上的 Probe 给运维人员发提醒邮件；运维人员再打开 Client 连接 Probe 查看完整证据和诊断。厂商更新端仍然只发布软件更新，不承载客户业务任务、配置、检查结果或诊断数据。

建议把 Probing 做成一款**客户控制、常驻、可自我运行的诊断服务**：从已授权网络位置采样，维护 Observation、Episode 和诊断任务，在客户 MySQL 中持久化，并按客户配置发电子邮件通知。它不执行自动修复，不接收厂商服务器下发的业务任务，也不把业务事件上传厂商。

v1 由 Client 主动通过受限 SSH 本地转发连接 Probe 的回环 API。LAN/VPN 可提供到 SSH 主机的路由，直连 TLS API 留待后续。工作电脑关机不影响监控、诊断或邮件。

“灵巧”应来自明确的 Provider 能力、版本化配置、一个可控调度器、正确的不可用语义和易部署的边缘组件，而不是任意插件/脚本、远程命令或多个厂商控制服务。第一版优先证明：能可靠部署和撤销、能按目标授权、离线与重启不会伪报健康、能把观察交给客户 MySQL，并能安全地由用户更新。

本次核验将默认收敛为：MySQL 与 Probe 同机部署，客户已有 MySQL 可选接入；SQLite 只用于 Probe 本机有界的 checkpoint/recovery。诊断/RAG runtime 随 Probe 提供，模型权重作为独立签名 artifact，可在线选择或离线导入，默认不启用远程模型/Embedding。Client 离线不影响 Probe 业务；MySQL 不可用时 Probe 可以有限采样并暂存未提交 Observation envelope，但 Episode/诊断/outbox 的持久事务等 MySQL 恢复后再执行。journal 容量与 TTL 由容量测试定标。

## 2. 范围、证据等级与审计方法

本报告使用四类标记：

| 标记 | 含义 |
|---|---|
| **已确认** | owner 已明确的产品约束；可作为产品边界输入，但不代表已经有代码实现。 |
| **官方事实** | 竞品/标准的官方资料中可直接核对的行为。每项都给出来源链接。 |
| **设计推论** | 根据已确认边界和官方事实提出的取舍，必须由产品/架构评审接受后才能作为实现决定。 |
| **待决策** | 缺少产品承诺或部署条件，不能由研究者代替 owner 定义。 |

### 2.1 建模时的仓库快照（历史记录）

2026-12-25 的只读核验结果（owner 随后确认这是预期的 greenfield 起点）：

| 证据 | 结果 | 能说明什么 |
|---|---|---|
| 初始工作目录 | 无源码、无 Git 历史。 | 产品从零起步，不存在需要兼容的 Probing 旧实现。 |
| git ls-remote --heads https://github.com/ecakeman/probing.git | 未返回任何 branch refs。 | Git 协议没有给本次匿名读取提供可审阅分支。 |
| raw.githubusercontent.com 的 main/README.md | HTTP 404。 | main/README.md 不能读取；不能据此推断任何代码行为。 |
| GitHub repository 页面 | 独立只读核验观察到页面标记 “This repository is empty”。 | 支持“仓库当前为空”的判断。 |
| GitHub REST API | 未认证请求返回 403 rate-limit。 | 本次无法用 API 枚举仓库元数据；不是代码审查结果。 |

以上只描述建模起点，不是对当前仓库状态的声明。同名项目不作为本项目实现依据。

### 2.2 Alert 只读参考

Alert 是独立 Demo。可参考目标身份、不可用与真实故障的区别、证据来源、时间线和恢复经验；不继承其部署拓扑、源码、表结构、提示词、API、界面或迁移。技术试验不构成 Probing 的交付证据。

### 2.3 研究方法与限制

竞品事实优先取官方产品文档、官方项目文档与标准规范；另用官方 GitHub README/配置说明核对 Blackbox Exporter。主要来源在 2026-12-25–26 UTC 核验，具体版本和网页可能变化。报告没有克隆、运行或移植任何竞品代码；没有运行 Probing 测试，因为目标仓库无可运行代码。

## 3. 产品边界与用户任务

### 3.1 角色与责任

| 部件 | 建议职责 | 明确边界 |
|---|---|---|
| **Client**（工作电脑） | 提供连接器和 UI；展示运行状态、配置 Service/Target/Probe/通知策略、提交有类型/权限的管理操作并查看诊断报告；通过 SSH `-L`  连接 Probe。 | 不直接连接 MySQL、不拥有业务记录/索引、不负责调度或诊断；不把客户配置/Observation/报告发给厂商更新服务。Client 离线时 Probe 业务继续运行。 |
| **Probing Server/Agent**（客户服务器） | 常驻业务控制面：Provider 采样、配置激活、状态聚合、Episode、诊断任务、RAG、邮件发送、受限 Client API。 | 不执行自动修复或任意 shell/脚本，不接受厂商业务任务，不上传客户业务数据到厂商。 |
| **Customer MySQL**（客户控制范围） | 作为配置、Observation、Episode、诊断 Run、Artifact metadata、索引和通知 outbox 的业务权威。 | 具体安装/备份/升级责任需确定；SQLite 不能替代业务记录和索引。 |
| **Customer SMTP Relay**（客户配置） | 接收 Probe 代表客户发送给运维人员的故障/恢复/运行状态提醒邮件。 | 单向通知通道，不接收指令，不替代 Client API；SMTP 凭据和收件人信息留在客户控制范围。 |
| **Vendor Update Feed**（厂商） | 按需发布签名 update offer/manifest；它可给出独立静态包地址，包可由单纯 artifact hosting 提供或由客户离线导入。 | 不接收/保存客户配置、Service/Target、业务任务、邮件通知或诊断数据；不是业务 API、编排服务或客服控制面。 |

### 3.2 目标用户路径

第一条完整路径建议是：客户管理员在工作电脑安装 Client，在客户服务器手动安装签名的 Probe .deb；Client 核对主机指纹，完成配对后只使用受限 SSH 本地转发连接 Probe。管理员在 Client 中配置 Service、Target、检查策略、诊断/RAG 和邮件通知；Client 把经过验证的配置提交给 Probe。Probe 在本机激活配置，独立采样、聚合状态、建立 Episode、执行诊断并写入客户 MySQL；满足通知规则时，由 Probe 从客户 SMTP relay 给运维人员发一封提醒邮件。邮件只传递事件摘要、服务/目标、时间、Episode 标识和打开 Client 的指引；运维人员再启动 Client 查看完整时间线、观察、证据和诊断报告。Client 关机、睡眠或未连接时，Probe 的已激活配置和服务不受影响。

用户不应被要求先理解 Agent、Exporter、MCP、Topic、Vector DB 才能完成首次安装。产品流程需回答五个简单问题：在哪台主机安装、Probe 能看哪些目标、它需要什么权限、它现在是否有新鲜数据、数据保存在哪里。

## 4. 目标架构

~~~mermaid
flowchart LR
  T[客户服务 / 网络目标] -->|仅对获准 Target 做只读检查| P[Probing Agent<br/>客户服务器]
  C[Client / UI + Connector<br/>工作电脑] -->|受限 SSH 本地转发<br/>配置、操作、读取结果| P
  P -->|Observation、Episode、诊断、通知 outbox| DB[(Customer MySQL<br/>业务记录与索引权威)]
  P -->|仅发送已配置的通知邮件| M[Customer SMTP Relay]
  U[Vendor Update Feed<br/>签名 release metadata] -->|仅更新提示；包可外置| C
  C -->|用户确认后传递已验签更新包| P
~~~

**v1 边界：** 首装由客户管理员在 Probe 主机完成，首装授权与后续管理分开。无需厂商业务中转或反向隧道。SSH 断开只影响 Client 的可见性和操作。邮件由 Probe 发往客户指定 SMTP relay。

### 4.1 SSH 传输方案

**结论：v1 采用  Client 发起 SSH local forwarding（`-L`），而不是 `-R`。** Probe 在客户服务器本机只监听 loopback API；Client 建立 SSH 连接后，在工作电脑的 `127.0.0.1:local-port` 开一个仅本机可访问的转发口，并把请求经安全通道转到 Probe host 的 `127.0.0.1:probe-api-port`。`ssh -L` 的远端目标是从 SSH server 一侧访问，因此 Probe API 可保持不暴露公网。SSH 会话可以按需建立；不需要让 Client 作为 Probe 的业务运行依赖。

概念命令（端口与账号须按部署替换）：

~~~sh
ssh -N -T -L 127.0.0.1:18123:127.0.0.1:18122 probe-admin@probe-host
~~~

此时 Client 通过本机 `127.0.0.1:18123` 请求 Probe API；SSH server 只允许 `PermitOpen 127.0.0.1:18122`。产品 Client 应管理连接、host key pin 和退出清理，但不允许用户输入任意远端命令充当业务操作。

推荐链路：

~~~text
首装阶段：客户管理员在服务器本地验签、安装 .deb 并启动服务
          └─ Client 核对主机指纹并配对，使用专用转发身份与可撤销的 API 身份

Client 在线管理时：Client 127.0.0.1:local-port
          └─ SSH -L ──> 客户服务器 sshd ──> Probe 127.0.0.1:probe-api-port
             ├─ ReadHealth / ReadEpisodes / ReadReports(cursor)
             ├─ ValidateConfig / StageConfig / ActivateConfig(revision, hash)
             ├─ TestNotification / RetryDiagnosis(run_id, idempotency key)
             └─ StartProbeUpdate(signed release, explicit user confirmation)

Probe 独立运行：Scheduler → Providers → Observation/State/Episode/Diagnosis → MySQL
          └─ Notification Outbox → customer-configured SMTP relay
~~~

~~~mermaid
sequenceDiagram
  participant C as Client UI/connector
  participant S as Probe host sshd
  participant P as Probe API + runtime
  participant D as Customer MySQL
  participant M as Customer SMTP relay
  C->>S: SSH 握手、验证 pinned host key
  C->>S: 请求 -L 127.0.0.1:local-port -> 127.0.0.1:probe-api-port
  C->>P: 通过本地转发提交配置 revision / 查询状态
  P->>D: Probe 本机业务事务：保存 Observation/Episode/Diagnosis
  D-->>P: commit
  P-->>C: revision ACK / 页面查询结果
  Note over P,D: Client 断开后，Probe 仍按 ACTIVE revision 运行
  P->>D: 保存通知 outbox record
  P->>M: 通过客户配置的 TLS SMTP relay 发送邮件
  M-->>P: SMTP 接受/拒绝状态（不是收件人已读证明）
~~~

**SSH 账号与密钥约束：**

- 首次 enrollment 由客户管理员核对并 pin SSH server host-key fingerprint；不能静默接受未知 server key。重装/key rotation 要有重新配对路径。Probe API 身份与 SSH 用户凭据分开管理、可轮换和吊销。
- 使用专用 forwarding-only SSH account：sshd 限制该账号只可本地转发（`AllowTcpForwarding local`），`PermitOpen 127.0.0.1:probe-api-port` 限定 SSH server 一侧可达目的地。服务器另行禁止该账号执行 shell/远程命令和取得 PTY；authorized_keys 的 `restrict` 可关闭端口/agent/X11/user-rc/PTY 转发，再以 `port-forwarding,permitopen=...` 只重新开放所需 TCP 目标。由于 `restrict` 本身不等于禁止 shell，必须配置并实测 dedicated account 的命令限制与 `ssh -N -T` 兼容性。
- Client 的本地转发口绑定 `127.0.0.1`，不要用 `-g` 或通配地址暴露给局域网。即使 SSH 隧道已加密，Probe API 仍应验证配对身份、权限、Target allowlist、ConfigRevision、deadline、幂等键和 payload 大小。
- v1 的 Probe API 只监听回环地址。若后续增加 LAN 直连，需另行定义 TLS、认证、撤销和审计。

**网络方向：** Client → Probe host 的 SSH 入口 → 回环 API。必须已有路由和受限转发授权，隧道不能创造路由。

| 部署情形 | SSH 是否适合 | 需要明确的条件 |
|---|---|---|
| Client 能 SSH 到 Probe host | 适合。Client 按需建立 `-L`，访问 Probe loopback API；连接发起方向与查询方向一致。 | sshd 允许受限 local forwarding；限制 `PermitOpen` 到 Probe API。 |
| 有 LAN/VPN 路由但 SSH 被策略阻断 | v1 无法建立管理连接。 | 由管理员按需放行 SSH；不降级到直连 API，不影响 Probe 独立运行。 |
| Client/Probe 位于 NAT 后 | 若 Client 能 SSH 到 Probe host，`-L` 可复用该出站连接；否则需客户 VPN/路由。 | 不开放 Client 入站端口；仍须 pin host key。NAT 不是穿透技术。 |
| Client 关闭、睡眠或网络断开 | Probe 按本地 ACTIVE 配置继续采样、更新状态/Episode、执行诊断和发送邮件。 | Client 重新连接后经 Probe API 读取 MySQL 权威状态；Client offline 不能暂停业务。 |
| Probe 到客户 MySQL 不可达 | Probe 可按配置继续有限采样；业务事务不能确认成功，运行进入 DB_DEGRADED。 | 只把未提交 Observation envelope/游标放入有界 recovery journal；直到 MySQL 恢复，不宣称 Episode/诊断/outbox transaction 已提交，也不因未落库事件发送 email。超容量时显式记 gap。 |
| 一台 Probe 多位 Client 操作员 | 每位操作员有可撤销的身份与 API 权限；多数只读，配置写入有角色与审计。 | 多操作员并发写配置要用 revision/optimistic concurrency；不需要 leader tunnel。 |

**SSH 能解决与不能解决的事：** `-L` 能把 Client 发起的管理/查询请求安全送到 Probe loopback API，并避免向 Client 开入站端口；它不创建网络路由、不替代 VPN，也不保证 MySQL/Probe 高可用。SSH 断线不会停止 Probe，但 Client 暂时不能查看或更改配置。后续签名包通过受限转发中的固定更新 API 传输，不授予 SFTP 或 shell 权限；Probe 安装器/更新器仍须独立验签、校验 hash/大小/兼容性，并要求用户确认。

**F-04：** v1 仅支持现有 SSH 访问条件下的 Client 发起 `-L`；直连 HTTPS/mTLS 仅属后续选项。API 与 transport 解耦，但业务服务端永远是 Probe。验证首发 OpenSSH 的 `AllowTcpForwarding local`、`PermitOpen` 和受限 key 行为；不要将持续运行的 tunnel 作为 Probe 的可用性条件。

### 4.2 Probing 进程内部

首版建议单个可安装服务进程，内含以下模块，模块之间使用本地类型接口而不是网络微服务：

1. **Config Manager**：解析、验证、对比配置 revision；拒绝未知 Provider/字段、超预算配置和越权 Target；只激活已验证 revision，保留 last-known-good。Client 是配置编辑入口，Probe 才是执行与激活权威。
2. **Scheduler**：以 Target 为调度单位，支持 jitter、截止时间、每类 Provider 并发限制、退避和公平调度；单一慢 Provider 不应冻结其他类型。
3. **Provider Registry**：只装载随签名版本发布的、明确 allowlist 的 Provider；配置能启用已有能力，但网络输入不得下载新插件或脚本。
4. **Result Normalizer**：统一时间、目标/配置身份、结果分类、有限证据、错误类别和结果摘要；输出稳定版本化的数据结构。
5. **State/Episode Manager**：根据连续有效 Observation 和客户策略，负责 HEALTHY/UNHEALTHY/STALE/UNAVAILABLE 转换、去重/合并 Episode 与恢复条件。
6. **诊断与知识**：按 §4.4 冻结输入并生成有来源的报告；RAG 与归档分开配置。禁止任意命令和自动修复。
7. **MySQL Repository + Recovery Adapter**：事务写入 Observation、状态、Episode、DiagnosisRun、知识索引 metadata 和通知 outbox；稳定 ID、sequence、revision 与受限恢复 journal 支持恢复。
8. **Notification Dispatcher**：从 outbox 读取已提交通知，按客户 TLS SMTP 配置投递并记录 attempt/relay response；测试邮件走同一条路径。
9. **Probe Self-Monitoring + Client API**：报告版本、能力、active revision、最近成功观察、诊断状态、SMTP/DB/API 健康和队列水位；对 Client 提供受鉴权的 typed operations。

“小而灵活”的插件方案先采用**编译期内置 Provider + 运行时声明能力**。如果将来 Provider 数量足以要求独立发布，再基于 threat model 评估插件隔离；首版不设计任意 native plugin ABI。

### 4.3 两种执行，不混成一种状态

- **Scheduled Check** 回答某 Target 在计划时间的可观测状态。它按周期策略运行并产出 Observation。
- **Evidence Request** 是 Probe 诊断运行时基于某个 Episode 对指定 Target 的窄范围补充取证请求。请求必须带已授权 Target、Provider operation、Run/Generation、期限与预算。它不是任意远程命令，也不要求 Client 在线批准每次业务运行；新的 Provider operation 必须事先在已激活策略的 allowlist 内。

两种执行都由 Probe 内的 scheduler/diagnosis runtime 发起，可以复用同一个只读 Provider，但有不同的触发者、期限、记录和重试策略。Client 负责提交配置和用户明确的管理操作，不是探测/诊断执行引擎。Agent/模型只能从 Probe 内策略允许的 operation 集合中请求取证。

### 4.4 主诊断、知识检索与归档（F-09、F-10）

Probe 把 Episode、代次、输入范围和观测引用固定为一次诊断输入。**LangGraph 编排主诊断 Agent**：先看现场，按需请求知识证据，最后给出事实、假设、未知项、核查建议和来源。主报告在 Probe 侧落库；知识片段不是现场事实。故障恢复/关闭后的案例归档与主报告保存分开。

| 可选流程 | 生效条件（两个条件都满足） | 正常路径 | 跳过时必须观察到 |
|---|---|---|---|
| 知识 RAG | RAG 开关开，且已配置该流程所需的专项模型 | LlamaIndex 处理授权文档导入、解析、切片、索引、重建、召回和引用映射。主诊断只接收本服务获准的片段、文档版本和原文位置。 | 不安排导入、建库、重建、查询或模型调用，不退到隐式关键词检索。 |
| 故障归档 | 归档开关开，且已配置归档专项模型 | 对已关闭故障的已保存证据整理可回查的案例，同一故障同一代不得重复归档。 | 不创建归档任务，不生成案例或归档索引，原始 Episode 和诊断报告保留。 |

建议两开关默认关，配置各自独立，均不借用主模型；未选定专项模型的具体型号。区分关闭、缺配置、运行失败、正常无命中。扩展失效不阻塞主诊断、持久化和邮件。开关或授权改变时，重试与恢复也必须重新检查当前权限；不得把缺配置当成允许出站。重建需验证版本和权限后再切换，失败保留上一个可用知识版本。历史重放保持原输入和来源。仅在授权和版本仍有效时复用检索结果。

## 5. 领域和接口合同

这些是实现前应先固定的概念，不要求一概照着名字建表。

| 概念 | 最小信息 | 所有权/不变量 |
|---|---|---|
| ProbeInstallation | probe_id、OS/arch、Probe 版本、协议版本、capability digest、证书指纹、last_seen、status | 客户在 Client 配对；Probe 本身负责身份与运行时自检。网络正文中的自报 ID 不能代替证书身份；撤销后拒绝新操作。 |
| Target | 稳定 target_id、Service 归属、Provider/type、目标 selector、允许网络范围、timeout/interval、凭据引用、证据字节预算 | 客户通过 Client 配置，Probe 验证并按已激活 revision 执行；每次使用都按 allowlist 授权，不接受请求临时扩大范围。P1-E 的 HTTPS 仍固定连接 127.0.0.1，信任根来自 Probe 主机而非候选输入。 |
| ConfigRevision | revision、规范化配置 hash、Probe capability 版本、创建/激活时间 | Client 提交；Probe validate/stage/activate 并 ACK 同 revision/hash。MySQL 保存审计记录，Probe 保存可恢复的 active/last-known-good state；旧 revision 不覆盖新 revision。 |
| Observation | observation_id、probe_id、单调 sequence、target_id、revision、planned/observed time、status、metric/evidence 摘要、error class | MySQL 是业务权威；不可变或通过新事件修正。重复写入幂等，乱序不得倒退状态，缺号可见。 |
| ProbeStatus | lifecycle 状态、last contact、last successful check、active revision、resource/queue counters | 与业务 Target 健康分开。Probe 的 OFFLINE 绝不等于目标 UNHEALTHY。 |
| Episode / DiagnosisRun | episode_id、state/reason、source observations、generation/input hash、run_id、report/source refs、start/end/status | Probe 创建、更新和持久化；Client 只展示与提交有权限的人工操作。Observation/Run/Episode 状态彼此分明，MySQL 为业务权威。 |
| EvidenceRequest | request/task id、generation、input version、target refs、operation allowlist、deadline、timeout、max bytes | Probe 的 DiagnosisRun 产生并执行一项只读有限查询；带稳定幂等键；不要求 Client 在线。 |
| NotificationPolicy / Outbox | 事件类型、收件人组、抑制窗口、模板版本、dedupe key、payload摘要、attempts、next_attempt、relay result | Client 编写策略；Probe validate/activate 并生成 outbox。SMTP 只出站发信；同事件策略只产生一个逻辑通知，但模糊 SMTP timeout 仍可能造成投递重复。 |
| UpdateOffer/Operation | release id、版本、兼容范围、签名状态、用户确认、progress/rollback 状态 | 完全独立于 ConfigRevision、Observation 和 DiagnosisRun；收到 update offer 不产生 Probe 的业务任务。 |

### 5.1 结果语义

建议业务层只把一次有效的、按规则完成的检查分类为 HEALTHY 或 UNHEALTHY。另外至少区分：

- **UNAVAILABLE**：Probe/Provider/数据库/到 Target 的网络或目标授权/超时造成本次无法确定；HTTPS 的证书链、IP 身份、握手或正常 TLS close 失败也归此类；保留前一权威状态并标出采样缺失。Client API 登录失败单独显示为控制面 `AUTH_FAILED`，不参与 Target health。
- **STALE**：最近一次 Observation 超过目标策略的新鲜度阈值；是数据新鲜度，不是假造一次探测失败。
- **SKIPPED**：按策略、维护窗口、能力不匹配或预算保护未运行；带清晰原因。

Probe 根据连续有效观察执行 fail/recovery 阈值和 Episode 状态机；Client 仅呈现该权威状态。Probe 不把超时、配置错误、数据库不可达、证书撤销或自身崩溃混成目标失败。UI 显示“未知/过期”时同时给出最后成功时间和最后尝试原因。

### 5.2 请求、ACK 和重试

- Probe 维护单调 sequence，并由 MySQL 唯一约束/transaction 记录提交；Client 用游标分页读取用于 UI 显示，不参与 Observation 的业务提交和 ACK。
- MySQL 以 (probe_id, sequence) 或稳定 observation ID 做唯一约束；同 ID 同内容是幂等重放，同 ID 不同内容是协议冲突并进入审计日志。
- 业务状态、Episode、DiagnosisRun 和 notification outbox 在 Probe 与 MySQL 的明确事务边界内写入；不存在“先由 Client 生成业务状态”的交接。Probe 重启用 MySQL + 有限 recovery journal 恢复活动 revision、scheduler cursor 和未完成的 delivery attempt。
- 对不可用网络使用有上限的 exponential backoff + jitter；超限后报告 backlog/drop/oldest age。重试不能无限并发，不能对 Target 或 Client 写入无限重放。
- 配置变更时，每个结果都带产生它的 revision；迟到的旧 revision 结果可归档但不得覆盖新 revision 的当前状态。
- SMTP outbox 以 `event_id + policy_revision + recipient_group` 或等价稳定 key 去重；每封信记录有限次退避重试、最后 SMTP response 和下一次 retry。SMTP 无通用事务幂等键，因此故障窗口可能出现重复邮件，界面要如实显示“relay 已接受/失败/结果未知”，不能表述为收件人必然收到。

## 6. 配置、部署和存储

### 6.1 版本化配置

Client 是配置表单与传输入口；Probe 是配置验证、保存和激活权威。配置用明确字段表达 Provider、Target、频率、deadline、允许网段、阈值/采样参与规则及结果预算；密码、Token、私钥用 secret reference，而不是普通 YAML 正文。

推荐配置状态：DRAFT（Client 本地编辑态）→ VALIDATED → STAGED → ACTIVE，错误路径为 REJECTED 或 ROLLBACK_TO_LAST_GOOD。激活前 Probe 回显将运行的 capability 与配置 hash；Probe 对成功激活 revision 做 MySQL audit，Client 只显示 ACK。热更新不能造成新旧 schedule 同时无界执行。

从 UI/CLI 角度，Client 应展示“本次变更会启用/停止什么检查、探测频率、超时和所需权限”。配置为可导出非秘密 JSON/YAML，方便审核和备份；同时提供 Probe 端 dry-run/validate，不以 latest 式远端脚本自动改变客户探测配置。

### 6.2 MySQL 与 SQLite 的严格边界

**已确认：** MySQL 保存业务记录和索引；SQLite 只用于 checkpoint/recovery。

Probe 是采样、持久化和恢复的发起方；Client 是否在线不应改变记录合同。默认写客户 MySQL。MySQL 暂时不可达时，Probe 使用有界的 SQLite checkpoint/recovery journal 保存未提交 envelope 和必要游标；journal 不支持业务查询或索引，写入 MySQL 成功后清理。

| 选项 | 持久内容 | 优点 | 代价/需要的决定 |
|---|---|---|---|
| 正常运行：Customer MySQL | Probe 直接写 Observation、状态、Episode、诊断、RAG metadata、配置审计与通知 outbox；MySQL 是业务权威。 | Client 是否关闭不影响 24×7 业务运行。 | 必须确认 MySQL 的安装/连接/备份/恢复与凭据责任。 |
| MySQL 暂时不可达：受限恢复 journal | Probe 将未提交且有上限的 recovery envelope/游标写进 SQLite；MySQL 恢复后重放并清理。 | Probe/主机重启后仍可补交，符合“SQLite 只用于 checkpoint/recovery”。 | 需确定最大字节/TTL、加密、磁盘满策略及超过边界后的 gap；SQLite 不能变成业务查询库或替代 MySQL。 |
| MySQL 暂时不可达：仅内存短暂队列 | 不可写入的结果只在 RAM 保留。 | 简单，避免写本地 payload。 | Probe 重启会丢失；必须明确显示缺号和诊断/邮件延迟。可作为 journal 满后的最后降级，而不能假称无损。 |

**推荐意见：** Probe 直接写 MySQL；Client 经 Probe API 读取 MySQL 权威状态，永不直连数据库。首版让 MySQL 与 Probe 默认同机，以免普通部署额外要求跨主机防火墙、路由和 TLS；客户已有外部 MySQL 可以选择接入，但客户须负责可达性、凭据和备份。Probe `.deb` 不捆绑或私自升级数据库引擎。Client 断线不是业务数据故障。MySQL 断线时 Probe 继续有限采样并将尚未提交的最小 envelope/游标放入本机、单写者、受限 recovery journal；由于 Episode/诊断/outbox 都需要持久化事务，MySQL 不可用期间不报告未提交状态为 durable，SMTP 通知等事务恢复后再发送。journal 满或超过 TTL 后暴露 gap，禁止无限占盘。SQLite WAL 不应放在让 Client/多主机直接访问的网络文件系统上；其用法留在 Probe 本机恢复边界内。

MySQL 首版默认与 Probe 同机，客户已有实例作为可选连接模式；无论哪种模式，都必须评估备份恢复、版本迁移、Probe 专用最小权限 DB account、凭据保存和离线安装。Probe `.deb` 不携带或私自升级数据库引擎；若安装器提供本机 MySQL，必须单独定义安装、升级、备份和恢复责任。DB 连接参数可由 Client 交互式配置，但连接与业务数据只在客户边界，厂商更新服务看不到。

### 6.3 Client 关闭与 24×7 运行

**已确认的产品合同：** Probe 是客户服务器上的常驻业务服务。Client 关闭、睡眠、卸载或网络断开时，Probe 仍按 ACTIVE config 执行 Scheduled Check、状态聚合、Episode、主诊断和满足条件的可选流程、MySQL 写入和 SMTP 通知。Client 连接只用于配置、管理和查看。它恢复连接后从 Probe/MySQL 读取当前状态与游标，不负责“补跑”业务。

如果客户服务器上的 Probe 进程停止，以上运行当然停止；本机 service manager 应重启它并让 Probe 自检恢复。MySQL 停机属于另一条依赖故障：由 recovery journal 按限额保存未提交检查结果，权威业务事务/outbox 恢复后重放。UI 必须将 `PROBE_DOWN`、`DB_DEGRADED`、`SMTP_UNAVAILABLE` 与 Target 故障分开显示。

Client 与 Probe 通信有三种状态：`CONNECTED`、`DISCONNECTED`、`AUTH_FAILED`。这些描述控制面访问，不可作为 Target/Probe runtime health 的替代。

### 6.4 Probe 发邮件与通知合同

**产品合同：** Probe 通过客户管理员配置的 SMTP relay 给运维人员发送提醒邮件。SMTP 是**单向出站通知**：邮件用于提醒和附带必要摘要，不是接收配置或业务指令的入口；运维人员需要打开 Client 查看完整信息。

1. 用户在 Client 的通知设置中配置 relay host/port、TLS 模式、认证方式、sender、运维人员收件人/组、事件触发器、抑制窗口、敏感字段策略和 Client 打开方式；Client 经已鉴权 Probe API 提交为版本化 `NotificationPolicy`。
2. SMTP 用户名/密码或 token 通过加密的 secret-setting 接口传输，在 Probe host 的 OS secret store 或客户批准的 secret manager 中存储；MySQL 只保存不可逆 secret reference/版本。严禁把凭据放进导出 YAML、普通 DB 字段、日志、诊断报告或 mail body。
3. Probe 验证配置、证书链/TLS、recipient 格式与允许的发信范围，然后以当前 policy revision 激活；用户可要求 Probe 发一封明确标记的 test email。
4. Probe 检测事件后先在 MySQL transaction 中创建唯一逻辑通知和 outbox row；dispatcher 以有界并发读取、发送，并记录 attempt、时间、SMTP response code、relay message id（若有）、retry-after 和下次时间。
5. 临时连接/4xx 失败按指数退避+随机抖动有限重试；永久配置/认证/5xx 失败进入 `NEEDS_ATTENTION`，停止无意义重试并提示用户。SMTP 不可用不能回滚 Episode 或改变 Target 结果。
6. 相同 `event_id + policy_revision + recipient_group` 在抑制窗口内只生成一个逻辑邮件。网络断开可能发生在 relay 已接受、Probe 未记录响应的窗口，因此 SMTP 协议下不能承诺 exactly-once；应用层去重减少重复，未决/重试状态必须可见。
7. 邮件正文默认只含实例别名、Service/Target 标签、Episode ID、状态、时间、简短脱敏摘要和打开 Client 的指引。若 Client 支持受控 deep link，可包含指向具体 Episode 的本地/客户侧地址；该地址不是公网厂商链接，也不应把业务数据上传到厂商。Observation 原始 body、凭据、RAG chunks、内部报告全文默认不邮件发送。

**运维人员的实际使用路径：** `Probe 检查 → Episode/诊断落库 → Probe 生成通知 outbox → 客户 SMTP relay 发给运维人员 → 运维人员打开 Client → Client 通过 受限 SSH -L 读取该 Episode 的完整证据`。邮件不是诊断控制台，也不接收回复指令；即使 Client 当时未运行，提醒仍应可发送，运维人员稍后连接时看到 MySQL 中的权威记录。若 Client 连接失败，邮件不得伪装成完整报告，只显示“提醒已发出，详细信息需连接 Probe”。

SMTP relay 对 DATA 返回成功只代表该 SMTP server 接受责任并将尝试投递/转交，不证明目标邮箱已收件、进入收件箱或被用户阅读（[R25]）。UI 用“relay accepted/拒绝/结果未知”而不是“已送达”。Relay 所需 DNS、出站端口、TLS 证书和发件域名策略应列入安装检查；厂商服务不转发这些邮件。

## 7. 安全、隐私与运维合同

### 7.1 威胁和控制

| 威胁 | 必须考虑的控制 |
|---|---|
| 未授权 Client/Probe 冒充或越权 | 一次性短时 enrollment code、Probe/API identity 绑定、Client 用户角色、轮换/吊销和失败审计。网络声明的 probe_id 不作为认证。 |
| SSH 转发被滥用 | 只允许到固定回环 API 的转发；禁止 shell/PTY；API 单独授权、限流并审计。 |
| 网络中间人/重放/乱序 | TLS + 双向身份或等效机制；request id、sequence、revision/hash、deadline；持久幂等键；拒绝旧 revision 或越权 Target。 |
| Probing 被当成 SSRF/扫描器 | 不开放任意 URL/target 的 probe endpoint；请求必须引用已批准 Target。DNS 结果、连接 IP、HTTP redirect 每跳重新校验；限制端口/网段/跳数/响应大小；凭据不跨 origin 转发。 |
| Provider 读取过多或执行危险动作 | v1 只提供编译期 allowlist 的只读操作；无 shell/exec/修复/任意 namespace 或 Docker API 路径。Docker socket、Kubernetes RBAC、ICMP raw socket 等权限单独启用并显示。 |
| 超时/大响应消耗主机资源 | 每目标 deadline、每 Provider 并发和总预算、最大 body/log/event 数、CPU/RAM 水位、队列字节限制和明确 drop counter。 |
| 凭据/敏感内容进入配置和日志 | Secret reference 存 OS secret store 或客户安全密钥服务；结果和日志字段白名单、Header/Token 脱敏；禁止将请求正文/响应全文默认写入 Observation。 |
| SMTP 凭据泄露、邮件滥发或敏感信息外发 | SMTP secret 在 Probe host 的 secret store；TLS/recipient allowlist/速率与配额/抑制窗口；模板字段最小化与脱敏；test email 需显式触发；发送审计无正文/凭据。 |
| 更新服务或镜像被攻破 | 签名元数据、hash/size、密钥分权/轮换、过期/回滚防护、可撤回版本、下载后本地验签；Feed 不向 Probe 下业务命令。 |
| Client 断线、DB 不可达或 SMTP 失败被误判为目标故障 | 独立 Client connection、Probe、DB、SMTP health；记录 sequence/freshness；分别显示 DISCONNECTED/DEGRADED/UNAVAILABLE，不改写 Target 健康状态。 |

HTTP/TLS 证书验证默认开启。P1-E 的固定回环 HTTPS 在受支持的 Ubuntu Probe 上加载 OpenSSL 编译的系统 CA 文件/目录并验证 127.0.0.1 IP 身份；不采用进程 `SSL_CERT_FILE`、`SSL_CERT_DIR` 覆盖，候选也不能更换信任根或关闭校验。该 Provider 的连接、握手、请求、响应读取和正常 TLS close 共用目标总时限，期限耗尽记 UNAVAILABLE 并保留最近有效状态。跳过验证若作为兼容能力存在，应为显式、审计、限 Target 的例外，不能成为默认值。私有 IP 作为用户的内部监控目标本来可能合法，因此不应简单拒绝所有 private CIDR；正确的边界是已批准 Target、确切 egress scope、解析/重定向的逐跳验证和敏感基础设施显式授权。

### 7.2 最小权限运行

Probe 以专用非特权 OS 用户运行。基础网络探测不要求 Docker socket 或 Kubernetes cluster-admin。Docker/Kubernetes Provider 按最小 API 集合申请独立权限；启用前提示权限范围，禁用后撤销访问。每条结果保留 provider_id、target_id、config revision、请求/观察时间、耗时、错误类别和证据摘要，方便客户追溯“谁在什么权限下看到了什么”。

### 7.3 产品出站清单

v1 的 Probe 仅访问已授权的客户目标和客户依赖（MySQL、SMTP、本地模型等）；不直接联系厂商。只有 Client 拉取静态 HTTPS feed 和安装包，在本机判断适用性。公开请求目的域、触发条件、可能暴露的 IP、时间、下载路径和日志保留方式。不回传业务记录、故障报告、更新状态或自动遥测。

诊断 Agent 的知识 RAG 属于 Probe 运行面，因为诊断必须在 Client 离线时继续。知识源、索引和报告保存在客户 MySQL/客户授权存储；本地模型与 embeddings 是首选评估方向。远程模型/Embedding 出站默认禁止，除非客户明确配置并批准其数据范围、供应方、保留与合同条件。厂商更新服务不接收提示词、知识片段或诊断报告。

## 8. 更新流程：业务任务和软件发布完全隔离

**v1 实施依据：** [更新发布方案](PROBING_UPDATE_RELEASE_AND_ROLLOUT.md) §4–10。Client 对静态 feed 做本地筛选和 TUF 验签，用户一次确认，先更新 Probe，健康通过并清理暂存旧包后再更新 Client。

<details>
<summary>历史论证（2026-12-25）：非 v1 需求，禁止据此派工。含已放弃的 SSE 优先、双槽及直连方案。</summary>

### 8.1 发布端与 offer

Vendor 侧只提供按需发布的签名 update offer/manifest，不承接业务运行；如需在线下载，artifact 可放在独立静态存储/CDN，也可由客户离线导入。Feed 只回答“给哪个平台/版本一个可验证的新版本提示”，不负责客户业务配置和任务。Release 对象建议至少包含：

product、release_id、channel、各组件版本、platform、arch、package_type、artifact_uri、size、sha256、client_protocol_range、probe_protocol_range、minimum_data_schema、published_at、expires_at、withdrawn/revoked、release_notes。manifest 的 canonical payload 由 release key 签名；key_id 和签名值放在签名 envelope/sidecar 中，避免把签名自身算进被签名内容。Client 与 Probe 包是不同 component artifact，允许两边 OS/arch 不同：Client 先报自己的平台，Probe 再由已认证 Probe API 报告其平台/架构，Client 只选择各自匹配的包。

使用不可变 release metadata 与签名包；不要让普通在线 web 服务器持有唯一根签名密钥。TUF 可作为威胁模型参考：角色分权、阈值签名、元数据版本/过期时间、包 hash/size 和防 rollback/freeze；它不规定安装器或 Probe 的停机流程。即使 Feed/CDN 完全不可用，Probe 的已安装业务仍继续运行。

### 8.1.1 服务端推送、轮询与 manifest 的意思

服务端可以主动把“有新更新”这条消息送到 Client，但通常不能由服务器任意新建一个到员工电脑的 TCP 连接。工作电脑多在 NAT、防火墙或睡眠设备后，没有固定公网地址和监听端口；直接入站还要求客户开防火墙/端口映射、运行一个长期暴露的受认证服务，并处理密钥、升级和滥用风险。对桌面客户端，这通常是更难运营的路径。

可选连接方式：

| 方式 | 谁先连 | 服务端怎样通知 | 特点 |
|---|---|---|---|
| 定时轮询 | Client 定时 HTTPS GET | 响应中返回新 offer 或无更新 | 最容易实现和排错；用户不在线时不要求连接；通知延迟大致由轮询间隔决定。适合首版，也可以提供“立即检查”。 |
| 长轮询 | Client 发起请求后服务端暂不结束响应 | 有更新时立即返回，或超时后返回空并由 Client 重连 | 比固定短周期轮询少空请求，协议仍简单；连接会受代理超时影响，需重连与退避。 |
| SSE | Client 发起 HTTPS stream 并保持连接 | 服务端沿现存连接发单向 UPDATE_AVAILABLE 事件 | 很适合“服务端单向推更新提示”；断线自动重连、可以带 event cursor；客户端仍通过普通 GET 读取签名 manifest。 |
| WebSocket | Client 先握手建立 HTTPS 升级的长连接 | 双向消息 | 若要双向即时进度/操作控制可以用；只发更新提示时比 SSE 多一套状态和权限面。 |
| 服务器直接入站到 Client | 服务端新建到用户电脑的 TCP 连接 | 直接 RPC/推送 | 只有 Client 有客户批准的可路由地址、端口、有效证书且进程在线时可行；NAT/动态 IP/防火墙/睡眠会使它不可达。不是普通办公电脑的默认方案。 |

建议的语义是：Client 启动后主动建立 SSE 并定期做 HTTPS reconcile；服务端有发布时，沿现有 SSE 连接发 UPDATE_AVAILABLE(manifest_id)。Client 收到提示后再 GET 完整 manifest、验证签名和兼容性，验证成功才展示更新按钮。用户点击前，任何推送都不能下载后自动安装；推送消息不是可执行命令。SSE 需要心跳、断线重连、指数退避和 event cursor；重连后 Client 仍要 reconcile feed，不能只依赖游标补消息。Client 离线期间推送到不了它，但最新 manifest 保存在 feed，Client 下次启动/重连时仍会读到。若要只通知特定安装，Client 需要向更新服务注册随机 installation ID、平台、版本、channel 和 last-seen；更新服务不需要客户业务数据。

**Manifest（清单）**是机器可读、经过发布签名的“这一版包含什么、谁能安装、去哪里取包、如何验证、能否与现有组件/数据库一起运行”的说明文件。它不是 Client 或 Probe 的软件包，也不是让系统执行的脚本。可以把它理解成更新包的目录卡和验货规则：Client 根据它决定是否显示按钮、下载哪些包，并在下载后核对 hash。简单示意如下（实际会按目标平台拆成多个 artifact，并对整个规范化对象签名）：

~~~yaml
schema_version: 1
product: probing
release_id: probing-stable-2026.12.25.1
channel: stable
published_at: 2026-12-25T12:00:00Z
expires_at: 2027-01-25T12:00:00Z
components:
  client:
    version: 1.4.0
    platform: windows
    arch: x64
    artifact_url: https://updates.example.invalid/artifacts/client-1.4.0-win-x64.pkg
    size: 12345678
    sha256: <64-hex-digest>
    min_current_version: 1.0.0
  probe:
    version: 1.4.0
    platform: linux
    arch: amd64
    artifact_url: https://updates.example.invalid/artifacts/probe-1.4.0-linux-amd64.pkg
    size: 23456789
    sha256: <64-hex-digest>
    min_current_version: 1.0.0
compatibility:
  client_protocol: ">=3.0 <4.0"
  probe_protocol: ">=3.0 <4.0"
  data_schema: ">=5 <7"
withdrawn: false
~~~

这里的 signature 不直接写进自己正在签名的 YAML 字节里；真实传输应是上述 canonical manifest 加 detached signature 或标准签名 envelope，附 key_id 指明验证密钥。包本身还要做包格式检查和大小限制。artifact_url 可指向静态 CDN，但 Client/Probe 不能只因 URL 来自清单就信任包，仍须验 manifest 签名、包 hash、版本和兼容范围。

### 8.2 用户侧提示与 Probe 更新

1. Client 启动后建立 SSE 更新连接，并低频读取更新 feed 做状态校准；校验签名、platform、channel、兼容性、到期/撤回状态和已知版本后，才显示“有更新”。若部署环境不支持长连接，可退回定时或手动读取 feed。
2. 用户点击更新并确认范围。没有有效 offer 时，不显示可误点的更新操作；纯“更新提示”不能自动安装。
3. Client 下载到临时路径，校验大小/hash/signature，再在 Probe 上创建 UpdateOperation。Client 自身更新与 Probe 更新分别记录状态。
4. 用户确认后，Probe 本地停止启动新的 check/diagnosis run，并等待已在执行的 provider 调用和诊断 run 完成或到达 deadline；已完成事务、未完成 task/run identity 与通知 outbox 保持在 MySQL。单 Probe 情况诚实报告维护窗口与采样空档。
5. Client 经 `-L`/LAN API 上传签名 artifact，Probe 自己再次校验签名、协议兼容和 digest；确认后 staging、安装、重启、health check，失败则恢复上一个可运行版本。
6. 成功后 Probe 以相同 instance identity 启动，恢复同一 MySQL schema/config revision、运行游标和 outbox；Client 重新查询版本/能力/状态。业务任务和 Episode 不因更新创建新的 ID 或被当成已完成。

更新状态另设：OFFERED → VALIDATED → USER_ACCEPTED → DOWNLOADING → VERIFIED → WAITING_FOR_DRAIN → INSTALLING → RESTARTING → HEALTH_CHECK → SUCCEEDED；失败可进入 FAILED_RETRYABLE 或 ROLLED_BACK。这些状态与 Episode/DiagnosisRun 等业务生命周期绝不共用表或队列。

### 8.3 具体实现：一个签名清单、两个安装包、两个 updater

这里的“服务端把更新传给 Client”应理解为**服务端发布签名的更新 offer，Client 主动取回并在用户确认后执行**。更新服务不直接向运行中的 Client 注入代码，也不把安装命令混进业务 API。这样即使网络中间人或静态包 CDN 被替换，Client/Probe 仍会拒绝未签名或不兼容的包。

**发布端：**

1. 发布流水线分别构建 Client 和 Probe，生成带平台/架构的包，例如 `client-windows-x64`、`client-linux-x64`、`probe-linux-amd64`。第一版可以只发布完整包，不做差分包。
2. 为每个组件计算 `sha256` 和大小，生成不可变 manifest。manifest 至少列出 `release_id`、组件版本、平台/架构、artifact 地址、hash/size、最低支持版本、Client/Probe protocol range、所需 schema 能力和过期时间。
3. 用离线保存的 release key 签名 manifest；在线更新服务只托管签名清单和静态包，不能持有唯一根私钥。Client 内置或安全轮换的公钥用于验签。
4. 推荐 Client 通过 SSE 主动建立 HTTPS 长连接，服务端沿该连接即时发送 UPDATE_AVAILABLE(manifest_id)；Client 另外低频轮询 HTTPS feed 做断线补偿。第一阶段如果不需要即时提示，可先只用定时轮询。推送消息只负责唤醒，Client 必须重新下载并验证完整 manifest；推送本身不能触发安装。

**Client 端：**

1. Update checker 读取当前 Client/Probe 版本、平台、架构、已启用 channel 和本地 schema 能力，验证 manifest 签名、有效期、撤回标记、hash/size、兼容范围和防降级规则。无有效 offer 时不显示更新按钮。
2. 用户点击更新后，Client 创建持久化 `UpdateOperation`，把 Client 包和 Probe 包下载到 staging 目录；每次下载完成都再次核对大小、hash 和签名。下载中断时支持 Range 续传，重启后根据 journal 恢复或清理临时包。
3. 默认先更新 Probe，再更新 Client。这样当前 Client 在 Probe 重启期间仍能显示进度和处理回滚；manifest 必须保证旧 Client 能完成新 Probe 的更新握手。若协议不兼容，必须随包提供独立的 update-orchestrator，不能依赖即将被替换的 UI。

**Probe 更新：**

1. Client 通过现有 SSH `-L` 或 LAN/VPN API 向 Probe 提交 `PrepareUpdate(operation_id, release_id, digest)`；Probe 重新校验 manifest、artifact、协议和签名，不能信任 Client 传来的版本字段。
2. Probe 将自己的状态改为 `DRAINING`，停止创建新的 Scheduled Check、EvidenceRequest 和 DiagnosisRun；已在执行的只读操作在 deadline 内完成或进入可恢复 checkpoint。已有 Observation、Episode、DiagnosisRun、task/generation 和 notification outbox 已经落到 MySQL 的内容保持不变。
3. 一个独立的 `probe-updater` 或受限 OS service helper 接管安装。运行中的 Probe 进程不能可靠地覆盖自己的二进制，因此 updater 必须在 Probe 进程外运行，并只拥有替换 Probe 包、启动服务和读取健康结果所需的权限。
4. updater 把新包放进 inactive slot/版本目录，执行签名、hash、空间、配置和 DB schema preflight，然后以原子方式切换版本并重启 Probe。数据库迁移必须遵守可回滚或向后兼容合同；不可逆迁移不能假称可以自动回滚。
5. Probe 重新启动后检查进程 liveness、API 握手、MySQL 可达性、schema 能力、active config hash、scheduler 是否只启动一次、未发送 outbox 是否仍在队列，以及 SMTP 配置是否仍可读取。全部通过后报告 `READY`；失败则切回旧 slot，保留错误码和旧版本运行。

**Client 自更新：**

运行中的 Client 不能安全地覆盖自己的可执行文件。Client 把 staging 包和 `UpdateOperation` 交给独立的 `client-updater`/bootstrapper，然后退出；updater 再次验签和核对 hash，采用 A/B slot 或旧目录备份原子切换，启动新 Client 并等待本地 health check。新 Client 启动后读取 journal，向 Probe 重新握手，确认 Probe 版本/协议/active config，再把操作标记为 `SUCCEEDED`。更新失败时 updater 恢复旧目录并重新启动旧 Client。

**为什么分成两个 updater：** Client 的 updater 运行在工作电脑上，负责替换 Client；Probe 的 updater 运行在客户服务器上，负责替换 Probe。Client 只通过已鉴权的 Probe API 传递签名包或受限 artifact 地址，厂商更新服务不直接登录客户服务器，也不直接操作 Probe。

**更新期间的任务语义：** Probe 更新只会暂时排空新工作，不会生成新业务任务、删除旧 Episode 或伪造恢复。已经提交的 MySQL 记录、原有 task/generation、scheduler cursor 和 notification outbox 在重启后继续使用。Client 更新只替换控制界面和连接器，不改变客户服务器上的业务状态。

**故障处理：** Client 离线时不显示新按钮，但 Probe 继续运行旧版本；update feed 不可达时现有版本继续运行；manifest/hash/signature 失败时拒绝安装；Probe 更新失败时 Probe 回滚而 Client 保持当前版本；Client 更新失败时 updater 回滚而 Probe 保持已验证版本；机器断电或进程崩溃时，journal 在下一次启动时恢复到 `DOWNLOADING`、`WAITING_FOR_DRAIN` 或 `ROLLED_BACK` 等明确状态。默认不允许“只更新一半然后把另一端标成成功”。

### 8.4 最小接口边界

可以把更新实现成两组互不混用的接口：

**你的更新服务器（vendor update service）：**

~~~text
GET  /v1/updates/stream                   # optional authenticated SSE stream
GET  /v1/update-feed?product=probing&channel=stable&platform=windows&arch=x64&current=1.2.3
GET  /v1/artifacts/{artifact_id}
POST /v1/update-events/{operation_id}       # 可选，只收最小状态
~~~

服务器主动通知的语义：Client 发起并认证 /v1/updates/stream，更新服务器沿这条现有 SSE 连接发送 UPDATE_AVAILABLE(manifest_id)；Client 再通过普通 GET 读取签名 manifest。设备凭据通过安全 header/握手传递，不能放在 URL query；installation ID 只用于路由提示，不是秘密。服务器也可以按该连接携带的 installation ID、channel 和平台筛选提示。若不提供 SSE，Client 就只定时请求 /v1/update-feed。推送只提示有更新，不授权静默安装。

`/v1/update-feed` 返回签名 manifest 或“没有可用更新”；`/v1/artifacts` 只提供静态包。若使用 SSE/WebSocket，推送的内容仅是 `UPDATE_AVAILABLE(manifest_id)`，Client 随后仍调用 feed 并验签。状态回报只包含 `operation_id`、组件、版本、阶段、错误码和时间，不包含 Target、Observation、Episode、诊断或邮件内容。

**客户服务器上的 Probe API（Client 经 SSH `-L` 或 LAN/VPN 调用）：**

~~~text
POST /v1/update-operations
POST /v1/update-operations/{id}/artifact         # 分块上传，或提交已验签的受限下载地址
GET  /v1/update-operations/{id}
POST /v1/update-operations/{id}/cancel          # 仅在尚未安装时允许
GET  /v1/health/ready
~~~

这些接口只接受固定字段和签名 artifact，不接受 shell、脚本、任意 URL 或模型生成命令。`operation_id` 是幂等键；重复提交返回现有状态，不能启动第二个 updater。

因此，完整的数据方向是：

~~~text
你的更新服务器
  └─ HTTPS manifest / optional UPDATE_AVAILABLE wake-up
       ↓
工作电脑 Client + client-updater
  ├─ 下载并验签 Client package
  ├─ 下载并验签 Probe package
  └─ 经 SSH -L / LAN-VPN API 分块上传给客户服务器
       ↓
客户服务器 probe-updater
  └─ 排空、切换、重启、健康检查、回滚
       ↓
客户服务器 Probe runtime
~~~

Client 在这里是**一次性更新编排器和包运输者**，不是 Probe 的长期运行依赖；更新成功后，Probe 继续在客户服务器上独立运行。

</details>

## 9. 竞品研究：事实与取舍

以下“官方事实”从链接文档核对；“Probing 启发”是本报告设计推论。每个项目职责都比 Probing 广或窄，不能把产品架构整体照搬。

| 产品/模式 | 官方事实 | 对 Probing 的启发 | 不照搬的部分 |
|---|---|---|---|
| **Prometheus + Blackbox Exporter** [R1–R4] | Prometheus 主体用 HTTP pull、静态配置/服务发现定位目标；多目标 exporter 在 Prometheus 请求时按 target/module 运行；Blackbox 支持 HTTP(S)、DNS、TCP、ICMP、gRPC 并给出成功/耗时指标。 | 把“从哪里看”作为 Target 语义；Provider 类型明确；提供 Probe 自身指标；只有目标无法装 agent 或 vantage point 本身有价值时才单独使用多目标模式。 | 这是 Prometheus scrape 调度和时序库的一部分，不是离线任务客户端。公开可传任意 target 的 /probe 也是 SSRF/扫描器边界，不能照搬成未受约束的 Probing API。 |
| **OpenTelemetry Collector** [R5–R7] | 官方架构用 receiver → processor → exporter pipeline；components 需要配置启用；配置有 validation。发送队列和 retry/WAL 受容量、磁盘和重试期限限制，不保证无损。 | 适合借鉴小而显式的组件目录、处理步骤、预算与健康指标；要把队列满、拒绝、drop 变成可看见的结果。 | Collector 主要是通用 telemetry receive/process/export，不负责 Target 健康、用户设备身份或 Client 诊断业务。不要从它推导 Probe 必须支持任意 telemetry pipeline。 |
| **Prometheus Alertmanager 邮件通知** [R26] | 官方组件负责通知去重、分组、路由、silence/inhibition；配置支持 SMTP sender/relay/auth/TLS、收件人以及 group/repeat timing。 | 借鉴按事件分组、抑制恢复/重复噪声、SMTP transport 配置与明确模板；Probe 可从简单的 Episode open/recovered 规则起步。 | Alertmanager 是独立的 Prometheus alert-delivery component；不把其配置格式、代码或 notification pipeline 搬入 Probing，也不让 Vendor service 成为业务通知中心。 |
| **Netdata Agent** [R8–R10] | Standalone Agent 可单机采集、保存和提供本地 dashboard；Parent 让 child 主动推送，parent 汇聚/存储/处理 metrics 与 logs。官方安全/隐私文档还列出 telemetry、crash/status、cloud 和 automatic update 的出站路径。 | 本地自治与可选的客户自管汇聚点是两个清楚模式；披露默认出站和关闭开关；跨机汇总需说清谁负责保存与值班。 | Netdata Cloud/Parent 中央化管理与数据查询并非厂商更新提示服务，不能据此添加厂商业务控制面。 |
| **Elastic Agent standalone / Fleet** [R11–R13] | standalone agent 在本机配置和升级；Fleet-managed agent 通过 check-in 拉取 policy/actions 并回报健康。独立网络/air-gap 需要客户管理 artifact 与信任材料。 | 两种管理模型要在命名上区分。与产品边界匹配的是客户本地配置和显式升级；健康、在线、配置版本需要合约化。 | Fleet 是业务配置/动作控制面，不符合“厂商服务只发布软件更新”。不要把 Agent check-in 偷换成仅更新 feed。 |
| **Grafana Cloud Private Probes** [R14–R15] | 客户环境安装并注册 probe，检查被指派到 private probe；可用单 agent 或多个 agent/cluster。文档要求列出云 API、数据和目标网络路径，也给 probe 自监控和诊断资料。 | 安装向导、注册验证、能力/资源说明、网络检查与探针自监控都属于产品，不是可选运维附录。 | 它与 Grafana Cloud 的合约是 SaaS synthetic monitoring；数据写入 Cloud。公开文档有 anonymous usage reporting 配置项，Probing 要显式定义自己的 telemetry 策略。 |
| **Checkly Private Locations** [R16] | Agent 跑在用户基础设施，用户创建 private location 并将 checks 指派给它；增加 agent 分担负载并增强韧性。若一段时间没有 agent，location 会显示 unavailable，调度暂停，agent 恢复后再继续。 | Probe/Location health 与应用健康分离；容量、离线和恢复行为要对用户可见。集群不是“自然就高可用”，有状态和调度合同。 | Checkly 的检查管理和调度依赖 Checkly 平台，不能把 vendor-side checks/任务队列当 Probing 产品方向。 |
| **Datadog Synthetic Private Locations** [R17–R18] | Private worker 从 Datadog 拉测试配置、按计划或按需执行，并把结果推回 Datadog。官方较新版本默认屏蔽 reserved/private IP 与关键基础设施，可按需增加允许例外。 | 目标网络范围应有明示默认值，私有目标按审批 allowlist 放行；配置、结果、实例 ID 与上传字段必须由客户审阅。 | 它把配置、业务执行和结果放进云端 SaaS；这正是目标系统要避开的路径。版本相关安全默认值也说明升级要审查行为变化。 |
| **The Update Framework (TUF)** [R19–R21] | 规范将更新信任拆成 root/targets/snapshot/timestamp 等角色，签名 metadata 有版本/到期保护，targets metadata 给出文件 size/hash；规范目标包括抵御 rollback、freeze、mix-and-match 与单 key compromise。 | 版本提示服务和 package CDN 可以不可信任内容源；Client/Probe 仍靠内置 root of trust 验证元数据、包 hash/size 与可接受版本。 | TUF 是更新安全框架，不替产品定义人机确认、Probe 停机排空、数据迁移或失败回滚。 |

### 9.1 竞品归纳

可采用的共同原则：本地 Agent 要显示自身状态和新鲜度；配置应显式、版本化、可验证；资源/队列有上限；Target 授权必须独立于“用户能否调用接口”；邮件策略要分组和抑制噪声；受限网络与 offline 是安装路径的一部分。

应避开的共同诱惑：把“轻量探针”扩成可执行云端任意 tests 的 worker；用厂商 fleet control 解锁操作方便；把没有结果说成目标正常；将 TLS/私网保护配置留给用户猜；将 telemetry/更新出站隐藏在安装脚本里。

## 10. MVP 及实施顺序

### Phase 0：冻结产品合同（先评审，后写代码）

Phase 0 先按 §11.5 评审文档和 CI/CD 准备。各阶段依据项目负责人的既定计划授权和决策登记表 §5 连续交付，不以空仓库检查替代业务验收。

输出：产品范围、数据流/信任边界图、威胁模型、MySQL 与 recovery 合同、邮件通知合同、Probe/Client 更新合同、最小 Provider 列表和部署假设。

已定边界：Probe 承担业务逻辑且独立运行；Client 关闭不暂停采样/诊断/邮件；MySQL 保存业务记录和索引；SQLite 仅 checkpoint/recovery；厂商服务只发布软件更新。首发基线已定为 Windows 11 x64 Client、Ubuntu 24.04 LTS amd64 Probe、SSH `-L` 客户侧连接、MSIX/App Installer 与 `.deb`。本次核实建议默认 MySQL 与 Probe 同机、客户已有 MySQL 可选；主动探测先限 HTTP(S)/TCP/DNS；诊断模型作为独立签名 artifact、本地运行并可离线导入。恢复 journal 容量按容量测试定；SMTP 凭据与收件人按客户配置。更新发布决策见 [PROBING_UPDATE_RELEASE_AND_ROLLOUT.md](PROBING_UPDATE_RELEASE_AND_ROLLOUT.md)，不在这里重复提问。

### Phase 1：Probe 本地业务核心与 MySQL

先做一个客户服务器常驻进程、CLI validate/diagnose、固定配置 schema、Provider capability registry、调度/限额、Probe 自身健康、结果语义和 HTTP/TCP/DNS 中最少的 Provider；将 ConfigRevision、ProbeStatus 和 Observation 直接写入客户 MySQL，并实现有界 checkpoint/recovery 与 DB outage 的诚实语义。先不做 Docker/Kubernetes、高权限采集、任意事件转发或第三方插件。

门槛：配置有错不启动半成品；Probe 可在 Client 关闭后持续工作；目标不可达和 Provider/DB 不可用分开；每个样本带 ID/sequence/revision；频率/超时/响应长度有上限；Probe 资源与结果状态能从服务器本机诊断。

#### 10.1 Probe 首批交付与验收

**首个采样演示（B）**：工作电脑不在线，在 Ubuntu 24.04 LTS amd64 测试环境预置一个获准的本地 HTTP 健康端点。Probe 按已激活配置定时采样；本机能查看配置版本、最后成功时间和最近尝试原因，并在隔离 MySQL 中核对同一条观测。断开数据库不能把健康目标标为故障。预置输入只用作测试，正式配置仍按 §5 经 Client 提交。

项目负责人已授权依次交付 A、B、C 及后续既定开发计划。规则与实现分 PR，按发布方案 §4.1.1 逐层预验。B 必须以实测的 HTTP 结果和隔离 MySQL 中一致的观测 ID、序号、版本与时间留证；A 的离线自检、模拟结果或空跑均不能替代。C 以 B 的实测路径为基础。

| 批次与依赖 | 交付范围与依据 | 可复验结果（§11.1、§11.2） |
|---|---|---|
| P1-A 配置与自检；依赖规则合入复验 | 启动入口、配置校验、能力清单、只读本机自检和对应测试。F-01、F-02、F-03、R-03。 | 合法输入能列出能力、目标范围和预算；逐一拒绝未知字段、不支持的能力、越权目标和越界预算。校验本身不采样、不写库、不回显凭据；失败不激活新版本。 |
| P1-B 首个观测；依赖 A | 激活配置、常驻调度、一个 HTTP Provider、结果分类，按 §5 将配置版本、Probe 状态和观测写入客户 MySQL，提供隔离集成测试。F-02、F-05、R-01、R-03。 | Client 全程不运行。拒绝旧配置覆盖新版本；每个样本含稳定 ID、Probe、Target、递增序号、配置版本和计划及观测时间。仅承诺每个 Probe 跨 revision 不低于 MySQL 已提交最高序号；以相同有效 revision/hash 经 MySQL 确认激活后，恢复本 revision 的已提交目标历史并从该最高号续号。慢目标不阻塞另一个目标；断库须显式降级，尚未完成 C 时不能宣称可补交。 |
| P1-C 断库与重放；依赖 B | 本机单写者有界 SQLite 恢复日志，仅保存未确认的最小观测与游标；重放、积压和缺口指标。R-01、R-02、G-05、G-06。 | 分别演练写入前断库、提交后确认丢失、补交中重启。同一 ID 同内容只落一次；异内容冲突持久阻断队首并可见，TTL/重启/换版不得绕过。旧配置迟到结果不覆盖当前状态。容量、TTL 或磁盘耗尽暴露缺口；仅确认后按成功路径清理。 |

**A 的独立验收**：以非秘密 JSON 输入做离线校验。目标范围以独立授权策略为准，待校验配置不能自行扩大范围。合法配置只说明校验通过，不表示已激活或目标健康；失败指出字段与原因，不回显原始输入或凭据。校验和自检均不发网络请求、不写数据库、不改变活动配置。自检报告本地能力及版本，依赖未配置或未检查须分别说明，不能显示正常。首个实现须有对应正反例和脱敏输出。

**P1-A 离线合同（schema_version 1）**：在 Ubuntu 24.04 LTS amd64 上用 Python 3.12 标准库运行，[README 示例](../README.md)定义两份输入。

- `capabilities` 报告开发版本、格式版本、校验与采样能力及硬上限。A 只认识 `http` 校验条目，至 B 起能力清单另列本机 HTTP 采样；预检仍不采样。A 的目标范围是具名服务/目标组合，不接收 URL、地址、凭据、脚本或第三方插件。
- `validate CONFIG --policy POLICY` 必须提供管理员策略。该策略是操作者选择的独立文件，不由候选输入指定；结果不证明文件来源或授予执行权限。策略绑定 `target_id`、`service_id`、`provider` 和每个目标的最小间隔、最大超时及证据限额。候选只引用已批准目标与能力，提供预算和正整数 `revision`（不超过 2⁶³−1）。预检不比较历史版本、不执行 stage/activate、不生成 ACK。
- 每份输入为最多 65,536 字节的本地普通文件，拒绝末端符号链接。要求 UTF-8 JSON 对象、版本 1、1–64 个目标；ID 在各自目标列表中按目标标识区分大小写、不得重复，服务可复用。标识为 ASCII 字母或数字开头，共 1–64 字符，后续还允许短横线和下划线。只接纳列明字段，拒绝重复键、缺项、浮点、非有限数及用布尔值代替整数。
- 间隔 1,000–86,400,000 ms，超时 1–60,000 ms 且候选超时小于间隔，证据 0–65,536 字节；策略只能收紧这些范围。这是 A 的输入界限，不是采样默认值或负载承诺。任何一条失败都拒绝整份，按固定字段路径、索引或未知字段序位提示，不输出原值、路径或未授权目标。通过时只展示获准的非秘密标识、预算、版本及能力，`activated=false`。
- `diagnose [--policy POLICY]` 报告本机内核类型、架构和 Python 主次版本；`ok` 仅指 Linux、x86_64、Python 3.12 三项匹配，不验证发行版、安装状态或依赖连通性。仅策略可选填 `configured_dependencies`（不重复的 mysql、smtp 名称列表）。已声明依赖显示 `not_checked`，未声明或未传策略显示 `not_configured`，均只相对于本次输入。
- 三个命令均可加 `--json`。`--` 终止选项解析，后面的同名文件不切换输出格式；参数错误也遵循此边界。成功退出 0，明确不支持的自检环境退出 1，文件、参数或校验拒绝退出 2。拒绝时 JSON 输出为 `status=rejected`、`field`、`code`、`message`；人读错误写到标准错误。

**P1-B 前台观测**（[本机示例](../README.md)）：

- 仅 `run CONFIG --policy POLICY --local LOCAL [--init-db] [--json]` 启动调度。独立策略须声明 mysql；本机受信文件按服务、目标唯一绑定 127.0.0.1 的端口、固定路径、预期 2xx 码和新鲜期。每个输入均沿用 A 的读取限制。密码只取自进程环境，数据库只用本机 Unix socket。按 probe_id 在同一 Linux 网络命名空间内互斥。`--init-db` 显式创建缺表，DDL 与激活事务分开。
- 通过校验后，以排序后的目标、服务、能力版本、实际端点及预算计算配置摘要。事务串行激活并保留旧版记录，拒绝旧版和同版不同内容。激活后输出版本与摘要；未确认激活不采样。重启需提供同一份有效配置并由 MySQL 确认激活，恢复该 revision 已确认的目标历史及该 Probe 跨 revision 已提交的最高序号，再从该号续号。序号不倒退只保证已提交记录，不代表未确认写入可恢复。
- 最多 64 个目标，按单调时钟轮转，最多同时运行四个 GET，每个目标最多一个 GET 在途。并发已满或该目标任一较早检查/输出仍未完成时，本次调度记 SKIPPED；较早 GET 与后发 SKIPPED 的完成先后不能清除彼此的未完成状态或允许重复 GET。同一目标已有任一未完成检查、输出或 SKIPPED 写入时优先记 `target_busy`；仅目标空闲而四个全局 GET 槽已满时记 `concurrency_limit`。两类 SKIPPED 均不发 GET，`http_status=null`、`duration_ms=0`，且不刷新最后有效状态或最近成功时间。每个目标最多保留三项未完成任务（含检查、写入和 SKIPPED），满额时暂停该目标的调度且不生成记录；完成腾出名额后从最近节拍恢复，跨过的节拍不追赶。禁代理、跳转和任意主机；总时限包含读取，元数据与正文各限 64 KiB，不保存正文。每次尝试分别显示目标结果、最近有效状态、最近成功时间、新鲜度和数据库确认。超时或跳过不能刷新最后有效值。
- 数据表为 config_revisions、observations、probe_status。样本带 UUID、Probe、服务、目标、递增序号、版本、UTC 毫秒计划/观测时间、状态、原因、HTTP 码、耗时及新鲜期。写入与状态推进同事务；重复完全相同可重试，冲突拒绝；迟到旧版本只入历史。事务回滚或关闭异常不得遮蔽已识别的 observation conflict；其 ID/序号审计并进入 C 的持久阻断路径。断库退避上限 16 秒，仍给出本次检查与 DB_DEGRADED。`committed=false` 只表示调用未获 MySQL 确认，不等于事务回滚；因提交回执可能丢失，不确认时不能断言数据库没有该行。B 的未确认计数只在进程内，不保证未确认样本或其游标跨重启保留，C 再验补交。观测时间取 HTTP 结束或跳过时刻，不含排队写库的时间。计划、观测和最后成功时间反映 UTC 墙钟；系统校时可使时间戳回退或本次观测时间早于计划时间，但调度节拍仍由单调时钟推进。输出时按当前时间判断新鲜度。默认文本和 JSON 同时区分最后有效状态与本次结果。CLI 向标准错误记录观测冲突的 ID 与序号，不记录配置或凭据。

**P1-C 本机恢复**（在 B 上追加，沿用同一业务表和采样配置摘要）：

- 管理员本机文件必填 `journal`：`path` 为专属本机目录内无链接的绝对路径（运行用户持有，目录 0700、普通文件 0600），`max_bytes` 为 65,536–1,073,741,824 字节的 SQLite 主文件上限，按整页向下取整；回滚文件另留空间。`ttl_ms` 为 1–604,800,000 毫秒，从每条记录入队的 UTC 时间算起。这是输入边界，不是无损承诺。只用本机私有存储，禁止共享、跨 Probe 复用或将其作为业务查询库。
- 启动需 MySQL 确认激活。沿用原 Probe、库及日志，以 MySQL 已确认序号与本机游标较大者续号；空队列也必须保留领先游标。样本和游标先由单写者同事务入队，仅保存 B 的 13 个观测字段及队列元数据。单消费者依序写 MySQL；只在提交或同内容幂等得到确认后精确删除队首。提交结果未知时保留原 ID 和内容，退避带抖动，上限 16 秒。异内容冲突审计受控的 ID/序号并持久标记阻断，原 ID/序号/13 字段写入受保护旁文件；表行与旁文件须逐项一致并指向真实队首，任一缺失或不一致、标记写入/同步失败均报 JOURNAL_ERROR/possible_gap 并保留现场。普通 TTL、重启、新 revision 均不得清理或绕过阻断队首，直到人工核清并确认同内容提交。新观测入队不等数据库回执。
- 每次可能发现冲突的 MySQL 交付前，先持久保护原始队首及其尝试 ID；私有 -guard 文件预留单字节故障位，绑定原序号、观测 ID 和尝试 ID，文件身份记入在途记录。交付前同步文件和必要目录并持有描述符，准备失败拒绝交付。未决交付及其后续队列在核清前不得被 TTL 删除。冷启动先于配置激活，只读核对 MySQL 的 observation_id 与 Probe/sequence 两种唯一键及全部 13 字段：两键同一原件才精确 ACK；两键均无记录才按原 ID/字节重试；断库或未知继续保留；异内容进入持久阻断。in-flight 本身不是冲突。
- 首次冲突意图更新或提交失败也须独立尝试原位标故障并同步、写入旁证，不因一路失败跳过另一路。故障位仅用于停止；检测到任一故障痕迹、在途凭据缺失、损坏或错配，在激活、TTL、ACK、重放和调度前报 JOURNAL_ERROR / possible_gap=true 并非零退出，保全队列与游标，后续双键均空或同件也不能解除。若所有通道均拒写且无痕，当次立即停机告警；冷启动无法区分普通丢回执，现场须禁自动拉起并按发布 §4.1.1 人工核账。
- 冲突完成凭据独立保存在 journal 内，绑定本次尝试和实际原始队首，只在阻断行事务提交、旁文件 fsync 与必要目录 fsync 均成功后提交生效。旁文件的六个字段须各出现一次，拒绝解码后重名、缺项或多项；format 只接受整数 3，sequence 只接受与队首相同的正整数，不接受布尔或浮点。旁文件字节相等、已有文件或 FileExists 均不能单独证明完成，必须现场核验真实队首、两份冲突证据及完成状态。已知写入/同步失败或完成不明时，包括冷启动，保留原件、阻止激活与调度，非零退出并报 JOURNAL_ERROR / possible_gap=true；只有完整证明冲突完成且无未决记账失败才报 FAILED / blocked_observation_conflict / possible_gap=false。后续 MySQL 行消失不能解除已知冲突或记账失败。
- `observation` 分列 `accepted_by_journal`、`committed` 和数据库状态；`replay` 在在线恢复或冷启动核账时按原 ID、序号和版本逐条报告确认，冷启的在途队首在新激活前报告一次。`replay.action` 按每条原件的交付记录区分三种确认：双键同件只读为 `verified`（已确认原记录），未尝试的积压项为 `first_write`（积压记录已首次写入），已有在途凭据且双键均空、按原件重提获确认为 `resubmitted`（已补交）。仅 `verified` 对应 `verified_only=true`，不得由其他样本的退避或进程重试次数推断当前动作。MySQL 已确认后即使本机 ACK 失败，仍报 `committed=true`、`journal_acked=false`，不误报数据库退化；此时按本机日志错误停机，统计也不可读时省略 `journal`，积压未知，保留首次错误。收尾仍逐条报告未交付样本为 `committed=false`，不从未交付推断数据库故障。`recovery` 报重试或本机错误。日志指标包括积压、最久等待时间、容量拒收和过期次数、累计缺口与最近原因。满时保留旧记录、拒收新样本并推进游标，仍继续补交。到期淘汰并记缺口，正在提交的队首先等本次结果。日志缺口与 MySQL 缺号不可相加。磁盘耗尽等导致无法记账时报告 `JOURNAL_ERROR` 和可能缺口，停止调度；保留原库及日志主旁文件，排障后原路径重启。

**固定场景（B/C）**：只用受控测试服务和临时数据库。示例策略约定 200 合格、503 不合格，时限和预算由测试显式给定，并非生产默认。这里验单次观测，不证明 Episode 已建立或恢复。

| 触发条件 | 应看到的结果 | 禁止出现的结果 |
|---|---|---|
| 依次收到有效的 200、503 | 两个样本分别为 HEALTHY、UNHEALTHY | 把 503 当成采集器故障 |
| 同一端点超过时限或 Provider 不可用 | 本次 UNAVAILABLE，保留最后有效状态和尝试原因 | 增加目标失败或恢复次数 |
| 预算阻止本次调度，随后越过新鲜度期限 | 未执行原因 SKIPPED；按时间标记 STALE | 伪造新鲜成功样本 |
| 该目标较早 GET/输出未完成，即使另有目标占满全局 GET | SKIPPED/target_busy，http_status=null、duration_ms=0 | 将目标忙写成 concurrency_limit 或再开同目标 GET |
| 该目标空闲但全局 GET 槽已满 | SKIPPED/concurrency_limit，http_status=null、duration_ms=0 | 伪称同目标仍忙 |
| 同一目标三项未完成任务已满 | 暂停且不生成新记录；腾位后仅从最近节拍恢复 | 补造积压拍或追赶多次 GET |
| MySQL 在 Probe 启动/活动配置确认时不可用 | DB_DEGRADED、未确认激活且没有本次采样记录 | 先运行 HTTP 再等待数据库恢复 |
| 端点保持 200，MySQL 中断后恢复 | DB_DEGRADED 与目标结果分开；C 验证补交数量、冲突和缺口 | 将未确认记录声明为已落库，或把断库当成目标故障 |

**交付边界**：各批 PR 附构建、正反例、脱敏输出与回退办法。A 失败保留上一个可用配置；B/C 回退先停新调度并收尾在途数据库事务，保留活动 revision/hash、MySQL 已提交观测和状态；二进制回退不回滚数据库。B 不提供恢复日志，未确认写入样本与游标不保证跨重启保留。若后续 C 的恢复日志已持久化，必须保留主文件、旁文件、队列、游标和 gap；核对原 Probe、数据库和日志后取 MySQL 已提交最高序号与日志游标的较大值续号，按原 ID/内容幂等补交并只在 MySQL 确认后清理。空队列仍可能有领先游标，未完成兼容核对和重放前不能直接降回 B。HTTPS、TCP、DNS 后续按同一合同逐个验收；完整 G-05 备份恢复和 G-06 容量定标另交实测证据。三批不覆盖 Client、配对、Episode、模型、归档、邮件、升级或发布；后续开发按各自合同另提 PR 验收。

#### 10.2 Probe 自身健康与本机资源（P1-D）

在 P1-C 之上，为本机运行事件补充 Probe 自身健康。按 §5、§11.1–2 和 D-12，先验证进程资源、调度上限与占用、超时和跳过计数、数据库重试及恢复积压；逐项标清单位、统计时段和不可用语义。资源计数不参与目标判定，离线自检不连接业务库或打开恢复日志。

规则和实现分层预验。规则层只验证文件、依赖和拒绝用例；实现层再从真实归档验证运行数据、断库与恢复，记录负载和容量证据。测试环境的资源读数不能当作生产配额或正常阈值。

前台 `run` 在每条运行事件上附加 `health`，默认文本同步展示。快照取自输出时刻，只在本机可见。配置摘要、13 个观测字段、MySQL 表及恢复日志格式沿用 §10.1。

| 字段 | 统计口径 |
|---|---|
| `phase`、`active_revision` | 冷启动核账时为 STARTING，活动版本未知。MySQL 确认激活后记录版本，恢复历史后进入 RUNNING。停机与入队交错时首条收尾事件即为 STOPPING。启动断库或本机日志故障的终报为 FAILED。 |
| `uptime_ms`、`cpu_ms`、`peak_rss_kib` | 从本轮服务准备启动起按单调时钟计算的毫秒数，进程启动以来累计的用户态和内核态 CPU 毫秒数，以及 Linux 进程峰值驻留内存 KiB。资源或文件大小读取失败时，对应读数为 JSON null、文本“未知”，实测零显示 0。 |
| `in_flight`、`peak_in_flight`、`concurrency_limit` | 正在执行的 HTTP/HTTPS GET 数、本次运行峰值、并发上限（4）。检查结束或取消即释放，等待写入不占用 GET 名额。 |
| `timeout_count`、`skipped_count` | 本次运行按检查结束或跳过时刻累计。HTTP/HTTPS 总时限超时和 `concurrency_limit` 跳过计入。目标忙优先，`target_busy`、未完成即取消的检查和跨过的节拍均不计入。 |
| `database`、`retry_ms` | 已知 MySQL 状态 NOT_CHECKED、OK 或 DB_DEGRADED。本机取消等待时保留最近已知状态，观测与健康快照一致。实际连接或数据库操作失败仍报 DB_DEGRADED。读到对端关闭或写入失败后才收到停机信号，须保留该失败。本轮选定的退避毫秒数上限 16,000，下一轮开始或停机即归零。 |
| `db_retry_count` | 进程启动时为 0。同一原件在本进程第一次写入（含重启后重提旧件）不加计，此后每次实际重提收到成功或失败结果均加 1。成功或换件保留累计值。只读核对、退避、空队、本机取消及本机 ACK 不增加计数。 |

随原单写者统计输出的 `journal` 增列 SQLite 主文件长度 `file_bytes`、按整页向下取整的上限 `limit_bytes`、回滚文件当前长度 `rollback_bytes`（缺文件为 0），单位均为字节。`ttl_ms` 是从入队算起的保留毫秒数。主文件达到上限后仍能复用空闲页，实际拒收看 `capacity_count`。重启保留积压与缺口。

停机时停止新调度并取消未完成的 GET。已经检查完成或判定跳过、仍在等候串行输出的结果，按原完成顺序逐件收尾，保留观测时间。待处理量受 §10.1 每目标三项的限制。日志可写时每件都要编号并给出入队或拒收结果，单独的统计拒读仍须完成其余各件。日志写入（含 ACK、过期清理）故障时立即停止后续写入，保留已完成的入队、拒收和数据库确认事实。尚未开始写入的结果计入可能缺口，不能算作容量拒收。

入队或拒收已确定，随后统计读取失败时，仍逐件显示 ID、序号、版本、接收结果与未确认状态。文本积压显示“未知”，JSON 省略 `journal` 并给出 `unconfirmed=null`。已置停时从首条收尾事件开始显示 STOPPING、退避 0，随后报告日志故障并非零退出。

沿用 §10.1 的逐件回执。每条 `replay` 附加 `delivery`，含原 ID、序号、版本、确认结果及动作。顶层 `action` 的 `verified`、`first_write`、`resubmitted` 分别对应 `delivery.action` 的 `verified`、`written`、`submitted`。只读核对原件才有 `verified_only=true`。冷启动在新配置激活前报告一次，后续配置拒绝保留原件回执、拒绝原因及退出码 2。

已提交而本机 ACK 失败时，对应的 `replay` 或新样本 `observation` 报 `committed=true`、`journal_acked=false`、`health.database=OK` 和 `delivery.ack_failed=true`。新样本直接首写的文本在对应观测行标明已提交和版本，紧接 ACK 未确认提示。统计同时失败时省略日志读数、积压未知。其余未交付样本各自报未确认。`recovery` 终报保留首错、JOURNAL_ERROR 和可能缺口，非零退出并按 §10.1 保全现场。

#### 10.3 回环 HTTPS Provider（P1-E）

P1-E 在完整 A/B/C/D 基线上单独增加 HTTPS Provider。仅允许管理员明确授权的本机回环目标和固定 GET；候选配置不得指定或改变信任根、关闭证书验证、放宽到任意 URL、跟随跳转或降级为明文，且既有 HTTP 配置保持兼容。Ubuntu Probe 使用 OpenSSL 编译的系统 CA 文件和目录验证证书链，忽略进程 `SSL_CERT_FILE`、`SSL_CERT_DIR`，并以 127.0.0.1 校验 IP 地址身份。连接、TLS 握手、请求、响应读取及正常 TLS close 共用目标总时限。主人已裁定选项 A，完整 HTTP 响应之后的正常 TLS close 仍受同一截止约束；若期限耗尽，本次结果为 UNAVAILABLE，保留最近有效目标状态。信任失败、身份不符、握手失败或任一阶段超时均按 UNAVAILABLE 处理。可信端点的 HTTP 状态按目标期望判定。

P1-E 首次实现仅新增 `probe/src/https_provider.py` 与 `probe/tests/test_https.py`。接入 HTTPS 所需的能力声明、配置校验、调度、健康统计及相关测试可在已纳管的 Probe 文件中修改，沿用 §10.1 的目标授权与预算和 §10.2 的统计口径。Ubuntu Probe 归档验收覆盖可信 CA 源下的回环 200/503、错误信任与 IP 身份、隔离子进程 `SSL_CERT_FILE`/`SSL_CERT_DIR` 覆盖拒绝、握手失败和超时、读取与关闭截止、取消、响应限制、并发及无敏感细节泄露；隔离 MySQL 验证样本落库、断库补交和核账，并逐列快照复验同版执行计划冲突无 GET、无 config_revisions/probe_status/observations 持久变化。测试证书与私钥只在临时目录生成并在用例结束时清理。

### Phase 2：与 Client 的客户网内协议

输出：一次性配对、身份证书和吊销；能力发现；ConfigRevision validate/stage/activate；受权限控制的 Client API；v1 Client 通过 SSH `-L` 查看 Probe health、Episodes、reports 并提交操作，LAN/VPN TLS 作为后续替代 transport；配置 revision/hash ACK、游标分页、并发配置写入和重连恢复测试。Phase 2 使用明确标注的样例验证 Episode 与报告接口，Phase 3 验真实数据链路。Observation、state、Episode、diagnosis 不经 Client 转发。

默认暂不引入 vendor broker、外网 Probe 连接、远程 shell 或全功能 MCP。只有具名 target 和具名 read-only operation 能执行。操作本身和操作结果都可审计。

### Phase 3：Probe 诊断、可选 RAG 与归档、邮件通知

在 Probe 内实现 State/Episode manager、DiagnosisRun、§4.4 的独立可选能力和带来源的诊断报告；按客户 SMTP relay 设置 notification policy、transactional outbox、dedupe key、bounded retry 与发送状态 API。验证 Probe 脱离 Client 也能完成一次检查→Episode→诊断→邮件的端到端路径。

落实 §7.3 的出站限制与不回传规则、安装权限/网络端口、MySQL 和 Probe 备份/恢复、保留与 purge 文档。Email 失败不改变业务 Episode；SMTP 结果只报告 relay 状态。

### Phase 4：安全更新

输出：Client 获取并验证 TUF metadata，校验兼容性，用户一次确认；Probe 排空、升级、健康通过并清理旧包后再触发 Client MSIX。按更新方案 §5–8 验证 N-1、断线恢复、回滚与部分成功。

门槛：坏签名、旧版本回滚、包截断、协议不兼容、update service offline、Probe restart failure 都有确定状态；业务 MySQL 记录和 Run task/generation 不因更新改变。

### Phase 5：按真实需求增加 Provider/冗余

每次只增加有实际目标和权限理由的 Provider。若要多节点 Probe Group，先定义同一 Target 的所有权、重叠采样去重、fencing、失联接管和 rolling update；不默认假设多个 Probe 自动等同可靠性。

先在客户 Docker 和 Kubernetes 的真实只读权限环境验证，再讨论高权限 Provider 扩展。Fake API 测试不能替代真实 socket/API RBAC 验证。

## 11. 评审验收清单

§11.5 在开工前及每次变更时检查；§11.1–11.4 在相应实现后验收。只有第 12 节标为“待定”的产品承诺才需要产品负责人选择；已确认项不得从本清单重新包装成问题。

### 11.1 功能与数据

- [ ] P1-E 在 Ubuntu 24.04 amd64 Probe 归档中执行固定回环 HTTPS。测试夹具的明确系统 CA 源接受有 127.0.0.1 IP SAN 的可信端点 200/503，实际系统编译 CA 路径只取 OpenSSL 默认文件/目录且不受 caller `SSL_CERT_FILE`/`SSL_CERT_DIR` 影响；分别在新子进程注入临时 CA 后仍拒绝。错误 IP/CA 继续为 UNAVAILABLE。信任链、握手、请求、读取及正常 TLS close 共同受目标总时限约束。完整响应后的 close 超时独立断言 UNAVAILABLE、最近有效状态保留和有界耗时，并保留 close 正常成功用例。验证既有 HTTP 同 revision/hash 重启仍能运行，同版改变 Provider/执行计划在任何 GET 前拒绝；拒绝前后逐列比较该 Probe 在 config_revisions、probe_status 和 observations 的所有持久字段及行数。验证 HTTPS 结果写入隔离 MySQL，断库时记入恢复日志，恢复后以双唯一键核对原记录、补交 ACK 和后续序号。

- [ ] P1-D 在健康回环目标上对照断库、重启和恢复，按双键核对原 13 字段。文本与 JSON 逐件区分只读确认、积压首次写入、补交和未确认。多件等候输出或入队未返回时置停，逐件核对编号和首条收尾输出，覆盖已入队和已拒收后统计拒读。队首受保护后发 SIGTERM，对照本机取消、已降级、连接失败，以及读写已失败但尚未上报时置停，核对已知状态、未确认、重试、退避与重启核账。MySQL 确认后本机 ACK 失败仍报告原件、版本、动作、数据库事实、重试数及日志告警，核对停写、首错和唯一终报。

- [ ] 目标仓库从空白初始化，不包含 Alert 复制过来的代码或 schema。
- [ ] Probe 可独立安装和卸载；用户能看到 Probe 自身版本、能力、活动 revision 和状态。
- [ ] Client 创建的 Target/ConfigRevision 经 Probe 验证后才激活，拒绝能力不匹配和旧 revision；Probe owns active config/runtime state。
- [ ] Probe 直接将 Observation、状态、Episode 和 DiagnosisRun 写入 MySQL；Observation 具备稳定 ID、单调 sequence、revision 与 freshness。
- [ ] 重复配置/操作、Probe 重启、MySQL 恢复和 Client 重连幂等；乱序/缺号/冲突不静默吞掉。
- [ ] UNAVAILABLE/STALE 不计成目标故障或恢复；EvidenceRequest 是 Probe 内部受限取证；只有 Probe 创建业务 Episode/Run。
- [ ] 集成测试关闭/断网 Client 后仍可采样、诊断、持久化并发送运维提醒邮件；重新连接后可从同一个 Episode 读取完整状态、时间线和证据。
- [ ] MySQL 停机时使用有界 recovery journal；DB/Probe/SMTP/Client health 分别可观测，不会被当成 Target 状态。

- [ ] F-09：固定观测上验证主诊断、知识引用原文、跨服务隔离、重建中断和重复恢复。无远程模型默认出站。
- [ ] F-10：两流程各测开/关 × 专项模型有/无，共 16 种组合。分别核对任务、网络调用和写入；互不代替。缺配置、关闭、无命中和模型异常有不同原因，主诊断、原始记录与通知不受影响。

### 11.2 安全与性能

- [ ] P1-E Ubuntu Probe 仅通过 OpenSSL 编译的系统 CA 文件/目录校验由 127.0.0.1 连接的回环 HTTPS，不采纳 caller CA 环境变量；候选输入不能提供信任根、跳过验证、任意 URL、redirect 或明文降级。失败结果不泄漏证书内容、密钥、请求头或原始异常；临时证书与私钥在受限本机夹具结束后清理。

- [ ] P1-D 对照单位、周期、未知与实测零，按实际负载核查在途峰值、超时、满槽跳过、积压及容量拒收。A 退避期间入队的 B 在 A 核清或补交后只首写一次，沿用累计重试数。展示不额外触发业务查写、日志统计或过期清理。

- [ ] 无 enrollment 或已吊销 Probe 无法注册、配置或写入。
- [ ] 任意 URL、DNS rebind、跨 origin redirect、过宽 CIDR、超长响应、无界日志/事件被拒绝或限额。
- [ ] 默认不信任跳过 TLS 验证；没有 shell/exec/修复类能力；高权限 Provider 单独审计。
- [ ] CPU/RAM/并发/timeout/queue/DB retry 都有预算并可观测；长时间拥塞不会使单 Provider 阻塞全部 Probe。
- [ ] 业务 DB 不可达、Probe 进程重启、磁盘满、时钟漂移、重复/乱序分别有测试和明确 UI 结果。
- [ ] 不向 vendor 发送 observation、target 或模型内容；对所有 update/telemetry 出站逐项列明。

### 11.3 发布与恢复

- [ ] 发布包有签名与 hash/size 验证；客户端拒绝签名错误、过期、撤回和不兼容版本。
- [ ] UpdateOffer 与 ConfigRevision/Observation/DiagnosisRun 分开存储和授权。
- [ ] 用户确认后 Probe 才停/更新；原 task_id/generation、MySQL 数据和未确认 cursor 保持可恢复。
- [ ] 新版本健康检查失败会回滚并保持清楚的失败理由；更新 feed 不可用时业务运行不依赖它。

### 11.4 邮件通知

- [ ] SMTP config 与 secret 只传输到 Probe/customer boundary；Client 导出配置不包含 secret，日志与 MySQL 不存明文凭据。
- [ ] Probe 在业务事务中创建幂等 outbox；relay 暂停/失败、认证失败、timeout、Probe 重启与重试都可见且有上限。
- [ ] test email 由用户显式触发；收件人/频率/敏感字段可审阅；默认邮件只发脱敏摘要。
- [ ] SMTP accepted 不显示为收件人已经收到/阅读；模糊网络错误可报告 `UNKNOWN`，并记录可能重复投递的边界。

### 11.5 开发流程与文档同步

- [ ] 每个独立开发任务先有明确目标、范围、验收条件和依赖的 GitHub Issue，再建关联分支。新 PR 正文引用对应 Issue。独立复核时对照实际基线和交付范围，区分分支预验与主线复验；历史补录以原分支、PR、提交和检查记录为准。
- [ ] 每个 PR 关联真实决策、阶段、验收项，三份文档改动与决策登记表 §6 记录相符。仅改实现、漏改受影响正文或引用不存在的 ID 时必须拦截。
- [ ] 独立复核检查正文语义、变更范围、自测证据和回退路径。PR 检查通过后才合入，默认分支复验；任何检查失败都不能作为下一阶段的验收证据。
- [ ] 依赖 PR 写明直接基线、前置检查和恢复条件；分支预验、转到 main 后的检查与合入复验分别留证。开发执行者到 CD 入口停止。
- [ ] 空仓库阶段只能证明文档与流程检查有效。无可构建组件不报产品构建成功；没有受保护标签、实包与验收证据不发布。
- [ ] P0 HTTPS 规则复验 D 归档，检查 P1-E 的完整前序、§10.3 两个新增路径、三文档登记及逐文件测试发现。验证修改既有文件接入 HTTPS 能通过范围检查，新增第三个路径、删除旧批次或混改治理均被拒绝。独立复核逐项核对既有文件改动与本批任务的关联，HTTPS 行为由实现 PR 验收。

**P1-A 交接**：[PR #2 合入后复验](https://github.com/ecakeman/probing/actions/runs/52294291672)覆盖三文档；规则 PR 用临时样本验证检查会拒绝缺失、跳过或失败的测试。仅后续真实实现 PR 的构建、自检与独立复核可作为 A 的验收证据。 [PR #3 合入复验](https://github.com/ecakeman/probing/actions/runs/52319848099)已完成。A 的实现按发布方案 §4.1.1 从提交构建临时归档，使用归档运行命令、校验正反例和离线自检；不作为 B/C 或整版验收。

**首次流程复验**：[PR #1](https://github.com/ecakeman/probing/pull/1) 的[双平台文档检查](https://github.com/ecakeman/probing/actions/runs/52272236041)通过，合入 [bb830a0](https://github.com/ecakeman/probing/commit/bb830a0524de5da40deb286b3bff51987e825a45) 后 [main 复验](https://github.com/ecakeman/probing/actions/runs/52279008636)通过。该证据仅适用于这次 P0 流程；后续 PR 仍逐次检查，不代表产品已构建或下一阶段获准开工。

## 12. 已确认边界与决策状态

| ID | 状态 | 事项 | 当前结论 / 后续动作 |
|---|---|---|---|
| D-01 | 已确认，不再询问 | Probe、Client 与 Client-offline 职责 | Probe 是客户服务器常驻业务节点，拥有检查、状态、Episode、诊断/RAG 和邮件；Client 连接、配置、展示。Client 关闭不暂停 Probe 业务。 |
| D-02 | 已核实；建议默认同机 | MySQL 部署责任 | MySQL 是业务权威。首版默认 MySQL 与 Probe 同一台主机，降低网络与 firewall 设置；允许连接客户已有实例。`.deb` 不捆绑或私自升级数据库引擎；若自动安装本机 MySQL，作为独立安装能力设计，并明确数据库升级、备份和恢复责任。 |
| D-03 | 工程定标，不在现在反复问 | DB outage recovery journal | SQLite 只保存 Probe 本机有界、可重放的未提交 envelope/cursor；成功写回 MySQL 后清理，空间/TTL 超限明确暴露 gap。不要让 Client/其他主机直接访问 WAL 文件。容量测试后确定具体字节与 TTL。 |
| D-04 | v1 默认已定 | Client→Probe 连接 | 首发默认 SSH `-L` 到 Probe loopback API，SSH 只开放受限转发；LAN/VPN TLS API 留作后续。更新通道的同一决定已写在更新方案第 13.1 节。工程需验证部署环境的路由、host-key pinning 与权限，不要再把“SSH 还是 LAN”当成未知产品问题。 |
| D-05 | 已确认，不再询问 | 首发 OS、架构和安装方式 | Windows 11 x64 Client（MSIX/App Installer）；Ubuntu 24.04 LTS amd64 Probe（`.deb` + systemd），后续 Ubuntu LTS 经验证再加入。 |
| D-06 | 已核实；建议首版范围 | Provider 与业务输入 | 主动探测默认限定 HTTP(S)、TCP、DNS；P1-E 的 HTTPS 只固定连接已授权的 127.0.0.1，Ubuntu Probe 使用 OpenSSL 编译系统 CA 文件/目录验证证书链与 IP 身份，不读 caller `SSL_CERT_FILE`/`SSL_CERT_DIR`，候选不改信任根。不含 ICMP（额外 Linux capability）、Docker socket 或 Kubernetes RBAC。应用主动推送的 AppEvent 是独立 Event Gateway，需自己的身份、事件 schema、幂等和速率/大小限制；无首发场景前不开放。Docker/Kubernetes 后续按最小权限和真实环境测试增加。 |
| D-07 | 已核实；建议默认本地独立模型包 | RAG/模型部署 | Probe `.deb` 提供诊断/RAG runtime 与 adapter，不内置大型权重；模型以单独、签名、版本化 artifact 发布，客户可选在线下载或离线导入，默认不配置远程模型/Embedding endpoint。Embedding/模型更换需按 model ID、维度和索引版本重建/兼容检查。通过 Ubuntu 24.04 amd64 负载和中文资料召回 spike 定型号、RAM/磁盘下限和许可证；候选模型的许可证不能外推到其他模型。 |
| D-08 | 方向清楚，配置细节后定 | SMTP 连接 | 邮件由 Probe 通过客户的 SMTP relay 出站发送，TLS 必需，凭据只留在 Probe 客户边界；具体 relay auth、发件域与 secret store 选择在 SMTP 配置实现前确定。 |
| D-09 | 产品意图明确，默认可先实现 | 邮件内容与去重 | 目标是故障提醒运维、运维再用 Client 查看详情。建议默认通知 Episode open/recovered 和可行动的 Probe/DB/SMTP 健康事件，去重/抑制，邮件仅脱敏摘要；收件人由客户配置。更细的频率、维护窗口可后续调整。 |
| D-10 | v1 默认已定 | 更新服务与包托管 | 受保护 GitHub Actions tag 产候选；GitHub Releases 托管版本化包，静态 HTTPS feed 托管签名更新 metadata；公开试点先评估 GitHub Pages，流量/条款不合适就迁对象存储/CDN。细节见更新方案。 |
| D-11 | 已确认，不再询问 | Telemetry/support bundle | 厂商端只发布软件更新，不接收业务数据或更新状态遥测；支持包本地预览、脱敏，由客户主动导出。 |
| D-12 | 实现后用证据定标 | 采样、资源和保留预算 | freshness、CPU/RAM、并发、DB retry、recovery/mail quota 由目标负载测试给出预算并纳入验收；不是现在凭空让产品负责人报数字。 |
| U-01 | 另文跟踪 | 更新专项实现默认与外部事实 | v1 由客户管理员在 Probe 主机首次安装签名 `.deb` 并配对；SSH `-L` 不是安装授权，不能在 helper 尚未安装时完成 root 安装。Client 后续只用专用受限转发身份。自动远程首装须另做单次 bootstrap 权限设计。Publisher 法律身份是外部事实，Client↔Probe N-1 窗口是 v1 默认；细节见 [更新方案第 13.2 节](PROBING_UPDATE_RELEASE_AND_ROLLOUT.md)。stable 首期批准人默认项目 owner。 |

## 13. 关键主张—证据—限制矩阵

| 主张 | 证据类型/位置 | 限制 |
|---|---|---|
| 项目从空仓库起步，独立于 Alert。 | §2.1 建模快照与决策 F-01。 | 仅证明起点；后续提交和验收以 Probing 本仓库为准。 |
| 私有 Probe SaaS 产品通常提供安装、分配/拉取检查和结果回传合同。 | Grafana、Checkly、Datadog 官方文档 [R14–R18]。 | 只证明各自云产品的设计；不证明厂商云对 Probing 合适。 |
| 不可用、积压、更新失败都要独立于 Target 健康。 | Checkly/Netdata/OTel 官方行为 [R5–R10,R16] + 产品需求推论。 | 具体状态名和阈值仍是本报告建议。 |
| 软件更新需要防 rollback/freeze 和多 key 风险。 | TUF specification/metadata [R19–R21]。 | TUF 不替 Probing 选择安装器/回滚路径或部署策略。 |
| SSH local forwarding 支持 Client 按需访问 Probe loopback API，但不是网络穿透或业务运行机制。 | OpenBSD `ssh(1)` `-L`、`sshd_config(5)` `AllowTcpForwarding local`/`PermitOpen`、`sshd(8)` `permitopen` [R22–R24]。 | 客户仍须有 Client→SSH endpoint 路由并允许转发；需按真实 OpenSSH 版本验证配置。 |
| SMTP relay 接受邮件不等于收件人收到或阅读。 | RFC 5321 [R25]：DATA 后 positive completion 将交付/转发责任交给接收 SMTP server。 | 下游 mail system、recipient mailbox policy 和垃圾箱规则在 Probing 控制之外。 |
| 告警邮件的分组/路由/抑制是成熟监控产品的一部分，不只是“调用 SMTP”。 | Prometheus Alertmanager concepts/configuration [R26]：dedup/group/routing/silence/inhibition、SMTP auth/TLS 与 timing config。 | 产品仅提取通知原则；实现仍按 Probing 自有 event/outbox contract。 |

## 14. 参考资料

所有网页在 2026-12-25 查阅。以下列出的官方事实只支持表格中相应主张。

### 探测、采集与安全

- **[R1] Prometheus architecture overview** — HTTP pull、service discovery/static targets、autonomous server：<https://prometheus.io/docs/introduction/overview/>
- **[R2] Prometheus multi-target exporter pattern** — target/module request、probe at vantage point：<https://prometheus.io/docs/guides/multi-target-exporter/>
- **[R3] Prometheus Blackbox Exporter README** — HTTP/HTTPS/DNS/TCP/ICMP/gRPC probes、success/timing 与 exporter 自身指标：<https://github.com/prometheus/blackbox_exporter>
- **[R4] Prometheus security model** — exporter/API endpoints 不应暴露给未经信任网络；target 参数/URL 能带来任意请求风险：<https://prometheus.io/docs/operating/security/>
- **[R5] OpenTelemetry Collector architecture** — receiver/processor/exporter pipeline：<https://opentelemetry.io/docs/collector/architecture/>
- **[R6] OpenTelemetry Collector configuration** — component/config validation 与 extensions：<https://opentelemetry.io/docs/collector/configuration/>
- **[R7] OpenTelemetry Collector resiliency** — queue/retry、WAL 和容量耗尽的丢失边界：<https://opentelemetry.io/docs/collector/resiliency/>
- **[R8] Netdata standalone deployment** — 独立 Agent 与 Cloud-connected 模式差异：<https://learn.netdata.cloud/docs/deployment-guides/standalone-deployment>
- **[R9] Netdata Parents** — Child→Parent 数据流与聚合职责：<https://learn.netdata.cloud/docs/deployment-guides/deployment-with-centralization-points>
- **[R10] Netdata Agent security and privacy** — telemetry/update/cloud 出站路径和 autonomous 模式：<https://learn.netdata.cloud/docs/security-and-privacy-design/netdata-agent>
- **[R11] Elastic Fleet reference** — Fleet 管理与策略控制面：<https://www.elastic.co/docs/reference/fleet>
- **[R12] Elastic standalone agent install** — 单 Agent 本地管理入口：<https://www.elastic.co/docs/reference/fleet/install-standalone-elastic-agent>
- **[R13] Elastic Agent health/policy/air-gapped** — 状态、策略以及受限网络下的 artifact/trust-material 管理：<https://www.elastic.co/docs/reference/fleet/agent-health-status> · <https://www.elastic.co/docs/reference/fleet/agent-policy> · <https://www.elastic.co/docs/reference/fleet/air-gapped>
- **[R14] Grafana Cloud Private Probes** — private probe 安装、注册、cluster、诊断与资源/网络文档入口：<https://grafana.com/docs/grafana-cloud/observe-and-act/testing/synthetic-monitoring/set-up/set-up-private-probes/>
- **[R15] Grafana private probe network/resource requirements**：<https://grafana.com/docs/grafana-cloud/observe-and-act/testing/synthetic-monitoring/set-up/set-up-private-probes/network-and-resource-requirements/>
- **[R16] Checkly Private Locations overview** — Agent 安装、检查指派、多 Agent 与 unavailable 行为：<https://www.checklyhq.com/docs/platform/private-locations/overview/>
- **[R17] Datadog Private Locations** — Worker pull tests/push results：<https://docs.datadoghq.com/synthetics/platform/private_locations/>
- **[R18] Datadog Private Locations configuration** — IP/critical-infrastructure allow/deny boundary：<https://docs.datadoghq.com/synthetics/platform/private_locations/configuration/>

### 更新安全

- **[R19] The Update Framework specification** — root/targets/snapshot/timestamp、签名/rollback/freeze 防护目标：<https://theupdateframework.github.io/specification/latest/>
- **[R20] TUF metadata roles** — hash/size、role keys、thresholds、metadata expiry：<https://theupdateframework.com/docs/metadata/>
- **[R21] TUF security overview**：<https://theupdateframework.io/docs/security/>
- **[R22] OpenBSD ssh(1) manual** — `-L` 在 SSH client 侧监听本地端口，并通过安全通道从 SSH server 一侧连接指定 host/port；显式 loopback bind 可限制本地访问范围：<https://man.openbsd.org/ssh.1>
- **[R23] OpenBSD sshd(8) authorized_keys** — `restrict`、`port-forwarding` 与 `permitopen` 可将 local forwarding 限到指定目标；用于本方案的 SSH key 还应禁用 shell/PTY/X11/agent forwarding：<https://man.openbsd.org/sshd.8>
- **[R24] OpenBSD sshd_config(5)** — `AllowTcpForwarding local` 仅允许 client-side local forwarding；`PermitOpen` 限制服务器侧目标 host/port：<https://man.openbsd.org/sshd_config.5>
- **[R25] RFC 5321: Simple Mail Transfer Protocol** — DATA 后 2yz completion 将交付或报告失败的责任交给接受邮件的 SMTP server；这不是对用户邮箱收件/阅读的确认：<https://www.rfc-editor.org/rfc/rfc5321>
- **[R26] Prometheus Alertmanager concepts and configuration** — 官方说明 notifications 的 deduplication/grouping/routing/silence/inhibition，以及 SMTP email receiver 的 sender/recipient/auth/TLS/timing 配置：<https://prometheus.io/docs/alerting/latest/alertmanager/> · <https://prometheus.io/docs/alerting/latest/configuration/>
- **[R27] MySQL secure deployment guide** — 远程 MySQL 连接需要明确 bind address、TLS 和账号/网络边界；这支持首版默认 Probe/MySQL 同机以减少额外网络配置，而不是把外部 MySQL 当作无成本依赖：<https://dev.mysql.com/doc/mysql-secure-deployment-guide/8.0/en/secure-deployment-secure-connections.html>
- **[R28] MySQL backup types / InnoDB backup** — 逻辑与物理备份有不同适用场景，备份文件生成不等于恢复已验证；安装责任必须包含实际恢复演练：<https://dev.mysql.com/doc/refman/8.4/en/backup-types.html> · <https://dev.mysql.com/doc/refman/8.4/en/innodb-backup.html>
- **[R29] SQLite WAL / network filesystem / isolation** — WAL 是同机协调模型，不应让 Client 或多主机直接访问网络文件；SQLite 只作为 Probe 本机单写者恢复 journal：<https://sqlite.org/wal.html> · <https://www.sqlite.org/useovernet.html> · <https://sqlite.org/isolation.html>
- **[R30] Prometheus Blackbox Exporter** — HTTP/HTTPS、DNS、TCP 等主动探测与自身指标；目标参数必须受控，避免把 Probe 暴露成任意 URL/SSRF 探测器：<https://github.com/prometheus/blackbox_exporter/blob/master/README.md> · <https://github.com/prometheus/blackbox_exporter/blob/master/CONFIGURATION.md>
- **[R31] Docker Engine security / Kubernetes RBAC good practices** — Docker daemon 控制权可能触及宿主机根目录；Kubernetes 权限应最小化，避免 wildcard、cluster-wide 绑定和 Secret 暴露，因此两者不进入默认首版 Provider：<https://docs.docker.com/engine/security/> · <https://kubernetes.io/docs/concepts/security/rbac-good-practices/>
- **[R32] OpenTelemetry Collector architecture** — receiver 可主动拉取或接收推送，说明主动探测和 AppEvent ingress 应是不同的授权/处理入口：<https://opentelemetry.io/docs/collector/architecture/> · <https://opentelemetry.io/docs/collector/configuration/>
- **[R33] Ollama FAQ / llama.cpp model formats and server** — 常见本地推理运行时将程序服务与模型文件分开管理，且默认可限制在 loopback；支持 Probe 采用独立签名模型包，而不是把大型权重塞进基础 `.deb`：<https://docs.ollama.com/faq> · <https://github.com/ggml-org/llama.cpp/blob/master/docs/models.md> · <https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md>
- **[R34] Microsoft MSIX package updates / App Installer overview / non-Store updates** — Package Name+Publisher 构成可更新的 package family；GitHub Release 中的 MSIX 本身不自动更新，App Installer 需要稳定 URI、可信签名和更高版本；应用可以通过 API 检查/排队更新：<https://learn.microsoft.com/en-us/windows/msix/app-package-updates> · <https://learn.microsoft.com/en-us/windows/msix/app-installer/app-installer-file-overview> · <https://learn.microsoft.com/en-us/windows/msix/non-store-developer-updates>
- **[R35] Microsoft App Installer auto-update and repair** — Windows 可以按启动/后台策略独立检查和应用更新，可能绕过 Probe-first 顺序；必须在 Client spike 中显式关闭或控制该行为：<https://learn.microsoft.com/en-us/windows/msix/app-installer/auto-update-and-repair--overview>
- **[R36] Microsoft code-signing options / Artifact Signing pricing / SignPath Foundation** — Store 由 Microsoft 重签；非 Store 可评估 Artifact Signing、OV CA 或开源 SignPath，但资格、价格和发布者身份要在首个公开 MSIX 前落实；自签仅适合测试：<https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/code-signing-options> · <https://azure.microsoft.com/en-us/pricing/details/artifact-signing/> · <https://signpath.org/terms.html>
- **[R37] Debian maintainer scripts / MySQL atomic DDL** — `.deb` 安装脚本必须支持非交互、失败和幂等；MySQL atomic DDL 不等于可事务回滚，二进制回滚不能假装 schema 已回滚：<https://www.debian.org/doc/debian-policy/ch-maintainerscripts.html> · <https://dev.mysql.com/doc/refman/8.4/en/atomic-ddl.html>
