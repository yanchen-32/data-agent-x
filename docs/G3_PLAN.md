# G3 知识检索与真实模型接入

**G3-01～03 通过开发回归，G3-04 已完成模拟计量，真实模型小样本待验。** [G2 计账复验](../reference/g2/repair/README.md)通过后，已在原调查入口接通知识检索。仅启用服务端登记的规则。冻结[合成运行配置](engineering/04_详细设计与实现准备/DataAgentX_合成运行配置_v1.2.1.json)的 `real_binding` 与 `version_binding` 仍为空。开发任务通过授权目录临时绑定获批知识版本，未请求外部模型，未产生供应商费用。

[启用说明和验收记录](../reference/g3/README.md) · [实际观测](../reference/g3/observations.json) · [全量回归](../reference/g3/review.json) · [受测字节清单](../reference/g3/SHA256SUMS)

## 实施顺序

| 事项 | 状态与关闭条件 |
| --- | --- |
| G3-01 离线检索 | [检索模块](../src/dataagentx/knowledge.py)与[合成规则测试](../tests/test_g3_knowledge.py)通过。按 [DD04 §1](engineering/04_详细设计与实现准备/DataAgentX_DD04_检索证据与报告_v1.2.md#retrieval)在统计 IDF 前限制域、审批状态、清单版本及有效期。指标公式、权限和水位仍由精确目录决定 |
| G3-02 受信导入与版本留存 | 按 [DD01](engineering/04_详细设计与实现准备/DataAgentX_DD01_身份权限与生命周期_v1.2.md)和 SRS IF03 完成 [CLI](../src/dataagentx/knowledge_import.py) 与[知识目录](../sql/g3_knowledge.sql)。跨进程暂存、显式审批、隔离、撤权、版本冲突、整批回滚和旧版本读回通过 |
| G3-03 工具、知识证据与报告 | 确定性与 Mock 调查已接通 [知识证据](../src/dataagentx/knowledge_evidence.py)。三维在同一 Scope 复用原始质量和总体证据，9 次工具、8 次 Mock 请求。无适用规则时停止发布。两处目录锁等待取消、1000/1001 行、跨域及独立贡献对照通过[真实 PostgreSQL 回归](../tests/test_g3_investigation.py) |
| G3-04 真实 Provider 小样本 | 按 [DD03 §4](engineering/04_详细设计与实现准备/DataAgentX_DD03_Runtime与Provider_v1.2.1.md)完成[配置预检](../src/dataagentx/provider_audit.py)和[运行级准入](../src/dataagentx/provider_run.py)，已用合成价目验证请求数和费用停发。下一步需确定可用模型及权限、版本、整包估算限制、真实输出能力、用量回执、带日期价格和试跑上限。接入真实适配器后验证请求 ID、超时、取消及残余用量，与 Mock 分开归档 |
| 独立验收 | 依 [DD06](engineering/06_评测与验收/DataAgentX_DD06_评测与验收设计_v1.2.1.md)另计 T04、T06～T11 等证据。CAL-R01 先用至少 20 个开发查询校准并冻结指标与门槛，正式 T06 至少 60 个独立查询。工程测试数量不能替代查询样本数 |

## G3-01 历史开发复验

采用 BM25 开发参数 `k1=1.2`、`b=0.75`，按片段计文档频率，查询词去重。参数与有效期左闭右开约定是本次实现选择。两片长度 3 和 1，命中片词频 2，手算得分为 `ln(2) × 4.4 / 3.65`。测试还覆盖修改授权、快照错配、不合格文档不改变可见得分、UTC 边界、800 字符整片和 100 字符重叠、同分顺序、零命中及引用格式。

首次联测 102 通过、1 失败，退出 1。测试把冻结后含服务端字段的 Scope 用作创建请求，触发字段拒绝。改回原请求并增加两个数值与切片对照，最终 105 通过，退出 0，含 24 项新增测试。Ruff 退出 0。以下命令均在仓库根目录运行。

```bash
PYTHONPATH=src:tests:. .venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider \
  tests/test_g3_knowledge.py tests/test_scope_query_spec.py tests/test_g2_policy.py
.venv/bin/ruff check --no-cache src/dataagentx/knowledge.py tests/test_g3_knowledge.py
```

### 合并后回归

2026-12-29 15:42（UTC+8），复用 [G2 复验全量命令](../reference/g2/repair/README.md#可复现命令)及全新的 PostgreSQL 16.15 隔离实例。**901 项通过，0 失败、0 错误、0 跳过，用时 138.04 秒，退出 0。** 含原 877 项和 24 项检索测试。M02 两域仍为 staged。24 个预登记任务的终态、原因、调用路径与业务结果均不变，132 次调用，独立复算的 23 组快照和 Scope、16 窗、32 条组窗及 32 项贡献全部匹配。

逐例对账发现 G203 的模拟输入合计从 2562 变为 2560。该例总体 SQL 耗时由 15 ms 变为 9 ms。[工具反馈](../src/dataagentx/agent_evidence.py)含 `duration_ms`，三轮请求各缩短 1 字节。按原观测字段及等长 UUID 复算请求长度，再按 [Mock 估算方法](../src/dataagentx/agent_provider.py)将 UTF-8 字节数除以 3 向上取整。逐次估算与实际入账一致。

| G203 | 首轮决策 | 分析决策 | 结束决策 |
| --- | ---: | ---: | ---: |
| G2 复验请求字节 | 2119 | 2586 | 2977 |
| G3 回归请求字节 | 2118 | 2585 | 2976 |
| G2 输入 Token | 707 | 862 | 993 |
| G3 输入 Token | 706 | 862 | 992 |

受测版本沿用 [G2 修复清单](../reference/g2/repair/SHA256SUMS)，本轮新增文件的 SHA-256 如下。

```text
bc2c2ec95b38d38d5ed84aca1c4e7e8d613b1fbe5c2ebdc848d04c87cddfa5af  src/dataagentx/knowledge.py
2906cdd4a431c97b6ec6208eacce5560ae35717c15578923a5b574939b6d454d  tests/test_g3_knowledge.py
```
