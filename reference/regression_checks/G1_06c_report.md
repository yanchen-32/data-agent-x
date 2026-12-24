# G1-06 增量验收与确定性报告

2026-12-24。核对两个 GitHub 公开分支、公开提交历史、工作区源码及回归归档。两分支均指向 2588464。主工作区保留独立的历史与未提交修改，验收以文件摘要和公开提交对应。

|日期与范围|证据|结论|
|---|---|---|
|12 月 21 日持久化|e63a325，[双库记录](G1_06a_evidence.md)，专项 18、全量 598 通过|完整 ready 调查可写入、跨实例读回并校验精确值、内容摘要及上游依赖|
|12 月 22 日授权解析|2588464，[授权矩阵](G1_06b_resolution.md)，专项 30、全量 610 通过，本次复核三份文件摘要一致|服务层重新授权通过。任务目录与读取者仍由服务端注入|
|12 月 23 日 Claim|两个公开分支和当前工作区未找到对应提交、模块、测试或执行记录|无法签收该日成果。盘点时另缺报告，不能直接认定只剩渲染|
|本轮补齐前置|[实现](../../src/dataagentx/claims.py)及[专项](../../tests/test_claims.py)，双库 31 项通过后开始报告开发|限定数值 Claim 构建与重验通过。本轮唯一剩余开发项为报告渲染，数值与语义边界随其验收|
|本轮报告|[实现](../../src/dataagentx/investigation_report.py)、[回归](../../tests/test_investigation_report.py)、[示例](G1_06c_A3_11.md)、[同次结构化正文、Scope 与四份证据](G1_06c_A3_11.json)|最小正文及边界验收通过|

## 逐项核验

- 依据 DD04 §2–4 与 DD02 数值规则。服务端以分析证据 ID 反查两项查询和共同的质量证据。逐项授权，复核任务、域、快照、Scope、模板及完整性。样本 ID 属于隔离库，归档可离线复核，不具有访问权限。
- 8 条事实含两窗 N、U、率、百分点差与相对变化，另有 4 条渠道贡献。证据索引 Q、T、G、A 对应质量、总体、分组和分析。逐 Claim 的 evidence_ids 给出完整引用。固定谓词重建后全量比较，缺项、错组、错维度、错分量、错公式、错单位、错窗口、错值、伪造引用及因果改写均被拒绝。授权撤销后旧断言不能生成报告。
- A3-11 西北地区渠道调查基期 1/3，当前 3/4。绝对变化 5/12，显示 41.67 个百分点，相对变化 125.00%。移动应用组内与结构贡献为 −13/72、25/72，网页为 11/24、−5/24。精确合计 5/12。数值 Claim 的贡献单位为 ratio，绝对变化使用 percentage_point，相对变化使用 relative_change。十进制串采用 50 位有效数字 HALF_EVEN。展示从 Fraction 直接 HALF_UP 到两位，覆盖正负中点、负零及接近中点的二次舍入风险。
- 复用 G1-05 B05、B06 的控制变体和独立类别参考预期。B05 新增 +50、退出 −50 个百分点，总差为零，两项均保留。B06 基期为零，绝对变化 25 个百分点，相对变化为 null，明确未定义。
- 本轮仅验收完整单维度的确定性正文。按固定调查问题展示，未接入原始问题、澄清、任务终态、计时、预算、报告读取接口或开放解释核验。未构造虚假运行账目。结构化正文尚非完整 ReportView。未签收正式 T05、T07、个人 L3 或 G1 阶段门。

## 复验

沿用 G1-06a 与 G1-06b 的隔离双库初始化。Docker 引擎起初不可用，首次准备退出 1，未执行测试。启动后使用 PostgreSQL 16.15 和 psycopg2 2.9.2。DAX_REPORT_SAMPLE 指向临时 JSON 文件用于导出同次示例。系统 jsonschema Draft7Validator 对兼容字段和引用进行检查，12 条 Claim、4 份 EvidenceEnvelope 和 1 份 ScopeSpec 通过，不代表完整 Draft 2020-12 一致性验收。

```bash
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py tests/test_claims.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py tests/test_claims.py tests/test_investigation_report.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py tests/test_sql_templates.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
.venv/bin/python -B scripts/load_m02_business.py --verify-only
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

|范围|实测|退出码|
|---|---|---|
|前置证据与 Claim|31 通过，3.70 秒|0|
|证据、Claim 与报告|39 通过，4.76 秒|0|
|查询、贡献及参考 Oracle|177 通过，17.60 秒|0|
|全量，包含上述专项|619 通过，30.19 秒|0|
|M02 与 G0|A/B 分别 11、14 条，保持 staged。89 文件、11 主例、65 控制变体、1 衍生 Oracle 通过|0|
|归档复核|Markdown 与 JSON 一致，Scope 与证据摘要、逐断言引用均相符|0|

工作区增量 SHA-256

```text
d91bf29c474e77b14806ccb842d2aeada5d5d8fb405cbc094e24955ee2e800c1  src/dataagentx/claims.py
2247ae34ed05a3fe951513cb953ad5cae0550e2c11aeb5722b8869c78b6215b2  src/dataagentx/investigation_report.py
ed03982f22bb4ff600ed19750ca9a47d7c9bbc6930c240d21517d52d337049c5  tests/test_claims.py
c94500e6ff57549b461b4b0f3204a196bf10384c77e8459f427104fa7bade2fe  tests/test_investigation_report.py
3b0e40d6159b1bd9f260f0a701d70eb3682383ac151428be2622a6ae0ffa8dbe  reference/regression_checks/G1_06c_A3_11.json
2bb8448d4d2df29a4f0d3e851218a2fee7591403473a140fe106235dd7f7ed7b  reference/regression_checks/G1_06c_A3_11.md
```
