# G1 集中修复与阶段门复审

核对日期为 2026-12-29，契约基线为 DAX-RB-1.2.1。**G1 的确定性调查链路通过本轮工程复验。原复核 7 个失败项和 1 个对照项全部通过。R0 仍未达到发布条件。**

本次采用 [G0 放行记录](G0_fixture_coverage.md#g0-data-oracle-release)中对 G1 的定义，覆盖真实 PostgreSQL 只读查询、受控调查、可复算报告与关联任务的状态和取消。开发顺序依据 [SRS §11.3](../../docs/engineering/01_需求基线/DataAgentX_SRS_v1.2.md) 和 [DD05 §5](../../docs/engineering/04_详细设计与实现准备/DataAgentX_DD05_存储接口与集成_v1.2.1.md#integration)。正式发布另按 SRS §10.3 和 [DD06](../../docs/engineering/06_评测与验收/DataAgentX_DD06_评测与验收设计_v1.2.1.md)判定。

## 原差异逐项核对

[修复前复核](G1_08_review.md)保留技术结论，[原观测](G1_08_review_observations.json)保持原样。[原补充探针](review_g1_08.py)的 SHA-256 未变。[本轮观测及版本指纹](G1_08_fix_observations.json)记录实际执行的数据、时间及文件内容。下表的 N 为支付订单数，U 为退款订单数。

|原差异及依据|本轮观测与结论|专项证据|
|---|---|---|
|地区意图被默认全域覆盖，SRS §4.1.1、DD02 §2|A3-11 仅写西北、写 ID 或给一致的结构化过滤，均得到两窗 N/U 为 3/1、4/3。明确全域得到 5/2、6/4。冲突先澄清，部分答复不触发默认值，补答其他字段不能偷换已确认范围。|[地区测试](../../tests/test_g1_region_intent.py)|
|取消后仍可能启动 SQL，SRS §3.2、DD03 §3|在质量、总体、分组的实际驱动启动前分别取消，最终已发为 0、1、2 次。贡献算子启动前取消只计已完成的 3 次查询调用。撤权、到界可以关闭发送，未发预留释放。在途取消保留已发记录，只有一个终态，未发布 Claim。|[启动与结算](../../tests/test_g1_dispatch.py)|
|目录不可用拖延到期，DD03 §2|授权读取前后均检查期限。排队 30 秒、人工 1800 秒、执行 120 秒含等号。目录故障下排队 31 秒的任务在恢复前已记为 QUEUE_WAIT_TIMEOUT，其他未到期任务保留。|[时钟与调度](../../tests/test_g1_timeline.py)|
|末次核验漏计，DD03 §2|模拟核验耗时 119 秒时完成，120 和 121 秒时以 ACTIVE_DEADLINE_EXCEEDED 结束。121 秒样本记录 121000 毫秒。取消、到界或撤权先提交后，候选报告均不能覆盖终态。|[终态核验](../../src/dataagentx/investigation_runtime.py)|
|充分答复后退回 validating，SRS §3.2、DD03 §2|SSE 从 needs_clarification/awaiting_user 经 needs_clarification/pending_requeue 直接进入 running/executing。完成、取消、重排队到界三条轨迹都保留首次开工时间、原 Scope 和累计时钟。|[重排队测试](../../tests/test_g1_timeline.py)|
|47 个共享组触发通用失败，DD04 §4、ReportView|46 和 47 组均完成，各 100 条 Claim、4 次调用、4 个引用。真实库另验 500 个共享渠道与三维报告，以及 1000 行完整、1001 行截断。截断保留证据并阻断比较与分解。|[报告容量](../../tests/test_g1_report_capacity.py)|
|未知规模、残差和恢复条件缺失，SRS §4.3–4.4、§8|A3-09 未知组两窗 N/U 均为 2/2，未解释残差为 0。仅当前窗出现时，基期样本 0、退款率未定义。重复订单、产品关联缺失、水位、成熟期、空窗和截断各给出恢复条件。只补退款水位后仍未成熟的 R04 变体继续阻断。|[报告模板](../../src/dataagentx/investigation_report.py)和[恢复原记录](T03_B_closure.md)|

### 地区来源与澄清

服务端在现有 `DAX_AUTH_FILE` 的各个 `scopes` 条目中可提供 `region_labels`，键为该快照登记的地区 ID，值为目录名称或空值。以下只示意一个范围条目的字段，省略快照身份及其余配置。

```json
{
  "region_labels": {
    "region_northwest": "西北",
    "region_southeast": "东南"
  }
}
```

受理时先交叉核对文本与显式字段。重名、多地区、范围冲突或检测到未解析限定条件时，要求在 `filters.region_ids` 确认一个获授权 ID，或在全域获授权时用空数组确认全域。直接指定未授权范围返回 403。没有地区意图和显式过滤时才使用当前登记范围的合法默认值或获授权的全域默认。默认来源在 TaskView 和 ReportView 披露。

A3-11 的 HTTP 测试配置从冻结输入的 `dimensions.regions` 读取名称，没有从预期结果取标签。原断言和原补充脚本未改。无名称目录的分支另验了裸 ID、普通默认请求和无法核对的地区名称。实现采用有限规则，未测量任意自然语言的识别准确率。

### 调用与计时

[发送裁决](../../src/dataagentx/investigation_runtime.py)在取消共用的锁内复核任务、授权、Scope、期限和预留，然后由[异步驱动](../../src/dataagentx/runtime_postgres.py)启动业务 SQL，锁外轮询结果。原探针暂停的位置现在已位于驱动启动之后，所以其计数为 1。新增测试直接观察驱动启动，并在准备结束、真实发送前控制线程顺序，单独证明取消先到时没有新增业务发送。

在专用实例持有测试表锁，通过 PostgreSQL 等待关系核对业务连接 PID。保持锁直到后端退出，全程使用单调时钟。以下三列均从触发动作前起算，最后一列是确认后端已退出的时刻。各列是同一次运行的累计耗时。

|已确认服务器等待后触发的动作|接口或调度返回|本地工作线程返回|观测到后端退出|
|---|---:|---:|---:|
|显式取消|15.85 ms|36.89 ms|38.18 ms|
|可控执行时钟推进至 120 秒并调度|13.07 ms|39.87 ms|41.00 ms|

SQL 独立超时控制把语句限额设为 1 秒，实际返回 DB_TIMEOUT，调用结算为 error。支配调查总时限的执行到界仍优先结算为预算终止。另一次真实单调时钟调查的执行时间为 285 ms，末次核验 14.86 ms 包含在内。从终态判时到工作线程返回另观察到 8.27 ms，包括写入与提交收尾。这些是隔离实例中的单次观测。

短暂写账故障分别覆盖追加失败、提交前失败和提交成功但回执丢失。按调用 ID 与 Scope 恢复已发记录，各结清一次。此补偿依赖当前进程仍存活，未证明业务驱动启动与状态库提交之间发生进程崩溃时的跨库原子性。

### 报告容量与兼容性

新任务配置摘要绑定 `verified-group-summary-v2`。每个维度从完整证据复算所有分量，再分配整份报告的 100 条 Claim。未知组优先保留，其他组按精确分量绝对值之和降序，同分按 ID 升序。一个共享组的组内与结构分量成对展示。单维、无未知组时，若需摘要，8 条总体事实、1 条残差和 5 条余项事实后能展开 43 个共享组。因此 46 组对照也会显示余项，完整证据分别保留 92 和 94 个分量。

余项列出完整组数、余项组数和正、负、净贡献。每维只将净贡献加回一次，使用精确分数核对守恒。分组查询截断时不进行摘要计算。离线控制还覆盖三维各 500 个共享组、相反分量抵消、余项中单个分量被改动及跨维度总体不一致。封存的 A3-11 旧正文仍按原策略复核，12 条历史 Claim 保持不变。

## 最终回归

公开对照基线为 `0c929c68a77da18805d04f90e75dba8e760db5d9`。本次增量在开发工作区和该提交的独立本地副本分别运行。开发目录与副本共有的 32 个生产 Python 文件和 42 个顶层测试文件逐字节相同。开发目录独有 `providers.py` 和 `test_providers.py`，多出 5 个用例。未把本轮工作树标成远端提交。

|最终检查|实际结果|退出码|
|---|---|---:|
|集中修复与原探针|129 通过，40.75 秒，零失败、零跳过|0|
|开发目录全量|765 通过，67.15 秒，零失败、零跳过|0|
|公开基线加修复的本地副本全量|760 通过，67.56 秒，零失败、零跳过|0|
|M02 复验|三次均验证 A 域 11 条、B 域 14 条，两份原快照均为 staged|0|
|冻结证据完整性|89 个文件、11 个主例、65 个控制变体、1 个衍生 Oracle|0|
|契约及独立参考检查|125 项通过|0|
|Ruff 0.16.8|10 个生产文件、5 个测试文件通过|0|
|隔离构建与导入|本地副本构建 wheel，在独立安装目录成功导入新模块、2 份冻结资产和 7 个调查操作，未携带开发版 Provider|0|

专项分母为 8 个原探针、28 个原 HTTP 测试和 93 个新增测试。新增测试包括地区 45 项、调用 12 项、时钟 15 项和报告 21 项。常规全量仅自动收集 `tests/`，包含这 28 和 93 项。原探针须单独指定。各行不能相加或折算为独立业务案例数。

**修复过程中的失败**。首次发送专项 8 通过、1 失败，退出码 1。模拟驱动启动后首次写账失败，已发计数误为 0，已增加按调用身份补记和提交前后故障测试。地区与报告首次联跑分别为 82 通过、3 失败及 16 通过、10 失败，退出码均为 1。普通连词“与”被误当作地区并列，导致报告未就绪。收窄匹配并保留原问题后，相关组合复跑 64 项通过。中途离线 HTTP 尝试未返回，已经中断，最终使用隔离实例完成。数据库日志中的语句取消、超时及并发提交版本冲突为对应负例触发，最终逐例断言均通过。

### 复验条件与命令

Python 3.10.12、PostgreSQL 16.15、psycopg2 2.9.13。仅使用可丢弃的测试实例。测试夹具包含合成 approved 快照、重启结算及临时持表锁。按[现有配置与迁移说明](G1_08_http.md)准备临时角色、仓库外的 libpq 凭据和可写的测试输出路径。业务库为 `dax_g1_probe_db`，证据库为 `app_state`。每轮先装载 M02，再按顺序执行以下 SQL。质量脚本重复一次以验证重入。

1. 业务库执行 `sql/g1_domain_authorization.sql`、`sql/g1_retire_legacy_probe.sql`、两次 `sql/g1_registered_quality.sql` 及 `tests/fixtures/g1_04_cohort_totals.sql`。
2. 证据库执行 `sql/g1_evidence_store.sql`、`sql/g1_task_events.sql` 和 `sql/g1_http_runtime.sql`。
3. 为两业务角色和证据角色分别配置临时连接，设置 `DAX_EVIDENCE_SAMPLE`、`DAX_REPORT_SAMPLE` 和 `DAX_STOPPED_DIR` 指向仓库外独立路径。下列 Python 使用项目虚拟环境，启动时已检查实际导入受测目录。全量和专项分别在新实例运行，结束即清理实例。

```bash
export PYTHONPATH=src:tests:.
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1 DAX_G107_TEST=1 DAX_G108_TEST=1
python -B scripts/load_m02_business.py
# 完成上述 SQL 初始化和临时连接配置后，在各自实例选择专项或全量。
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider -s reference/regression_checks/review_g1_08.py tests/test_g1_region_intent.py tests/test_g1_dispatch.py tests/test_g1_timeline.py tests/test_g1_report_capacity.py tests/test_http_investigations.py
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
python -B scripts/load_m02_business.py --verify-only
python -I -B reference/regression_checks/check_g0_development_manifest.py
python -I -B docs/engineering/05_原型验证与实现/DataAgentX_v1.2.1契约边界核对.py --root .
ruff check --no-cache src/dataagentx/{claims,cohort_investigation,investigation_report,investigation_runtime,investigation_tasks,postgres_query,runtime_events,runtime_postgres,runtime_scope,task_lifecycle}.py tests/test_g1_{dispatch,region_intent,report_capacity,timeline}.py tests/test_http_investigations.py
python -B -m pip wheel --no-index --no-build-isolation --no-deps --no-cache-dir --wheel-dir "$WHEEL_DIR" .
python -B -m pip install --no-index --no-deps --no-cache-dir --no-compile --target "$CHECK_DIR" "$WHEEL_DIR"/*.whl
```

构建和安装命令中的 `WHEEL_DIR` 和 `CHECK_DIR` 分别表示此次构建和独立安装的临时目录。构建检查复用原虚拟环境中的已安装依赖，未进行新环境依赖锁定验收。

## 阶段门边界

**工程结论**。本批七个差异均有关闭依据，保留 G0 结论。真实 PG 的确定性链路可以作为后续有界模拟集成的基线。本次没有接入新模型、扩展工具或批准原始快照。

**仍开放的正式验收**。以下项目按原验收分母管理，不把后续里程碑提前计入本次修复。

|项目|本轮证据可支持的结论|正式关闭所缺证据|
|---|---|---|
|T01、T02|地区规则回归通过。[T02 开发执行](T02_remaining_acceptance.txt)的 40 个合法请求及 6 个拒绝请求仍按原分层计分。|T01 至少 20 个澄清硬例全过、至少 40 个合法请求准确率达到 90%。T02 至少 40 个正确 Scope 下的独立选择，准确率达到 90%，另核对执行与拒绝。选择评分仍未测量。|
|T03、T05|[T03-B](T03_B_closure.md)保留 25 例开发处置与 4 条恢复链。本轮补充代表性终态报告。T05 的 30 个开发案例仍按[独立性协议](../t05/formal_protocol.md)隔离。|T03 至少 24 个正式质量案例逐一绑定处置、恢复和终态。T05 至少 30 个封存的独立分析案例，当前开发集获准计入正式分母为 0。|
|T04、T09、T10、T11|已取得实际 SQL 启动顺序、短暂写账故障、最后核验和局部取消计时。|仍需有界 Mock、故障与重试矩阵、至少 20 例取消及 20 例界限的独立计时，覆盖 2/5/10 秒要求。需补齐调用、查询、证据的直接关联和留存期追溯。未验证网络长期中断下的取消上界。|
|R0 与个人能力|本轮验证结构化调查，模型调用为零。|其余 Must 沿用[原复核清单](G1_08_review.md)，包括知识、报告盲测、成本、负载校准、复现和独立走查。个人 L3 继续按本人实操证据认定。|
