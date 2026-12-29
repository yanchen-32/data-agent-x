# DataAgentX 里程碑规划 — DAX-RB-1.2.1

确定性退款调查已完成真实 PostgreSQL 与报告链路的工程回归。正式评测及有界模拟集成仍待验收。[G1 阶段门复审](../reference/regression_checks/G1_08_fixes.md)

- [x] 当前需求、详细设计与机器契约定版并提供脱敏公开快照。
- [x] 基础FastAPI健康检查、内存items接口与对应测试代码纳入快照。
- [ ] 独立Python能力诊断、依赖锁定与CI。
- [x] 固定合成数据、10–20个边界样例与独立Oracle。[G0 放行记录](../reference/regression_checks/G0_fixture_coverage.md#g0-data-oracle-release)
- [x] 真实 PostgreSQL 只读角色、两域隔离与授权地区过滤。[双域实测](../reference/regression_checks/G1_02_postgres_dual_domain_probe.txt)
- [x] 结构化 Scope、指定 QuerySpec、确定性贡献、证据核验与可复算报告。[工程回归](../reference/regression_checks/G1_08_fixes.md)
- [ ] 分别完成 Scope 解释、QuerySpec 独立选择及执行正确性的正式评测。
- [ ] 有界Mock Runtime、三时钟、幂等、取消与预算；20–30个集成任务。
- [ ] 真实Provider能力和费用核验，检索及负载CAL-R01/CAL-P01预登记。
- [ ] 30–60个预演场景，公平B0/B1/B2与冻结simple/dynamic标签。
- [ ] 120独立case的30/30/60划分与三轮评测，公开质量、成本、区间和bad case。
- [ ] Docker/新环境复现、安全与负载证据、独立走查和演示。
- [ ] 正式raw_run轨迹在在线TTL前封存、180天独立保留并读回重评分。

Should的检索消融、Memory与Go网关根据实证选择；SC-01/SC-02条件能力、Could的MCP/轻UI不阻塞R0。Go基础学习保留于个人能力计划。设计和基础API测试不能证明调查能力通过验收。
