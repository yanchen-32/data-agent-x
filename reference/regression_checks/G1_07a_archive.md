# G1-07a 非 ready 调查归档契约与验收

2026-12-26，公开基线 8fc6bba。依据 DD04 §2–4、DD05 证据持久化与终态事务、DD02 §4、冻结 Schema 的 EvidenceEnvelope、QualityPayload 和 QueryPayload。复用[调查执行](../../src/dataagentx/cohort_investigation.py)、[证据存储](../../src/dataagentx/evidence_store.py)和[授权解析](../../src/dataagentx/evidence_resolver.py)。本次不改冻结对象或数据库表。

## 状态与证据矩阵

下表为受控调查的内部 outcome。DD05 的任务终态、最终报告与生命周期事件由后续任务服务处理。不得将 blocked_by_quality 写作 ReportView 的 terminal_status。

|调查路径|必要条件与实际证据|禁止输出|实测|
|---|---|---|---|
|ready|质量完整无问题、双窗可比、无原因，保留总体查询。单维度另有分组与分析|截断或质量失败不得进入此路径|已有 A3-11 及总体链路通过|
|blocked_by_quality|真实质量问题优先于完整性及成熟期。按规则计问题次数，原因按首次出现去重。只有质量证据|准入结果、聚合查询、比较、分组、分析、贡献 Claim|A3-03 重复订单，保留 d-row-1、d-row-2 两个原始来源，一次规则命中，摘要完整性为 false|
|insufficient_evidence，质量摘要不完整|有实际摘要，无关键问题。仅存质量，原因是缺少完整质量证据|跳过准入和聚合，不签发查询或分析证据|A3-04 缺少原始行变体|
|insufficient_evidence，准入不足|质量完整，原样保存准入原因与总体查询执行记录|禁止正式比较、分组、分析和贡献 Claim|A3-01 退款水位不足、A3-04 空窗各有两份证据|
|insufficient_evidence，分组超限|质量完整，准入通过，总体和分组均已执行，分组探测 1001 行，执行记录保留 1000 行计数及截断标志|禁止返回候选行、比较、分析和贡献 Claim|渠道边界案例共三份证据|
|insufficient_evidence，无质量摘要|规则版本缺失等导致 quality=None，当前入口拒绝写入，无证据 ID|不得用请求快照冒充已检查的快照，不创建空壳质量证据|未留下任务绑定或证据，纯状态原因待任务服务保存|

## 读写边界

- 所有路径重检当前主体、域、地区、授权版本、快照与冻结 Scope。非 ready 结果还须携带执行返回时绑定的 scope_id。该内部字段不参与构造，手工新建或 dataclasses.replace 后不能直接归档。它只用于受信进程内的来源核对，不能替代访问授权或外部签名。
- 质量证据的 complete 沿用原摘要，非 ready 一律 comparable=false。公开 issues 只含规则代码、严重度、次数与处置。内部 details 保存 outcome、reasons、原始质量来源、readiness 和 Scope。授权解析不额外暴露内部字段，外部状态原因展示仍需任务层承接。
- 每份真实查询引用同次质量证据，重新检查模板、参数摘要、版本、Scope、行数和探针。原始 QueryEvidence.as_record() 存入内部 details。公开 rows=[]，查询 envelope.complete=false 表示缺少可发布的完整聚合行。truncated 仅反映真实超限，总体查询执行完整性仍按原记录保留。
- 事务写入前逐节点核对关系及内容摘要，避免漏验两个并列的查询节点。读取时不完整证据可授权查看，禁止用其支持分析。所有非 ready 路径都没有正式退款率、相对或绝对变化、贡献分解和报告正文。
- [专项](../../tests/test_stopped_evidence.py)对五个案例逐份重建存储实例读回并调用授权解析，检查跨任务隐藏及 Claim 拒绝。另一个测试覆盖 13 个拒绝组合，包括无摘要、跨 Scope、夹带比较或分组、虚构或缺失查询、SQL 指纹替换、错误原因与非法状态，核查两表无残留。

## 真实回归

沿用 G1-06a 隔离双库初始化。PostgreSQL 16.15、psycopg2 2.9.2。首次环境准备因 Docker 未启动退出 1。启动后首轮非 ready 专项 4 通过、2 失败，退出 1。重复订单直接装入规范化表触发装载器拒绝，改为复用原 A3-03 测试装载函数，原始层保留全部重复来源。新实例重跑如下。可指定 DAX_STOPPED_DIR 为已有临时目录导出授权读回的 envelope。

```bash
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_stopped_evidence.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py tests/test_claims.py tests/test_investigation_report.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py tests/test_sql_templates.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
.venv/bin/python -B scripts/load_m02_business.py --verify-only
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

|范围|结果|退出码|
|---|---|---|
|非 ready 专项|6 通过，3.50 秒|0|
|既有证据、Claim 和报告|42 通过，4.04 秒|0|
|贡献、参考 Oracle、SQL 和真实查询|177 通过，10.80 秒|0|
|全量，包含上述专项|628 通过，24.07 秒|0|
|M02 与 G0|A/B 共 25 条保持 staged，89 文件、11 主例、65 控制变体、1 衍生 Oracle 通过|0|

[五个案例的九份公开证据](G1_07a_envelopes.json)取自专项读回，临时库已回收。独立重算九份内容 SHA-256 均一致。系统 jsonschema Draft7Validator 校验冻结 EvidenceEnvelope 兼容字段和引用通过，未做完整 Draft 2020-12 验收。

本轮文件 SHA-256

```text
fd6c0482380f3297f19c142cc72b26e201dd480eb1558a5f8b1e36628919b9a3  src/dataagentx/cohort_investigation.py
ea161ae57397527a5779079dd2f91db2635de1c2fd33bb62ec78aaf145a14c91  src/dataagentx/evidence_store.py
ce2459372e037c6a80fb1862e24aa3d04a5014262476db3f0b96c7b4daebe968  tests/test_g1_postgres_publication.py
18fdfb955122bdeb64e471f59079fd9c20cc67f363b87ae918487c4e24043cf8  tests/test_stopped_evidence.py
895013de9c5fcd556fafd4dc6731490aa1bab644b3b5462c4f2ae55f196e891d  reference/regression_checks/G1_07a_envelopes.json
```
