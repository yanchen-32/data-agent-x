# G1-07c 持久化任务目录与公开字段验收

2026-12-28，公开基线 847df00。依据 SRS §3.2、DD01 §1–2、DD04 §2–4、DD05 §1–4、冻结 OpenAPI 和对象 Schema v1.2.1。上一版 TaskLifecycle.read 需要外部传入 Scope，EvidenceResolver 的测试通过临时函数提供口径。原任务绑定只有范围标识和摘要，无法恢复未产生证据的任务，也没有报告身份。

## 读取边界

- 由服务端装配 `EvidenceResolver(store, current_reader=...)` 与 `TaskViews(store, current_reader=...)`。对外参数只有 task_id，getEvidence 另需 evidence_id。每次重新认证，读取者能力由受信服务端核定。正式装配不提供旧测试的 task_scope 回调。不存在创建事件时，不以单独的 evidence_scopes 记录或调用方口径替代。
- [目录](../../src/dataagentx/task_directory.py)在同一只读事务内按任务、域、主体、auth_version 查找创建事件。用当前授权与原始字段调用 freeze_scope，复核已批准快照、规则版本、指标版本、地区授权、Scope ID、版本、哈希以及规范化完整内容。随后复用存储层绑定校验。内部 TaskLifecycle.read 仍供可信调用方使用，不直接外发其返回值。
- [任务事件 SQL](../../sql/g1_task_events.sql)可在 G1-07b 表上执行。新增列允许旧记录为空，未回填。新创建事务保存 frozen_scope 与 snapshot_rule_version，唯一终态提交同时保存 report_id 和 report_version=1。报告 ID 由服务端生成，有唯一索引。旧任务缺少创建快照时隐藏，无法凭摘要恢复授权。旧报告身份缺失也不临时签发。
- 以下 task 和 report 的 200 仅表示最小服务层投影成功。预算、三时钟和 config_hash 是完整 Schema 必填项，现阶段不得将这些字典直接接入冻结 HTTP 响应。未修改 Schema，未伪造工具、模型调用或令牌用量。

## 字段与状态映射

|对象|公开字段|可信来源|
|---|---|---|
|TaskView 子集|schema_version、task_id、scope|契约常量、已授权任务及重建后的 ScopeSpec.as_payload()|
|TaskView 子集|status、phase、state_version、reason_code|最新已提交 task_events 行，状态顺序按版本确定|
|TaskView 子集|updated_at、terminal_at|recorded_at 规范化为 UTC 六位小数。非终态 terminal_at 为 null，终态取该行时间。记录时间不当作事务提交瞬间或三时钟|
|TaskView 子集|clarification、limitations|当前四种状态无开放澄清，返回 null。明确披露支持范围|
|TaskView 未提供|cancel_requested、budget、timing、config_hash|尚无取消登记、账本、累计计时或冻结执行配置摘要|
|ReportView 子集|schema_version、report_id、report_version、task_id、scope_hash、terminal_status|契约常量、终态持久化身份、授权绑定和最终状态|
|ReportView 子集|claims、evidence_refs、quality_summary、limitations、markdown|重读引用并校验完整上游，在同一事务按原算子重建，与已提交正文规范比较。完成态取已存正文，证据不足态仅从既有原因生成摘要，claims 为空|
|ReportView 未提供|budget、timing、config_hash|与任务同源缺口，不用事件间隔或 Scope 哈希代替|
|getEvidence|schema_version、evidence_id、task_id、domain_id、scope_version、scope_hash、source、upstream_ids、complete、kind、payload、content_hash|按任务与证据 UUID 读取，复核依赖图与摘要，仅返回原 EvidenceEnvelope|

内部不外发主体、授权版本、数据库目标、事件原始 body、previous_version、私有来源明细、精确分数副本或异常堆栈。投影仅支持现有单维度完整链与有质量证据的阻断链。复核使用当前实现的模板与算子，未来改版需保留对应版本才能重验旧报告。

|条件|任务|报告|证据|
|---|---|---|---|
|validating / queued / 0|200，口径已冻结|409|无目标时 404|
|running / executing / 1|200|409|本任务已提交证据 200|
|completed / terminal / 2|200|200，A3-11 四份引用、12 条 Claim|授权逐 ID 读取 200|
|insufficient_evidence / terminal / 2|200，DATA_NOT_COMPARABLE|200，仅原因、限制与引用，不生成比较|保留已执行证据|
|认证缺失、路径非法|先认证 401，合法身份的格式错误 400|同左|同左|
|跨主体、撤权、未知任务、缺失历史口径|404|404|404|
|同主体跨任务证据、未知证据|不适用|不适用|404|
|未通过正文重验|不外发正文|脱敏 500|单独按证据核验|

## 实际测试

[新增专项](../../tests/test_task_views.py)使用独立读取实例，不注入临时目录。测试同一读取者的授权变化、不同主体、地区撤权、快照缺失或 staged、指纹与版本替换、跨任务同 Scope、未知对象、旧记录无口径、报告正文篡改、非终态未就绪及三类终态不足摘要。字段按白名单精确比较。

首次离线收集 8 通过、30 跳过。Docker 引擎未运行导致首次准备退出 1，启动后在 PostgreSQL 16.15、psycopg2 2.9.2 隔离双库复验。沿用 G1-07b 初始化，先执行 847df00 的任务事件 SQL，再执行本轮升级 SQL。

```bash
psql -X -v ON_ERROR_STOP=1 -U dax_g1_admin -d app_state < sql/g1_task_events.sql
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1 DAX_G107_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_task_views.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_task_lifecycle.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_stopped_evidence.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py tests/test_claims.py tests/test_investigation_report.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py tests/test_sql_templates.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
.venv/bin/python -B scripts/load_m02_business.py --verify-only
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

|范围|实测|退出码|
|---|---|---|
|任务目录与公开投影|5 通过，3.66 秒|0|
|任务生命周期|7 通过，3.53 秒|0|
|非 ready 归档|6 通过，3.15 秒|0|
|证据、Claim 与报告|42 通过，3.25 秒|0|
|查询与贡献|177 通过，10.86 秒|0|
|全量，含上述专项|640 通过，28.87 秒|0|
|冻结输入与 G0|M02 双域 11、14 条保持 staged，89 文件、11 主例、65 控制变体、1 衍生 Oracle 通过|0|

增量版本 SHA-256

```text
09049a8c643b03e20c341982f4aefbdbf4da6f87cae56357571da4f5ab64f2a6  sql/g1_task_events.sql
a20680c45b8f049c66f7c96b21b7c3d866c5b6341a1a773c29ff897d819f00d4  src/dataagentx/task_directory.py
94c2bbdef4a791c13e27db019015b2b4613afd42c9288825e929cca6ed9c2175  src/dataagentx/task_views.py
bea9f1e5b2974a0d31d067d1439576e71b2c51771feb2d500117e19e7bc35e4c  src/dataagentx/task_lifecycle.py
4246a64b213e31f60b53cb83f124585287d0ec67b5c9f7aeba517c87be313ccf  src/dataagentx/evidence_resolver.py
3bc0b53be1fae1373fe7e5027e92e2419fc7267a3d47cd58644c9a33242c85ff  tests/test_task_views.py
```

## 2026-12-29 增量复验与终态可见性

### G1-07c-REV 与 G1-07c-04

核对昨日公开检出的提交历史。7d4456b 实现任务目录与公开字段投影，81975f2 只增加独立条件更新练习。修改前，上节六个 SHA-256 全部相符，架构文档的本轮相关段落与公开版一致。使用 PostgreSQL 16.15 和 psycopg2 2.9.2，从 847df00 的任务事件表执行升级，在第一套临时双库复跑原始 test_task_views.py，5 通过，3.77 秒，退出 0。

|核对入口|实际结果|
|---|---|
|[任务目录](../../src/dataagentx/task_directory.py)|按创建事件恢复 Scope，重检主体、域、授权版本、地区、快照与规则版本。缺少冻结口径时隐藏任务|
|[任务与报告](../../src/dataagentx/task_views.py)|合法读取成功，非终态报告 409。错误主体、撤权和未知任务 404。篡改已提交正文返回脱敏 500|
|[证据读取](../../src/dataagentx/evidence_resolver.py)|默认路径不注入临时目录，同主体同 Scope 跨任务替换证据和伪造 ID 均返回 404。逐条读回与已授权 envelope 一致|

G1-07c-04 指定的服务层读取链路已满足，跳过重复开发。完整 HTTP TaskView、ReportView 仍缺 budget、timing 和 config_hash，TaskView 还缺 cancel_requested。未接入 HTTP Bearer。当前测试由服务端提供认证上下文。旧任务缺失创建快照时不补造口径。本轮没有修改生产代码、表结构或冻结契约。

### G1-07c-05 专项

[测试代码](../../tests/test_task_views.py)在第二套临时双库使用实际 TaskLifecycle.finish 和 PostgreSQL 事务。测试仅在写连接上下文退出前插入同步等待，未模拟查询结果或替代提交。写端确认版本 2 已插入，且含报告 ID 和 12 条 Claim，再允许读端发起独立请求。同步依靠事件信号，不依赖固定睡眠。

|观察点|实际结果|
|---|---|
|写端已插入终态，尚未提交|独立读端仍为 running、版本 1、terminal_at 为空。报告返回 409 REPORT_NOT_READY，仅含错误封装。此前独立提交的分析证据仍可按授权读取|
|强制回滚|版本 2 未留存，读端仍为 running 且报告 409。使用原版本重试可以提交|
|直接提交或回滚后重试成功|任务变为 completed、版本 2。公开终态时间、报告 ID、版本、状态及正文均与持久化事件相符|
|重复读取|两条路径各重建读取服务三次，任务和报告逐字段相同。事件总数仍为三，整行内容及 PostgreSQL xmin 未变化|
|五种证据不足投影|重复订单、摘要不完整、退款水位不足、空窗、分组超限均只展示原因和限制，claims 为空。逐项读取引用，质量不可比，查询行为空，仅超限分组标为截断，无分析引用|

上述验证针对独立请求各自的事务快照。若提交发生在两次请求之间，两次请求可看到不同版本。测试不承诺跨请求共享快照。

沿用上节命令与开关。首次 Docker 引擎检查未就绪，启动后执行真实数据库回归。离线收集时跳过的 9 项不计入通过数。下表各专项均包含在全量内。

|范围|结果|退出码|
|---|---|---|
|任务目录、授权与公开视图|9 通过，6.37 秒|0|
|任务生命周期|7 通过，3.65 秒|0|
|非 ready 存储|6 通过，3.44 秒|0|
|证据、Claim 与报告|42 通过，3.40 秒|0|
|查询、贡献与参考 Oracle|177 通过，10.67 秒|0|
|全量|644 通过，31.86 秒|0|
|M02 只读复核与 G0 清单|A/B 分别 11、14 条保持 staged，89 文件、11 主例、65 控制变体、1 衍生 Oracle 通过|0|

上节摘要对应修改前的 7d4456b。本轮只更新专项测试及本记录，当前测试文件 SHA-256 如下。

```text
aa17263b7dfa5944cd039f368291ad4d27063e5337ccb818783a623f4f4e68b8  tests/test_task_views.py
```
