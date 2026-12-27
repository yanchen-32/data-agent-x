# G1-07a 增量复验与 G1-07b 最小终态绑定

2026-12-27。基线 31c3eb221bff08b0de08b4aba6bb38542bd2d650，父提交 8fc6bba。以下验证只针对已冻结 Scope 的服务端内部任务。

## 前置验收通过

[昨日归档](G1_07a_archive.md)中的五个摘要与本地文件一致，公开提交中两份源码、两份测试和两份归档逐文件一致。独立重算[五例九份证据](G1_07a_envelopes.json)的内容哈希通过。首次准备因 Docker 引擎未启动退出 1，启动后先在临时双库单独复跑非 ready 专项，6 通过，3.34 秒，退出 0。

|受控结果|真实证据与授权读回|发布限制|
|---|---|---|
|blocked_by_quality|A3-03 一份质量证据，重复订单两个原始来源仍在内部明细中|不产生聚合查询、比较或分析|
|insufficient_evidence|原始记录缺失、水位不足、空窗、1001 行超限分别为 1、2、2、3 份证据|已执行查询保留执行信息，对外 rows 为空，超限保留 truncated|
|拒绝路径|跨任务读取隐藏，逐 ID 拒绝构建贡献 Claim。13 种非法组合拒写，两表无残留|完全无质量摘要时仍不签发证据|

## 冻结迁移表

依据 SRS §3.2、DD01 §1–2、DD03 §1–2、DD04 §2–4、DD05 的事务与对象关系以及冻结 TaskView。queued 仅为 phase。下表区分冻结允许边与本次可调用路径。

|当前公开状态|契约允许的后继|本轮实现|
|---|---|---|
|创建|validating|服务端 UUID，版本 0，phase 为 queued|
|validating|needs_clarification、running、failed、cancelled|已冻结口径可 start 到 running，版本 1|
|needs_clarification|running、failed、cancelled|未实现。部分答案仍等待，充分答案先进入 pending_requeue，持槽后运行|
|running|needs_clarification、completed、insufficient_evidence、failed、cancelled、budget_exceeded|finish 按已验证证据派生 completed 或 insufficient_evidence，版本 2|
|completed、insufficient_evidence、failed、cancelled、budget_exceeded|无|已实现的终态不可重提、启动或覆盖。独立取消接口的幂等规则待实现|

## 接口与不可变约束

- [TaskLifecycle](../../src/dataagentx/task_lifecycle.py) 在已有 [EvidenceStore](../../src/dataagentx/evidence_store.py) 之上工作。此前只有基础 Item 示例和任务 UUID 与证据范围的关系，没有调查状态表。新建时在同一事务插入绑定与首事件，不能把任意既有证据 UUID 当作任务。
- 服务端依次调用 create、start(expected_version=0)、EvidenceStore.save、finish(evidence_ids, expected_version=1)。read、start、finish 均需当前授权、任务 ID 和服务端冻结 Scope。主体或授权版本变化按原授权边界拒绝。任务、域、Scope ID、版本、哈希冲突或证据属于其他任务时拒绝，隐藏不可见对象。无任何调用方自选终态或自填报告正文入口。
- 有序 UUID 元组须唯一且属于同一任务与 Scope。终态事务复用只读证据校验，在同一数据库快照内验证各节点及上游，检查引用顺序与完整性。完整单维度链要求质量、总体、分组和分析，重建并复核 Claim 后才保存报告。缺少分析的仅总体 ready 不在本轮支持范围。
- 非 ready 必须引用该次质量和已经执行的所有查询，质量阻断优先。blocked_by_quality 是调查结果，映射至任务 insufficient_evidence，保留原 outcome 和 reasons，reason_code 为 DATA_NOT_COMPARABLE，claims 为空。
- [追加事件表](../../sql/g1_task_events.sql) 的前驱外键、状态检查及任务版本主键限制路径。终态事件与正文同一行提交，状态由最新版本取得。过期版本、重复提交、非法迁移和并发败者返回内部 BoundaryError 409 STATE_CONFLICT。首个成功事务获胜。终态引用固定，后续独立证据追加不会自动加入已存正文。
- 尚未实现未冻结范围受理、无证据纯状态提交、完整 TaskView/ReportView、HTTP、澄清、取消、失败与预算仲裁、调度、调用账本、终态后工具禁发、迟到审计、重启扫描及 SSE。现有三版本约束仅供此最小路径，扩展状态机需迁移。未签收完整 DD05、T04 或 G1。

## 实测记录

[专项](../../tests/test_task_lifecycle.py) 在隔离 PostgreSQL 16.15、psycopg2 2.9.2 上运行。沿用 G1-07a 初始化，应用库建好证据表后追加执行下列 SQL。第一次离线收集时 7 项按开关跳过，不计入通过数。

```bash
psql -X -v ON_ERROR_STOP=1 -U dax_g1_admin -d app_state < sql/g1_task_events.sql
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1 DAX_G107_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_task_lifecycle.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_stopped_evidence.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py tests/test_claims.py tests/test_investigation_report.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py tests/test_sql_templates.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
.venv/bin/python -B scripts/load_m02_business.py --verify-only
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

A3-11 完整提交后通过新实例读回同任务、同 Scope、四项引用和 12 条 Claim。未启动提交、重复启动、跨任务同 Scope、错主体、错 Scope、漏引、乱序和重复终态均被拒绝。五个非 ready 终态仅有原因及引用。两条独立连接在读到相同运行版本后同步提交，实测一个成功、另一个 409，数据库只有 validating、running、completed 三条记录。

|范围|实测|退出码|
|---|---|---|
|任务生命周期|7 通过，4.08 秒|0|
|非 ready|6 通过，3.71 秒|0|
|证据、Claim 和报告|42 通过，4.04 秒|0|
|查询、贡献与参考 Oracle|177 通过，11.17 秒|0|
|全量，包含上述专项|635 通过，26.33 秒|0|
|M02 与 G0|双域 11、14 条保持 staged，89 文件、11 主例、65 控制变体、1 衍生 Oracle 通过|0|

增量版本 SHA-256

```text
22466d0f663d6e383728e8294af6072000f22ee7f94f66b186c08d6a9886fea7  sql/g1_task_events.sql
ef57915fb5010f20606e3ff2dd4d5aa2b0d4767a8ce1e8d480706ee7edbed29b  src/dataagentx/task_lifecycle.py
3a498fbf441c609bae17c8f6bed3135b250a4ef9633e5a6606f7b5b1f2167d40  src/dataagentx/evidence_store.py
5b99dcefab13fc06e469889f6de6d8047f7f55523bec281d3f6da78f1b84f6f6  tests/test_task_lifecycle.py
```

## 提交前独立复跑

在新的 PostgreSQL 16.15 隔离双库启用上述测试开关，逐文件执行以下命令。共 55 项通过，0 失败、0 跳过，退出码均为 0。各项已包含在前述全量范围内。

```bash
for test in tests/test_task_lifecycle.py tests/test_stopped_evidence.py tests/test_evidence_store.py tests/test_claims.py tests/test_investigation_report.py; do
    .venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider "$test"
done
```

|模块|通过|耗时（秒）|
|---|---:|---:|
|任务生命周期|7|3.64|
|非 ready 归档|6|3.60|
|证据存储与授权解析|33|2.68|
|Claim|1|0.71|
|报告|8|0.77|

报告渲染完成后，数据库提交仍可能失败，另一执行者也可能抢先提交。只有通过任务归属、证据范围和版本检查，并将终态事件与正文原子写入后，才能确认最终结果。质量阻断即使成功生成说明，任务仍应归入证据不足。
