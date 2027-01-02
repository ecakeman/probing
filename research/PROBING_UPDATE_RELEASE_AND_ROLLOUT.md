# Probing 更新发布与客户侧升级方案

**版本：** v1.8 首个组件 CI 检查
**日期：** 2026-12-28
**范围：** 覆盖 Probing 的 PR 验证、发布、更新提示、Windows Client 更新、Linux Probe 更新、失败恢复与旧包清理。
**状态：** 产品/架构评审基线；已认可的 v1 默认项作为冻结基线，剩余选择与工程验证分开登记；尚未实现。
**关联文档：** 产品范围、决策和整体验收见 [PROBING_PRODUCT_RESEARCH.md](PROBING_PRODUCT_RESEARCH.md) 第 11–12 节；本文维护交付流程及两端升级方案。
**决策索引：** 见 [PROBING_DECISION_REGISTER.md](PROBING_DECISION_REGISTER.md)，已冻结项和推荐默认不在本文重复提问。

## 1. 目标与结论

Probing 是公开源代码项目，产品由工作电脑上的 Windows Client 和客户服务器上的 Linux Probe 组成。发布流程通过 CI/CD 自动测试、构建、签名并发布两端包；Client 检查到适用版本后显示一个更新入口。用户点击并确认一次后，Client 协调 Probe 和 Client 更新，记录可恢复进度，成功后清理客户机器上的旧版本和暂存包。

发布端不连接客户网络、不承接客户业务任务，也不接收 Target、Observation、Episode 或诊断数据。更新包由 Client 主动下载，再通过客户已批准的 SSH `-L` 通道交给 Probe；LAN/VPN API 可作为后续传输选项。CI/CD 自动完成“代码到可发布版本”；客户机器上的安装、健康检查和恢复由 Probing 自己的更新协调器及 Probe 本机助手负责。

**已认可的 v1 基线：**

- 公开的 Probing GitHub 仓库使用 GitHub Actions 标准托管运行器；PR 做构建和测试，受保护版本标签触发发布流水线。
- 更新检查先使用 HTTPS feed；Client 启动、手动检查时以及运行期间每 12 小时检查。暂不把 SSE/WebSocket 作为首版依赖。
- 一个产品 release manifest 固定一组经过验证的 Client/Probe 版本，禁止盲目跟随 Probe 的 `latest`。
- Windows Client 用 MSIX/App Installer 的包更新机制；Linux Probe 由本机受限的 `probe-updater` 完成服务更新。
- Probe 更新成功并通过健康检查后立即删除旧本地版本；Probe 健康检查失败时先恢复旧版本，再清理失败新包。

以上为已认可的设计基线，不代表产品已经实现。

## 2. 范围和部署假设

| 项目 | v1 方案 | 状态/说明 |
|---|---|---|
| 产品代码 | 公开 Probing 仓库，包括 Client 与 Probe 组件 | 已确认公开/开源；Apache-2.0 + DCO 已认可 |
| Client | Windows 11 x64；MSIX/App Installer | OS 与首发架构方向已认可；桌面技术栈和签名身份需落实 |
| Probe | Ubuntu 24.04 LTS amd64 起；systemd 常驻服务 | Ubuntu 24+ 方向已确认；24.04 LTS 为最低基线，后续 Ubuntu LTS 经 CI/升级验证后纳入支持，不承诺所有 interim 版本（已认可） |
| 业务数据 | 客户控制的 MySQL；不进入发布端 | 更新不改写业务记录；数据库迁移须兼容策略 |
| 网络方向 | Client 主动 HTTPS 获取版本信息/包；v1 通过 SSH `-L` 连接 Probe | 发布服务无入站客户网络权限；LAN/VPN 直连留作后续 |
| 更新发起 | 用户点击“更新”并确认；确认后自动执行步骤 | 已确认交互方向；是否允许企业管理员另设强制更新策略不在 v1 范围 |
| Linux 初装与升级 | `.deb` 安装 Probe 服务、固定更新助手和系统集成；每版完整 Probe `.deb` 由 Client 传入，助手验证签名 metadata 和包摘要后调用 Debian 包管理流程安装 | 复用 Ubuntu 包安装规范；升级临时暂存一份当前旧 `.deb` 供失败恢复，健康成功后立即清理 |
| 包下载 | 初版完整安装包，不做 delta patch | 降低更新组合和恢复复杂度 |

## 3. 组件和信任边界

~~~mermaid
flowchart LR
  SRC[公开 Probing 仓库] --> CI[GitHub Actions<br/>Windows 与 Linux 构建/测试]
  CI --> REL[签名产品 release metadata 与包]
  REL --> META[小型签名更新 metadata<br/>静态 HTTPS feed]
  REL --> HOST[GitHub Releases<br/>版本化安装包]
  META --> C
  HOST --> C[Windows Client<br/>Update Coordinator]
  C -->|SSH -L v1<br/>固定更新 API + 包传输| U[Linux Probe<br/>probe-updater]
  C -->|Windows MSIX/App Installer 更新| C
  U --> P[Probe runtime]
  P --> DB[(客户 MySQL)]
~~~

- **GitHub Actions** 负责代码变更验证和构建流水线。CI runner 不是客户运行环境，也不安装到 Probe。
- **Release metadata/manifest** 说明该产品版本包含哪些组件、哪些系统可安装、兼容范围、下载位置、长度、摘要和签名。它不是安装脚本。
- **Artifact hosting** 建议版本化安装包放公开 GitHub Releases；小型签名 channel metadata 放静态 HTTPS feed。GitHub Pages 可用于公开试点的 metadata（官方说明为每月 100 GB 软带宽限额，并声明不用于主要面向商业交易或 SaaS 的免费托管）；若客户量增长或商业分发边界不明确，改用专用对象存储/CDN。安装包仍从 Releases/CDN 分发，业务服务器不承载下载流量。
- **Client Update Coordinator** 是一键更新的流程拥有者。它持久化操作状态，控制组件顺序，不能执行任意远程 shell。
- **Probe updater** 在客户服务器本机运行，具有切换 Probe 版本和重启 systemd 服务所需的最小权限；SSH 身份只可访问固定 Probe 更新接口，不获得通用 root shell。
- **Probe 主进程** 用专用非 root 用户运行。业务配置、秘密引用、恢复状态和 MySQL 记录都在程序版本目录之外。

## 4. CI/CD 发布流程

### 4.1 普通提交与 PR

**Phase 0 治理变更**：空仓库只允许一次初始化。之后走 GitHub Issue → 关联短期分支 → PR → 三文档同步检查 → 独立复核 → 合入 main → 默认分支复验。每次变更按决策登记表 §5、§6 留证据，验收对应产品 §11.5。CI 仅授予只读内容权限。尚无组件时只验文档和工作流；已有组件时按 §4.1.1 复验。禁止发布。缺产品构建命令时必须阻止业务改动通过，不能用空任务占位。

**任务与分支**：按决策表 §5 查重并登记 Issue，技术前置满足后再从本次实际基线创建关联分支。新 PR 正文引用 Issue 编号或链接，列出直接基线和必要依赖。历史任务在 Issue 内关联已有成果，不重建分支、重发 PR 或改写历史。独立复核人核对这些对应关系；文档 CI 不验证 GitHub 上的关联状态。

**实际合并条件**（F-06、F-11）：

- [main 规则](https://github.com/ecakeman/probing/rules/30691723) 要求 PR 与最新基线同步，解决全部评审讨论，并由 GitHub Actions 提供 `Document contract (ubuntu-24.04)` 与 `Document contract (windows-2025)` 两个成功结果。禁止删除或强推 main。单维护者期间独立复核记录写进 PR，由项目负责人检查并决定合入；平台不代替人工判断。
- [工作流](../.github/workflows/ci.yml) 在 PR 上用基线规则检查真实分支提交、用候选规则检查合并结果；main 推送后对照前一版本复验。两端都运行 [提交差异回归用例](../.github/test_docs.py)。本地在仓库根目录执行 `python3 -I .github/test_docs.py`；提交后执行 `python3 -I .github/check_docs.py BASE HEAD`（BASE 为同步后的目标提交，通常是 `origin/main`）。检查失败时修正同一条记录并重跑；基线已更新则先保留上游历史再追加自己的记录。
- [版本标签规则](https://github.com/ecakeman/probing/rules/30691890) 禁止改写、删除已有 `v*` 标签。当前没有发包工作流，也没有授予签名或部署权限。启用 §4.2 前还需限定版本标签创建者、验证标签指向已验收的 main 提交并配置稳定通道批准人。

**组件开发**：每个组件先接入真实的构建和测试，再放行对应改动。项目负责人统一审阅处理 PR，开发执行者只提交分支和跟进 CI；禁止代为合并、代请合并、自动合并、入队、直推主线或进入 CD。若操作将自动合并或触发部署、发布，操作前停止。

1. PR 工作流在 GitHub 托管的 Windows 与 Linux runner 上完成 lint、单元测试、构建及必要的集成测试；首发只测试 Windows 11 x64 与 Ubuntu 24.04 LTS amd64。
2. 这类工作流不发布稳定包，不取得正式 release signing key，也不取得客户环境凭据。
3. PR merge 后仍执行默认分支验证。构建脚本应可在本地和 CI 重现，避免把业务构建逻辑只藏在供应商特定工作流里。
4. P1-E 组件归档验收在 Ubuntu 的禁网构建入口使用私有临时回环 TLS 证书，验证主机信任库和 IP 身份、连接至正常 TLS close 的单一总时限、取消和资源回收；关闭超时按已裁定选项 A 作为 UNAVAILABLE。证书及私钥不得进入归档、日志或仓库。

公开仓库的标准 GitHub-hosted runner 当前对公开仓库免费。Release 文件的存储和下载量受托管平台政策约束，不能把“runner 免费”理解成所有 CDN 流量都没有成本。

#### 4.1.1 Probe 组件 CI 与依赖 PR

项目负责人已授权按产品 §10 连续开发。P1-A 的规则已在 main 复验。P1-B/C/D/E 各自交付，沿用双平台检查和独审，不能把预验冒充主线验收。

- P1-A 要求完整的 `probe/src/{__main__,config,capabilities,diagnose}.py` 与 `probe/tests/test_probe.py`，同一实现 PR 可同步三份文档和 README，不能混改治理文件。A 只用 Python 3.12 标准库，无依赖安装。由 alert 负责，bot8 独立复核。
- Ubuntu 24.04 amd64 必需检查运行 `/usr/bin/python3.12 -I .github/check_docs.py BASE HEAD --probe`（本地复跑命令；CI 用对应基线及合并结果 SHA）。无 Probe 时只报告规则验证；存在时即使只改文档也从提交提取源码，检查语法、编译警告和静态导入，再用 zipapp 构建临时 `probe.pyz`。不发布构建产物。
- 检查器显式使用 UTF-8 输出验收编号。对产物执行 unittest（从发现测试到退出，警告按错误处理，测试和自检进程的标准错误须为空），必须发现并执行全部测试，零测试、跳过、预期失败、错误、超时或提前退出都不算成功。运行 `python3.12 -I -S -B -Werror probe.pyz diagnose --json`，无配置时本机自检成功返回 `status=ok`，`checks` 中 mysql 和 smtp 均为 `not_configured`。构建或任一步失败均阻断 Ubuntu 必需检查。Windows runner 只验证文档和范围，不运行 Probe；P1-E Probe runtime 证据仅适用于 F-03 指定的 Ubuntu 24.04 LTS amd64，不代表 Windows 或 arm64 Probe runtime。
- P1-B 在 A 上要求完整的 `probe/src/{runtime,scheduler,http_provider,storage}.py` 和 `probe/tests/{test_runtime,test_http,test_storage,test_mysql}.py`。P1-C 再要求 `probe/src/journal.py` 与 `probe/tests/{test_journal,test_replay}.py`。P1-D 仅新增 `probe/src/health.py` 和 `probe/tests/test_health.py`。P1-E 仅新增 `probe/src/https_provider.py` 和 `probe/tests/test_https.py`。各批单独登记，拒绝越级、整批删除、文件缺失、混改治理以及任一测试文件零发现。
- 按交付顺序从文件列表推导前置条件。D 的直接基线必须已有完整 A/B/C；同一个 PR 补 C 并新增 D 或移除旧批次都须拒绝。D 和此前各批一样，规则 PR 只验证检查器和现有归档；D 实现 PR 必须通过健康测试和真实 HTTP、MySQL 断库恢复，并保留离线自检。
- E 的直接基线必须已有完整 A/B/C/D。上述两个路径限定 E 首次交付时新增的文件。检查器允许修改已纳管的 Probe 源码和测试，拒绝同批补 D/E、跳过前序、缺依据、缺件、额外新增文件、空测试、删批或混改治理。例如 `probe/src/health.py` 已由 D 纳管，修改该文件能通过路径检查。独立复核须按产品 §10.2、§10.3 核对改动是否为 HTTPS 观测所需。
- P0 规则 PR 复验真实 D 归档与离线自检。P1-E 实现 PR 按产品 §10.3 与 §11.1–2 验真实回环 HTTPS 和隔离 MySQL，包括可信测试 CA 路径下 200/503、实际 OpenSSL 编译系统 CA 路径、子进程分别注入 `SSL_CERT_FILE` 和 `SSL_CERT_DIR` 的拒绝、错误信任与 IP 身份、握手失败/停滞、读取截止、正常 TLS close 及仅 close 超时、取消、响应上限、并发和无敏感泄露。隔离 MySQL 对照 HTTP 原计划同 revision/hash 重启、同 revision 更换 Provider 时零 GET、三张受影响表逐列逐行不变，以及 HTTPS 断库补交和双唯一键核账。关闭超时按选项 A 记 UNAVAILABLE 并保留最近有效状态；单测另保留正常 close 成功路径。临时测试证书与密钥不得进入归档或仓库。
- 从 B 起，归档额外包含按 SHA-256 锁定的 PyMySQL 1.2.4 纯 Python wheel。Ubuntu 检查按镜像摘要启动一次性 MySQL 8.4，禁用网络，仅通过临时 Unix socket 和专用测试账号验证，退出清理。无需宿主机数据库或全局安装依赖。B 要验证启动断库时不启动调度或产出样本；运行中断库单独呈现 DB_DEGRADED；相同有效 revision/hash 经 MySQL 确认激活后恢复本版已提交目标历史、从该 Probe 跨 revision 的已提交最高序号续号。还覆盖真实回环 HTTP、提交前失败、提交后回执丢失、同内容幂等与双唯一键冲突；`committed=false` 代表未获确认，不能当作事务回滚或跨重启恢复承诺。B 不提供持久 recovery journal。C 另验私有 SQLite 单写者在线/重启恢复、双侧游标取较大（含空队领先）、精确 ACK、重放中断、冲突阻断、满额/TTL 缺口、停机入队与 ACK 迟报失败；异内容冲突须持久阻断队首并阻止 TTL、重启或换 revision 绕过，失败回退保留 journal 主文件、旁文件、游标、阻断标记和 gap，不能直接降级。C 的故障注入还须分别覆盖首次冲突 UPDATE 或 COMMIT 与旁文件同时失败、原位故障位写入失败仍尝试旁证、保护文件丢失或错配、阻断 INSERT 与真实 COMMIT 拒绝、完整旁文件字节但文件同步失败、目录同步失败、已有旁文件及 FileExists 不匹配、过 TTL 换 revision 冷启动，证明新激活与队尾交付均被阻止。交付保护先于 MySQL，完成凭据后于表提交和全部必要同步；未知/失败状态保留原始证据并报可能缺口。旁证布尔、浮点或解码后重复字段不得判为完整阻断。核对冷启重写仅一次报告原 ID、序号与原版本，只读确认不重写；已获数据库确认后本机 ACK 失败不得报数据库退化。A 退避期间入队的 B 先报未确认，A 只读核清或重提后，B 无需查证、仅写入一次。文本与 JSON 须按原 ID、序号和版本区分首次写入、只读确认和补交，每条仅报一次成功。双目标交错时分别注入 ACK、统计或两者故障，保留首错、各自回执与未清原件。实库回归在 MySQL COMMIT 与本机 ACK 之间保留受控边界，以两个唯一键逐项核对原 UUID、序号、13 字段和本机精确 ACK，重启后只读核验未决交付并验证下一序号；回滚、数据库关闭及连接退出失败不能遮蔽已识别冲突。缺驱动、库未就绪、用例未通过都阻断检查。
- 需要回退时，未引入产品文件可另提 P0 PR 恢复旧规则；引入后先停止新调度并收尾在途数据库事务，保留活动 revision/hash、MySQL 已确认观测及状态，按 schema/版本兼容性修复或回退；二进制回退不回滚数据库。B 未确认写入与游标不保证跨重启保留。若更高版本已写入恢复日志，须完整保留日志主/旁文件、-guard、队列、游标和缺口状态；核对原 Probe、数据库及日志后以较高游标续号，原 ID/内容幂等重放并只在 MySQL 确认后清理；未核清时不得降到 B。遇全部记账通道拒写，须禁自动拉起，保全原目录、队首、游标及告警。无痕时不能靠冷启动判定冲突；恢复并核验介质后，按两种唯一键、原件和审计记录人工对账，明确处置和缺口后才可恢复，勿用空文件补建在途凭据。禁止直接删除整个组件以跳过检查；首次交付若必须整体撤回，先独立审查专门的撤回规则。

1. **核对范围**。依据决策登记表 §5 和产品 §11.5，分清既定计划与待决范围，保留实现的技术前置。
2. **先提交规则 PR（P0）**。仅改治理与文档，固定文件、阶段、工具链和验收；保留两项必需检查、基线与候选验证及拒绝用例。复验已有组件，新增规则不算新增组件验收。
3. **再提交实现 PR**。无依赖时从最新 main 开始。依赖尚未合入时，以已自测、独审并通过 CI 的直接前序分支为目标，记录提交和依赖关系，每层仅追加自己的同步记录。工作流覆盖 main、`ci/probe-*`、`feat/probe-*` 目标的 PR（含更改目标）。每层验证真实分支头与拟合入结果，失败回原分支修复。规则和实现分别提交，不能捆绑。
4. **按证据交接**。记录实际运行、失败路径、独审和回退。依赖分支只做预验；前序由项目负责人处理且 main 复验成功后，确认后续 PR 目标为最新 main，同步基线、复核实际差异并重跑双端检查，才可作为主线合入依据。若前序变化须逐层重验。复验失败暂停依赖项，修复或另提回退 PR，保留同步历史、MySQL 已提交业务记录和实际持久化的恢复材料；不把进程内未确认计数或游标视为跨重启可保留。

### 4.2 正式版本发布

对受保护的 `vX.Y.Z` tag 执行 release pipeline。标签只产生候选 release；完成验证后，初期仅项目 owner 可明确批准 stable 发布：

1. 从该 tag 构建 Windows Client MSIX 和 Linux Probe `.deb`。
2. 在目标 runner 上执行完整测试；Linux 包的系统服务、更新助手和目录布局在目标 Ubuntu LTS 基线上验证。
3. 生成每个包的大小与 SHA-256，记录平台/架构、版本和协议范围。
4. Windows MSIX 使用固定且可续期的发布者代码签名身份；产品更新元数据使用 TUF-compatible metadata/signature。TUF root key 离线保管，CI 仅获用途和期限受限的 release signing credential；日常 PR 流程无权签正式发布。
5. 先发布候选版本；完成组合测试并通过发布批准后，再将稳定 feed 指向该不可变 release。
6. 发布后不得原地替换相同 release ID 对应的文件。撤回版本应发布撤回/新 metadata，而不是悄悄换包。

每份产品 release manifest 至少包含：`release_id`、channel、创建/过期时间、撤回状态、Client 与 Probe 的版本/平台/架构、artifact URL、size、SHA-256、签名 key id、最低可升级版本、Client-Probe 协议兼容范围、数据库 schema 能力要求和 release notes。客户端必须校验签名、过期/撤回状态、版本单调性、平台、兼容范围、size 和 digest；不能只因为包来自 GitHub/CDN 就信任。

**F-08 是发布前提。** 必须使用维护中的 TUF 兼容实现和标准 metadata，验证根信任、密钥轮换、撤销、版本和到期策略。当前技术栈缺合适 verifier 时，改选兼容实现或阻断发布，不得退回简化清单。

## 5. 客户侧发现和一键更新

### 5.0 首次安装与配对前置

**v1 推荐路径是客户管理员在 Probe 主机上一次性安装并授权。** Client 可以下载并验签初始 `.deb`，但 SSH `-L` 只把 Client 连接到已经运行的 Probe loopback API，不会安装 `.deb`；首次安装前也不存在 root-owned `probe-updater`，所以不能把隧道当成首装提权机制。管理员在 Probe 主机执行签名包安装并允许 systemd 启动服务后，Client 再核验 Probe host-key、完成一次设备配对并创建受限 Probing SSH 身份。

初始包仍使用与更新相同的信任根：Client 以 TUF metadata 验证发布者、包摘要、平台和版本；Probe 安装完成后写入当前 release ID 与 `.deb` digest，后续用于验证临时回滚包。受限 SSH 身份只允许 `-L` 到固定 Probe loopback API；禁止通用 shell、PTY、agent/X11 forwarding，并由 Probe API 做独立身份、授权、限流和审计。不要保存客户 SSH 管理密码/私钥。

若未来要求 Client 自动首装，必须另做一次性 bootstrap 授权：管理员明确批准一个固定安装操作，远端只接受固定参数和已验签包，安装后立即撤销 bootstrap 权限；不得复用业务 tunnel 或发放通用 root key。该路径不是 v1 默认路径。

### 5.1 发现可用更新

Client 在启动、用户手动检查以及运行期间每 12 小时通过 HTTPS 读取稳定 feed。Client 在本机按已安装版本、平台、channel 和协议筛选静态 feed，不向厂商登记实例或上传当前版本清单。只有 manifest 验签成功、没有撤回/过期、两端均兼容时才显示“更新可用”。

首版不依赖实时 push。若以后有“发布后立即出现按钮”的产品要求，可让 Client 主动建立 SSE 长连接只接收 `UPDATE_AVAILABLE(release_id)` 提示；Client 仍必须重新读 HTTPS feed 并验签，SSE 事件不启动下载或安装。

Feed 不可达时当前 Client 和 Probe 继续正常运行，Client 显示“暂时无法检查更新”，不阻塞业务。

### 5.2 用户确认后的步骤

1. 用户在 Client 点击更新并确认本次版本和维护影响。Client 创建持久的 `operation_id` 与 journal。
2. Client 下载 Client 更新包、新 Probe `.deb`，以及用于当前升级窗口失败恢复的当前 Probe 版本 `.deb` 到本机 staging；校验 TUF metadata/签名、大小、摘要、OS/架构和版本兼容性。当前 Probe `.deb` 的摘要需与本机已验证安装记录中的 release ID/hash 相符。未完全验证前不安装任何组件。
3. Client 通过已配对并校验 host key 的 SSH `-L` 连接，调用 Probe 固定更新 API，传送新旧两份 Probe `.deb` 以及新包签名 metadata。Probe updater 自己再次检查新包授权/摘要和旧包本机信任摘要，不信任 Client 单方报告。
4. Probe 停止接收新的 Scheduled Check/Evidence Request/Diagnosis Run；等待正在执行的操作在 deadline 内完成或达到恢复点。单节点 Probe 更新期间的采样空档要在界面显示。
5. Probe updater 暂存当前旧 `.deb` 和新 `.deb`，确认本机磁盘空间、TUF metadata、包摘要和 schema 能力有效后，通过固定 Debian package manager 安装流程升级。包维护脚本必须幂等、保留客户配置；helper 控制 Probe 的 drain、stop、start。
6. Probe 执行 readiness 验收：进程存活、受限 API 可握手、MySQL 可达、active config/schema 能力正确、scheduler 只启动一次、恢复游标/outbox 可读取。通过后 Probe 更新阶段成功，立即删除暂存的旧 `.deb` 与新包 staging；失败则用暂存旧 `.deb` 恢复并确认服务健康，再删除失败的新 `.deb` 与 staging。
7. Probe 阶段成功后，Client 才调用 Windows MSIX/App Installer 更新机制安装 Client。操作状态必须先写到 app package 外的用户数据目录，Client 退出后更新由 Windows 完成。App Installer 的自动后台/启动更新必须在技术 spike 中关闭或改为仅由协调器触发；否则 Windows 可能绕过 Probe-first 顺序自行更新 Client。
8. 新 Client 启动后读取 journal，重新连接 Probe，确认组件版本和协议后将操作标记为成功；用户界面显示完整或部分结果。

### 5.3 Linux Probe 安装布局和权限

~~~text
/usr/bin/probing                        # 当前 Probe 可执行文件，由 `.deb` 管理
/usr/lib/systemd/system/probing.service # systemd unit，由 `.deb` 管理
/usr/libexec/probing/probe-updater      # root-owned、受限更新助手，由 `.deb` 管理
/etc/probing/                           # 本机配置和秘密引用；升级保留客户修改
/var/lib/probing/update/                # update journal + 当前已验证 release ID/hash
/var/cache/probing-updater/             # 新包和暂存的唯一旧 `.deb`；结案后清理
/var/log/probing/ 或 systemd journal    # 日志
~~~

Probe 更新成功后由 Debian package manager 管理的活动程序文件只保留当前包版本；回滚用的旧 `.deb` 仅在健康检查窗口暂存，不长期堆积。升级操作需实测 package maintainer scripts、服务启停与 helper 的交互；脚本必须幂等并保留本机配置。helper 只调用固定 package manager/服务操作，不能把 API 请求拼成任意 shell 命令。

Probe API 主进程以 `probing` 非 root 用户运行；建议通过 root-owned Unix socket 向 helper 发送定型 operation 请求，helper 校验本地 peer 身份、operation ID、release metadata 和包摘要后才执行固定的 package manager/service 操作。网络用户不能直接访问 socket，也不能传任意路径或命令。该 IPC 设计应单独做安全审查。

客户 MySQL 保存产品业务数据，不属于可清理的包文件。Updater 只接受固定操作 ID、release ID、签名包和有限字段；拒绝任意 shell、脚本、任意 URL、模型生成命令和越权目标。

### 5.4 Windows Client 更新

Client 以 MSIX/App Installer 包分发。协调器在 Probe 成功后以应用代码请求 Windows 包更新机制应用新 MSIX；不要手动覆盖或删除 Windows 管理的受保护安装目录。Client 的更新 journal 放在 package 外的用户数据目录，使 Client 进程退出再启动后可继续核对。Windows 对旧包文件的保留/回收由系统包管理机制控制；Probing 不保留额外的私有版本副本。若产品要求“更新成功瞬间必须清除 Windows 所有旧包文件”，需在目标 Windows 版本上专项验证，不能用删除受保护文件的方式实现。

## 6. 更新状态、幂等和两端兼容

产品级状态建议为：

~~~text
AVAILABLE -> USER_ACCEPTED -> DOWNLOADING -> VERIFIED
  -> PROBE_DRAINING -> PROBE_INSTALLING -> PROBE_HEALTH_CHECK
  -> PROBE_SUCCEEDED -> CLIENT_INSTALL_QUEUED -> CLIENT_RESTARTING
  -> RECONCILING -> SUCCEEDED
~~~

失败状态包括 `FAILED_RETRYABLE`、`PROBE_ROLLED_BACK` 和 `PARTIAL_CLIENT_PENDING`。Client/Probe 用 `operation_id + component + monotonic sequence` 保证重复请求、重连和启动恢复幂等；重复提交返回已有操作，不启动第二份安装。

两台机器不可能通过本方案实现同一个原子提交。顺序固定为 **Probe 先更新，Client 后更新**，以便更新 Probe 时旧 Client 仍可显示进度和触发恢复。每个产品 release 必须经过显式兼容矩阵验证：至少保证 `Client_n` 与 `Client_(n-1)` 都能管理 `Probe_n`，并将协议版本范围写进 manifest；若没有支持的过渡组合，不能向该安装展示更新。CI 必须覆盖这组 2×2 组合；N-1 是产品支持承诺，不是二进制自然属性。

Probe 新版本不可逆数据库迁移不能靠回切二进制来假装回滚。v1 migration 应采用 expand/contract 或保持旧版可读的兼容策略；超过能力范围时拒绝更新，并在 release manifest 说明需要的 schema。

## 7. 故障行为与恢复

| 故障 | 客户侧行为 |
|---|---|
| Feed/CDN 不可达 | 当前版本继续服务；Client 允许手动/下次重试检查 |
| 清单过期、撤回、签名无效或 digest 不符 | 不显示或撤销该 offer；拒绝安装并记录错误码 |
| 下载中断 | 保留 journal，可续传；过期/取消操作在确认后清理 staging |
| SSH 断开，尚未开始安装 Probe | Probe 保持旧版本运行；Client 保留可重试状态 |
| Probe 排空超时或安装前置检查失败 | 不停服务或恢复旧版；不开始 Client 自更新 |
| Probe 新版启动/健康检查失败 | updater 切回旧版本、重启并报告回滚；清理失败新包和 staging |
| Client 更新失败但 Probe 已成功 | 保留 Probe 新版；报告部分完成，旧 Client 必须在兼容矩阵内可继续管理，新 Client 可重试 |
| Client/主机断电或进程崩溃 | 重启后读取本机 journal 与 Probe 操作状态，继续、回滚或报告人工处理状态，不重启重复操作 |
| MySQL schema 不能兼容 | preflight 阻止替换；已应用迁移不可声称可自动回滚 |

客户侧不能被更新端遥测带走业务数据。若以后需要最小 update status 上报，只包含 operation ID、组件、版本、阶段、错误码、时间和随机安装 ID，并在产品中单独披露。v1 不上报任何更新状态，由 Client 在客户侧展示结果。

## 8. 旧版本和暂存包清理策略

| 结果 | Probe 本机 | Client 本机 |
|---|---|---|
| Probe 健康检查成功 | 立即删除暂存旧 `.deb`、新包 staging 与下载副本；dpkg 只管理当前 Probe 版本 | Client 继续执行 MSIX 更新；MSIX/App Installer 管理包版本，不手动操作 Windows 受保护目录 |
| Probe 验收失败 | 先重装暂存旧 `.deb` 并确认服务恢复，再删除失败 `.deb` 与 staging | 不继续自更新；保留可重试 journal |
| 操作中断 | journal reconciliation 前不删除当前操作需要的文件；无法继续时先恢复/明确失败，再删 orphan staging | 同样先恢复操作状态，再清理过期 staging |
| 用户取消（安装尚未开始） | 删除 staging，不改变当前已安装 Probe | 删除下载副本，更新 offer 仍可再次发起 |

Probe 健康检查通过后不永久保留可回退版本。为在本次 Probe 升级窗口内支持回滚，Client 会从发布端额外下载当前 Probe 版本的 `.deb`，并依据 TUF metadata 与本机安装时记录的 release ID/digest 验证，连同新版包一起传到 Probe；健康检查成功后 Probe 立即删除旧包和 staging，这会暂时增加一次旧包下载流量。若之后 Client 更新失败，Probe 保持新版本运行，要求已发布版本兼容旧 Client；不会因 Client 失败而把 Probe 降回旧版。若较晚才发现 Probe 回归问题，需从发布端重新下载之前验证过的版本。发布存储保留旧 release 供修复/再安装，不构成客户主机上的旧版本堆积。

## 9. 安全、隐私与运行边界

- Windows MSIX 由固定 Windows 发布者身份签名；Linux `.deb` 由 TUF 签名 metadata 绑定确切包的长度和 digest，防止 CDN/镜像被替换。Probe 安装 `.deb` 前由 helper 验 TUF metadata 和包摘要。
- GitHub Actions public PR workflow 不持有正式发布密钥。仅受保护 tag/release environment 获得发布权限；优先将根密钥离线或放入独立签名服务，短期凭据限制作用域。
- 更新服务不向客户主机发起入站连接；Client 主动 HTTPS 获取、主动 SSH 到 Probe。网络条件由客户提供；软件不宣称 SSH 能穿透不存在的路由/NAT。
- SSH 账号不提供通用 shell/PTY/agent/X11 forwarding，只允许必要的 Probe API 转发。Probe API 仍做独立身份、授权、限流、operation idempotency 与审计。
- Client/Probe 的更新状态与 Episode、DiagnosisRun、task receipt 等业务状态分离。更新不生成新业务任务、不改写业务数据。
- 更新检查会向托管方暴露必要的网络元数据（如 IP、请求时间、channel 和包路径）；不上传 Target、观察数据、报告、提示词、知识库片段或 SMTP 内容。

## 10. 验收门槛

进入正式发布前至少验证以下场景：

1. 公开仓库的 PR CI 在 Windows 与 Ubuntu 24.04 上构建并测试；托管 Windows Server runner 不代替真实 Windows 11 x64 安装、重启和回滚验收。另须在 Ubuntu 24.04 LTS amd64 验证安装与服务；正式 release 只由受保护的 tag 流程发布。
2. 伪造签名、错误 digest、截断包、过期/撤回清单、降级版本和不兼容协议均被拒绝。
3. Probe 正常升级、排空超时、SSH 断开、Probe 重启失败、Client 更新失败和主机断电后恢复均有确定状态。
4. Probe 更新成功后暂存旧 `.deb` 与 staging 被清理；失败回滚保留可运行旧版且移除失败新版；重复请求不产生重复安装；`.deb` maintainer scripts 幂等且保留配置。
5. 更新过程中 MySQL 业务数据、Episode、诊断记录与 notification outbox 不被删除或当成更新完成。
6. 通过客户网络抓取/审计确认厂商出站请求只包含更新所需信息，不包含业务数据。

## 11. 实施次序

1. 以已定的 Ubuntu 24.04 LTS amd64 和 Windows 11 x64 为首发 CI/打包目标；补齐 Windows 发布者法律身份、Client 桌面技术栈及更新密钥管理决策。后续 Ubuntu LTS/架构按验证结果扩展，不重开首发 OS 选择。
2. 在公开仓库建立无签名密钥的 PR CI：Linux/Windows build、单测、静态检查。
3. 增加受保护 release pipeline：打包、签名、生成 manifest、发布候选和稳定版本。
4. 实现 Client feed verifier、更新 journal、下载/staging 和状态 UI。
5. 实现 Probe 固定更新 API 与本机 helper，先覆盖同版本回滚、断电恢复、清理。
6. 接入 MSIX 应用发起更新及启动后 reconcile；做真实 Windows + Ubuntu LTS 端到端演练。
7. 验收阶段只支持完整包、HTTPS 检查和手动确认；通过后再评估 SSE、delta package 或自动安装策略。

## 12. 参考资料

- GitHub Actions 公开/私有仓库计费说明：<https://docs.github.com/en/actions/concepts/billing-and-usage>
- GitHub-hosted runners：<https://docs.github.com/en/actions/reference/runners/github-hosted-runners>
- GitHub Actions self-hosted runner 安全说明：<https://docs.github.com/en/actions/reference/security/secure-use>
- GitHub Actions 发布构建产物到 GitHub Releases 的官方示例：<https://docs.github.com/en/actions/tutorials/build-and-test-code/rust>
- GitHub Pages 的可用计划和使用限制：<https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits>
- Debian Policy Manual：maintainer scripts 与配置文件行为：<https://www.debian.org/doc/debian-policy/>
- Microsoft：从代码发起非 Store MSIX 更新：<https://learn.microsoft.com/en-us/windows/msix/app-installer/non-store-developer-updates>
- Microsoft：App Installer 更新设置：<https://learn.microsoft.com/en-us/windows/msix/app-installer/update-settings>
- Microsoft：Windows 非 Store 签名选项、Artifact Signing 价格与快速入门：<https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/code-signing-options> · <https://azure.microsoft.com/en-us/pricing/details/artifact-signing/> · <https://learn.microsoft.com/en-us/azure/artifact-signing/quickstart>
- SignPath Foundation OSS 条件：<https://signpath.org/terms.html>
- Microsoft：App Installer 自动更新/修复行为：<https://learn.microsoft.com/en-us/windows/msix/app-installer/auto-update-and-repair--overview>
- The Update Framework specification：<https://theupdateframework.github.io/specification/latest/>
- OpenBSD `ssh(1)`、`sshd(8)` 和 `sshd_config(5)`：<https://man.openbsd.org/ssh.1>、<https://man.openbsd.org/sshd.8>、<https://man.openbsd.org/sshd_config.5>
- Apache License 2.0 official text：<https://www.apache.org/licenses/LICENSE-2.0>
- Developer Certificate of Origin 1.1：<https://developercertificate.org/>

## 13. 决策状态与剩余事项

### 13.1 已认可的 v1 默认项

产品负责人在 2026-12-26 认可上一版建议后，以下作为 Probing v1 基线，不再列为待决策：

| 事项 | 当前基线 | 备注 |
|---|---|---|
| 项目和 OS | 公开 Probing 项目；Windows 11 Client、Ubuntu 24+ Probe | 首发 Windows x64、Ubuntu 24.04 LTS amd64；后续 Ubuntu LTS 经验证再支持 |
| 开源 | Apache-2.0 + DCO | 开源源代码、release metadata 和安装包建议公开下载 |
| CI/CD | GitHub Actions 托管 Windows/Linux runner | PR 构建测试；受保护 tag 生成候选；stable 需人工批准 |
| 发布存储 | GitHub Releases 放版本化 Client/Probe 包；小型签名 feed 静态 HTTPS 托管 | GitHub Pages 先做公开试点；若条款、流量或商业分发需求不适合，迁对象存储/CDN |
| 客户侧检查 | HTTPS feed；启动、手动及 12 小时周期检查 | v1 不做 SSE/WebSocket |
| 用户体验 | 用户点击并确认一次，之后步骤自动执行 | 不做静默/无人值守安装 |
| Probe 传输 | SSH `-L` 为 v1 唯一正式路径 | LAN/VPN 直连后续评估 |
| Linux 安装 | Ubuntu `.deb` + systemd + 固定受限 helper | 不先维护独立 APT 仓库；完整包，不做 delta |
| Windows 更新 | MSIX/App Installer | 实现前通过技术 spike 验证客户端框架与更新/验签方案 |
| 更新顺序和清理 | Probe 先更新、健康验收成功后删暂存旧包，再更新 Client | Probe 验收失败先恢复旧 `.deb`；两端过渡版本必须兼容 |
| 更新数据边界 | 客户业务数据留在客户侧；厂商服务只发软件更新 | v1 不上传业务数据或更新状态遥测 |
| 稳定发布批准 | 受保护 tag 先生成候选，初期由项目 owner 批准 stable promotion | 多人维护后再评估是否增加双人审批 |

### 13.2 实现前需要落档的事项（推荐默认与事实依赖）

| 事项 | 推荐默认 | 落档内容 / 验证 | 时间点 |
|---|---|---|---|
| 首次安装权限体验 | **v1 默认：** 客户管理员在 Probe 主机手动安装并授权签名 `.deb`，然后 Client 配对；SSH `-L` 只用于后续 API/更新，不能承担首次 root 安装。自动首装另做一次性 bootstrap 设计 | 这是安全边界决定的实现默认；只有以后坚持自动首装时，才需要另立 bootstrap 评审，固定操作、凭据生命周期和失败恢复 | 首装向导和权限模型实现前 |
| 代码签名发布者身份 | **工程建议：** 若有组织法律实体，优先使用组织 Publisher；否则使用能够长期维护的个人 Publisher。首个公开 MSIX 前固定身份，优先核对 Azure Artifact Signing/SignPath Foundation 资格，再比较 OV CA；正式包不用自签证书 | 这是唯一依赖 owner 外部事实的事项：提供将长期持有 Publisher 的个人/组织法律身份，以及证书费用/续期责任。Package Name/Publisher 后续必须保持一致，不能靠普通更新改名 | Windows 包签名试验和正式发布前 |
| 兼容支持承诺 | **v1 默认：** N-1 窗口：`Client_n`、`Client_(n-1)` 管理 `Probe_n`；协议范围写入 manifest，数据库采用 expand/contract，支持窗口内不做破坏性删列/迁移 | 发行说明需写明旧版本停止支持时间；二进制回滚不等于 schema 回滚。该默认不再作为架构方向反复讨论 | 首个可更新 release 前 |

### 13.3 工程实现前要验证，不需要另做产品选择的事项

1. **Client 技术栈 spike：** 选定 Windows UI 框架前，制作最小样例验证 MSIX 打包、从应用请求更新、进程退出/重启后 journal 恢复、TUF metadata 验签和签名身份匹配。明确关闭或控制 App Installer 的独立自动更新/repair 行为，使 Client 只能在 Probe 阶段成功后触发 Windows 更新；测试启动检查、后台检查、用户取消和应用重启。若一个技术栈不能满足，应比较替代框架后再锁定；无需现在为多平台预留。
2. **TUF 实现和密钥操作：** 已选 TUF 作为信任框架方向；工程要选维护中的 verifier/signing 实现，验证 root 离线保管、受限 CI release key、轮换、撤销、过期和防回滚。不要自行发明密码学格式。
3. **Debian helper 与 dpkg/systemd：** 在 Ubuntu 24.04 LTS VM 做失败注入测试，确认 maintainer scripts 幂等、配置保留、服务只启动一次、helper 升级时不会自毁或被意外终止；Probe 进程不运行 package manager。
4. **SSH 首装/更新权限：** 验证 host key pinning、受限转发账号、root-owned Unix socket/helper 的 peer 授权和固定操作 allowlist。远程账号没有通用 shell 或自由 sudo。
5. **发布托管实测：** GitHub Releases 与静态 feed 做自动发布、下载、缓存/撤回演练；如 GitHub Pages 的商业适用性或带宽指标不满足，直接换对象存储/CDN，不改变 updater 协议。

### 13.4 首版以后再考虑

- SSE 提醒、差分包、静默/无人值守更新、灰度 ring。
- Ubuntu ARM64、更多发行版、LAN/VPN 直连更新。
- 多人发布审批、额外 artifact mirrors、可选且最小化的更新结果遥测。

**当前范围：** 按已定计划连续提交开发 PR，按 §4.1.1 先验规则、再验实现。双端打包验证另行安排。正式更新功能开工前需完成 Client/TUF/App Installer 控制 spike、首装授权路径和 Probe helper 权限设计；正式对客户发布前需取得 Windows 发布者签名身份、运行密钥轮换/撤销演练并落实 N-1 兼容承诺。稳定版初期批准人默认是项目 owner，不再作为待决项。
