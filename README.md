# 探诊 · Probing

探诊面向自管服务器的运维人员。客户服务器上的 **Probe** 负责监测、诊断和邮件提醒；工作电脑上的 **Client** 用来配置和查看证据。关掉 Client，Probe 仍应独立运行。厂商只分发更新。

**当前范围：仅批准 P1-A（Probe 配置校验与只读本机自检）。** [组件 CI 规则（§4.1.1）](research/PROBING_UPDATE_RELEASE_AND_ROLLOUT.md)先合入并复验，再单独提交实现。当前无可安装的 Client 或 Probe，规则测试通过不代表产品已构建。

| 按顺序阅读 | 用它回答什么 |
| --- | --- |
| [决策登记表](research/PROBING_DECISION_REGISTER.md) | 哪些决定已冻结？本次修改依据什么？如何同步维护？ |
| [产品研究与验收](research/PROBING_PRODUCT_RESEARCH.md) | 谁负责、数据去哪、属于哪个阶段、怎样证明行为正确？ |
| [更新与发布](research/PROBING_UPDATE_RELEASE_AND_ROLLOUT.md) | PR 怎么验证、何时能发包、升级失败如何恢复？ |

提交变更前请读 [仓库工作规则](AGENTS.md)。任何修改都随同一 PR 记录三份文档的影响；没有依据、没有同步或没有验证的改动不合入。
