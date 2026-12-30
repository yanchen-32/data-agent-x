# DataAgentX 里程碑规划 — DAX-RB-1.2.1

确定性退款调查、有界 Mock 调查和知识引用已通过 PostgreSQL 工程回归。G3 已完成 Luna 子代理开发联调，外部模型 API 小样本及正式评测仍待完成。[G1 阶段门复审](../reference/regression_checks/G1_08_fixes.md) · [G2 计账修复复验](../reference/g2/repair/README.md) · [G3 开发验收](../reference/g3/README.md)

- [x] 当前需求、详细设计与机器契约定版并提供脱敏公开快照。
- [x] 基础FastAPI健康检查、内存items接口与对应测试代码纳入快照。
- [ ] 独立Python能力诊断、依赖锁定与CI。
- [x] 固定合成数据、10–20个边界样例与独立Oracle。[G0 放行记录](../reference/regression_checks/G0_fixture_coverage.md#g0-data-oracle-release)
- [x] 真实 PostgreSQL 只读角色、两域隔离与授权地区过滤。[双域实测](../reference/regression_checks/G1_02_postgres_dual_domain_probe.txt)
- [x] 结构化 Scope、指定 QuerySpec、确定性贡献、证据核验与可复算报告。[工程回归](../reference/regression_checks/G1_08_fixes.md)
- [ ] 分别完成 Scope 解释、QuerySpec 独立选择及执行正确性的正式评测。

## M2 有界模拟与真实集成

[G2 有界 Mock 调查](G2_PLAN.md)已关闭。[G3](G3_PLAN.md) 已完成最小知识链路与运行级模拟计量。以下勾选项限于单进程、模拟传输和隔离 PostgreSQL 的工程验证。M2 尚未关闭。

- [x] Runtime、工具注册表、状态转换与唯一终态结果。[执行与拒绝路径](../tests/test_g2_integration.py)
- [x] 排队、活动执行、人工澄清三类时钟，REST 取消的 2/5/10 秒开发实测。[调度探针](../tests/test_g2_dispatch.py)
- [x] 共享预算与用量追溯，包括 SQL 派发回执提交前重启和模型已知用量结算回滚。[复验观测](../reference/g2/repair/review.json)
- [x] 20～30 个模拟集成任务。[24 项预登记任务与观测](../reference/g2/README.md)
- [x] 受信知识导入、最小检索、受约束的 Verifier 与报告。[实际运行](../reference/g3/observations.json)覆盖双域、必要原文、调用回执、截断、撤权与取消
- [x] [G3-04a～04c](../reference/g3/luna/README.md) 开发中转、12 项单步决策测量和三项多轮联调。首答 10/12，保留误答和补测。子代理用量未知
- [ ] G3-04d 外部 Provider 可审计小样本、用量费用与取消验证，补足正式 T04、T09、T10、T11 证据。[运行级计量](../src/dataagentx/provider_run.py)已用合成单价验证

## 后续评测与交付

- [ ] 检索及负载 CAL-R01/CAL-P01 预登记。
- [ ] 30–60个预演场景，公平B0/B1/B2与冻结simple/dynamic标签。
- [ ] 120独立case的30/30/60划分与三轮评测，公开质量、成本、区间和bad case。
- [ ] Docker/新环境复现、安全与负载证据、独立走查和演示。
- [ ] 正式raw_run轨迹在在线TTL前封存、180天独立保留并读回重评分。

Should的检索消融、Memory与Go网关根据实证选择；SC-01/SC-02条件能力、Could的MCP/轻UI不阻塞R0。Go基础学习保留于个人能力计划。设计和基础API测试不能证明调查能力通过验收。
