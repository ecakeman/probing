# Probing 决策登记表

**版本：** v1.2 · 2026-12-28 UTC
**维护仓库：** [ecakeman/probing](https://github.com/ecakeman/probing) · 以受保护的 `main` 为准。
**用途：** 这是 Probing 绿地重建阶段的单一决策索引。产品研究、更新发布方案和实现任务必须先查本表；已冻结项不得重新包装成问题。

详细依据与验收条件分别在：

- [PROBING_PRODUCT_RESEARCH.md](PROBING_PRODUCT_RESEARCH.md)：产品边界、数据合同、竞品证据、Phase 0–5 和验收清单。
- [PROBING_UPDATE_RELEASE_AND_ROLLOUT.md](PROBING_UPDATE_RELEASE_AND_ROLLOUT.md)：CI/CD、release metadata、Windows Client 更新、Linux Probe 更新、回滚和清理。

## 1. 已冻结的产品方向

| ID | 结论 | 依据/备注 |
|---|---|---|
| F-01 | Probing 是独立绿地项目，从空目录重建；不复制 Alert 源码、schema、prompt、API 或迁移。 | 产品研究第 1、2 节。Alert 只提供领域经验和只读参考。 |
| F-02 | Probe 安装在客户服务器/客户网络，负责采样、状态、Episode、诊断/RAG、MySQL 持久化和运维邮件；Client 安装在工作电脑，负责连接、配置、展示和管理操作。 | Client 关闭不暂停 Probe 业务；厂商服务不接收客户业务数据或任务。 |
| F-03 | 首发平台为 Windows 11 x64 Client 与 Ubuntu 24.04 LTS amd64 Probe；Probe 使用 `.deb` + systemd。 | 后续 Ubuntu LTS、ARM 或其他发行版必须经过 CI/升级验证。 |
| F-04 | v1 Client→Probe 正式连接使用 Client 发起的 SSH `-L` 到 Probe loopback API；SSH 身份只允许固定转发，不提供 shell、PTY、agent 或 X11 forwarding。 | LAN/VPN TLS API 是后续选项；SSH 不穿透不存在的网络路由。 |
| F-05 | 厂商发布端只发布版本 metadata 和软件包；不接收 Target、Observation、Episode、诊断报告、知识片段、SMTP 内容或业务任务。 | 更新 feed 不可用时客户侧仍继续运行。 |
| F-06 | GitHub Actions 承担 PR 构建/测试和受保护 tag release pipeline；GitHub Releases 放版本包，静态 HTTPS feed 放签名 metadata。stable promotion 初期由项目 owner 批准。 | release ID 不可原地替换；撤回通过新 metadata 表达。 |
| F-07 | 更新采用用户点击并确认一次后自动执行；首版使用完整包、HTTPS feed、Probe 先更新、健康检查通过后清理暂存旧包，再更新 Client。 | 不做静默无人值守安装、SSE、差分包或灰度 ring。 |
| F-08 | 更新信任使用 TUF-compatible metadata；Windows MSIX/App Installer 保持稳定 Package Name/Publisher 和递增版本。 | 包签名、metadata 签名、撤回、防回滚/冻结分别验证。 |
| F-09 | 主诊断 Agent 保留 LangGraph。知识 RAG 的导入、解析、分块、索引、重建、检索和引用返回统一用 LlamaIndex，作为主诊断可选能力。 | 产品 §4.4、§11.1。权限、证据与持久状态由 Probe 负责；框架不能更改数据边界。 |
| F-10 | RAG 与故障归档分别设开关；各自只有在开关打开且已配置相应专项模型时才执行。缺一即跳过，不能借用主模型。 | 产品 §4.4、§11.1。关闭归档不删除故障记录；不得因任一可选项跳过而停止主诊断或通知。 |
| F-11 | 所有开发都必须以这三份文档为准，按 §5 同步维护、独立复核并走正式 PR、CI/CD。 | owner 于 2026-12-28 明确。包括修复、配置、测试、依赖、流水线与回滚。 |

## 2. 已核实的 v1 推荐默认

这些不是新的方向问题，而是根据“不做专门网络工程”、最小权限和可恢复性要求核实后的实现默认。若工程证据推翻它，记录例外和原因，不要重新开启整套产品讨论。

| ID | 推荐默认 | 为什么 |
|---|---|---|
| R-01 | MySQL 与 Probe 默认同机部署；客户已有 MySQL 作为可选接入。Probe `.deb` 不捆绑或私自升级数据库引擎。 | 减少跨主机路由、防火墙、TLS 和数据库网络配置；外部实例仍保留企业复用空间。客户必须明确凭据、可达性、备份和恢复责任。 |
| R-02 | SQLite 只做 Probe 本机、单写者、有界的 recovery journal，保存未提交的最小 Observation envelope/cursor；MySQL 恢复并确认重放后清理。 | SQLite 不是业务查询库，不能让 Client/其他主机访问 WAL；超过容量/TTL 必须暴露数据缺口。 |
| R-03 | 首版主动 Provider 只承诺 HTTP(S)、TCP、DNS 和 Probe 自身健康。 | 覆盖常见可用性检查，避免 ICMP capability、Docker root socket、Kubernetes RBAC 等首发权限合同。 |
| R-04 | AppEvent 不是主动探测 Provider 的别名；如有明确场景，再设计独立 Event Gateway，拥有独立身份、版本化 schema、幂等、时间窗、大小/速率限制和重放策略。 | 主动拉取与应用推送是不同信任入口；无首发场景时不开放。 |
| R-05 | Probe `.deb` 提供 RAG/推理 adapter 和健康检查，不内置大型模型权重；模型作为独立签名、版本化 artifact，可在线选择或离线导入；默认不配置远程模型/Embedding endpoint。 | 代码与权重可独立升级、按硬件选择量化版本、降低每次 Probe 更新的流量；模型/embedding 更换必须检查 ID、维度和索引迁移。 |
| R-06 | v1 首次安装由客户管理员在 Probe 主机手动安装签名 `.deb` 并完成配对；SSH `-L` 只负责安装后的 API/更新通道。 | 首装前不存在 root-owned updater；把隧道当首装提权会绕过特权边界。 |
| R-07 | 组件兼容采用 N-1 窗口：`Client_n` 和 `Client_(n-1)` 都能管理 `Probe_n`；协议范围写入 manifest，数据库用 expand/contract。 | Probe 先更新、Client 后更新；二进制回滚不等于 schema 回滚。 |
| R-08 | Windows App Installer 的独立自动更新/repair 在 v1 关闭或被协调器完全控制；只有 Probe 健康成功后才触发 Client 更新。 | Windows 可按启动/后台设置自行更新，可能绕过 Probe-first 顺序。 |

## 3. 仍需落档的外部事实或工程门槛

这些不是反复征求产品方向的清单。它们要么是 owner 才能提供的外部事实，要么应由技术 spike/负载测试给出证据。

| ID | 门槛 | 完成条件 |
|---|---|---|
| G-01 | Windows Publisher 身份 | 在第一个公开 MSIX 之前确定长期使用的个人或组织法律身份，固定 Package Name/Publisher；核对 Azure Artifact Signing、SignPath Foundation 或 OV CA 资格和成本；不使用自签公开发行。 |
| G-02 | Client/MSIX spike | 验证 TUF 验签、MSIX/App Installer 包更新、自动更新设置控制、Probe-first 顺序、用户取消、进程退出/重启和 journal reconcile。 |
| G-03 | Probe bootstrap/helper | 验证手动首装后的配对、host-key pinning、受限 SSH `-L`、Probe API 鉴权、root-owned Unix socket、固定 updater operation 和无通用 shell。 |
| G-04 | Model/RAG spike | 在 Ubuntu 24.04 amd64 的低配 CPU、典型 CPU、可选 GPU 上用真实中文故障资料测召回、质量、峰值 RAM、磁盘、响应时间；分别核验模型、tokenizer、量化文件和 runtime 许可证。 |
| G-05 | MySQL/备份验收 | 同机默认与外部实例两种模式完成最小权限、连接/TLS（外部模式）、逻辑/物理备份和真实恢复演练；Probe 更新不替数据库升级。 |
| G-06 | Recovery capacity | 依据目标数量、采样频率、单条大小和最长故障窗口确定 journal 字节/TTL、磁盘满策略和 gap UI；不凭空承诺无损。 |
| G-07 | N-1 compatibility CI | 对 `Client_n`/`Client_(n-1)` × `Probe_n`/必要过渡版本运行协议、配置、更新、schema 和恢复测试；release manifest 与支持窗口一致。 |

## 4. 不再重复提问的规则

1. 先查本表和两份主方案；F-* 与 R-* 不再作为新问题询问。
2. 如果实现结果与 R-* 冲突，提交“证据、影响、替代方案和回退方式”，不要静默改方向。
3. G-* 只能在需要外部身份、费用、许可证或真实环境数据时请求具体资料；能用测试或官方文档核实的，不转回产品负责人。
4. 产品研究第 11 节是验收清单，不是问题清单；更新方案第 13.3 节是工程验证，不是产品方向投票。

## 5. 开发硬规则（F-11）

1. **接任务前**：同步目标分支，按本表 → 产品研究 §10 阶段、§11 验收 → 更新方案 §4、§10 顺序核对。任务和委派写明基线提交、决策 ID、Phase、可改/禁改范围、唯一负责人、独立复核人、可观察的验收结果与回退办法。找不到依据或文档冲突，先解决受影响的决策，不用推测补齐需求。
2. **改动时**：需求、职责、数据流、接口、状态或验收变化改产品正文；CI、包、兼容、升级、回滚变化改发布正文；冻结项、推荐默认和工程门槛变化改本表对应行。跨项都改。新方向先由 owner 确认，决定与落地要能互相追溯。不能以改动日志代替正文，不能为通过检查虚改无关文档。
3. **提 PR 时**：每个 PR 在 §6 末新增一条记录，旧记录不重写，更正另起一行。表格内不用竖线分隔正文。治理变更写 P0、§11.5；owner 已明确批准配置校验和只读自检，规则 PR 合入复验后才允许该批实现，阶段写 P1-A，验收写「§11.1、§11.2」，至少引用 F-01、F-02、F-03、F-06、F-11、R-03。首个实现须同步产品正文，不能混改治理文件。依据写本表有效 ID（多个用英文逗号），验收填产品 §11 的具体小节。三列影响分别对应本表 §1–5、产品正文、发布正文；按真实改动写“改：§章节号 变化说明”或“不变：具体理由”（如“改：§4.1 加入同步检查”；每格说明至少 6 个文字或数字，不含章节号和标点）。最后一列写可复跑的检查或可查证据，至少 8 个非空白字符，禁止空白占位。完整自测、独立复核和回退记录放 PR；敏感信息不得进入公开仓库。
4. **合入前**：实现者自测，另一人或独立 worker 对照实际 diff 和三份文档复核。CI 只能检查结构、引用和同步，不证明语义正确。缺依据、正文滞后、无复核证据、检查未通过或未经 owner 同意的范围变化均不合入。合并后复验；失败暂停推进，修复或回滚也走同样的流程。发布条件见更新方案 §4.2。

## 6. 同步记录

| 日期（UTC） | 阶段 | 依据 | 产品验收 | 决策登记 | 产品研究 | 更新发布 | 验证依据 |
|---|---|---|---|---|---|---|---|
| 2026-12-28 | P0 | F-01,F-04,F-05,F-06,F-07,F-08,F-09,F-10,F-11,R-06,R-07 | §11.5 | 改：§1、§5 固定诊断边界和文档同步规则 | 改：§1、§2、§3、§4、§6、§7、§8、§10、§11、§13、§14 对齐首装、诊断、出站、阶段验收与公开依据 | 改：§4.1、§4.2、§5、§7、§9、§10、§13 明确初始检查、TUF 兼容、owner 批准、静态筛选及不回传 | 初始基线：按 CI 的根提交路径检查文档和范围，核对工作流双平台结果 |
| 2026-12-28 | P0 | F-06,F-11 | §11.5 | 不变：沿用三文档同步与复核要求 | 不变：不改变产品行为与验收场景 | 改：§4.1 记录双平台必需检查、回归用例及合并条件 | 运行 python3 -I .github/test_docs.py 并核对 PR 双平台检查 |
| 2026-12-28 | P0 | F-01,F-02,F-03,F-05,F-06,F-11,R-01,R-02,R-03,G-05,G-06 | §11.5 | 不变：沿用已定决策与当前阶段限制 | 改：§10.1、§11.5 细化首批交付与验收依据，登记首次合入复验 | 改：§4.1.1 明确组件检查先于业务代码的衔接顺序 | PR #1 合入 bb830a0，复验运行 52279008636；本次运行三文档检查和回归用例 |
| 2026-12-28 | P0 | F-01,F-02,F-03,F-06,F-11,R-03 | §11.5 | 改：§5 记录批次授权与首批实现登记要求 | 改：§10、§10.1、§11.5 界定只读自检与配置校验的验收范围 | 改：§4.1、§4.1.1、§13.4 接入限定文件的组件检查和拒绝路径 | python3 -I .github/test_docs.py；PR #2 合入 3ead261，复验 52294291672 |
| 2026-12-28 | P1-A | F-01,F-02,F-03,F-06,F-11,R-03 | §11.1、§11.2 | 不变：沿用首批授权和登记要求 | 改：§10.1、§11.5 明确离线校验输入、能力与自检输出及验证方式 | 不变：沿用已合入的组件检查和回退约定 | python3.12 -I .github/check_docs.py origin/main HEAD --probe；PR #3 合入 c4b664d，复验 52319848099 |
