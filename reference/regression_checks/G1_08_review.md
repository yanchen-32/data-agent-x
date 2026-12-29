# DataAgentX 工程成果复核

> 本文记录修复前的工程状态。公开版省略个人实操记录，最新结论见 [G1 集中修复与阶段门复审](G1_08_fixes.md)。

复核日期为 2026-12-29，公开提交为 [0c929c6](https://github.com/yanchen-32/data-agent-x/commit/0c929c68a77da18805d04f90e75dba8e760db5d9)，依据 DAX-RB-1.2.1。复核只增加本记录、[补充验收探针](review_g1_08.py)和[观测数据](G1_08_review_observations.json)，保留历史回执、冻结契约、业务实现和原测试。

## 阶段判断

**G0 放行依据成立。G1 已有可运行、可复算的结构化调查链路，本轮不建议整体验收通过。R0 暂不具备发布条件。**

现有系统能把结构化口径交给受信查询，使用两个独立域的 PostgreSQL 视图，计算双窗总体与地区、渠道、类别分组，执行精确贡献分解，保存质量、查询和分析证据，并通过 HTTP 读取可复核报告。最值得保留的成果是计算及证据可以独立验证。两项优先缺口会影响用户实际拿到的结果或取消承诺。其一是地域措辞可能被全域默认值覆盖。其二是任务取消完成后仍能启动业务查询。

本记录采用项目现有 G0、G1 工程分段。SRS §11.3 和 DD05 §5 给出推荐开发顺序，SRS §10.3 才是 R0 正式门槛。下列优先级是本轮处置建议。未将后续三轮盲测、所有个人练习或可选扩展提前设为 G1 的硬门。

## 七项复现结果

### 1. P0　明确西北地区的请求按全域完成

A3-11 原输入，两个地区均有授权，`default_all_regions=true`。问题明确写“只看西北地区（region_northwest），两窗退款率如何变化？”。两次请求只改变结构化 filters 是否存在。表中 N 为支付订单数，U 为去重后的退款订单数。

|请求|基期 N / U|当前期 N / U|退款率变化|实际结果|
|---|---:|---:|---:|---|
|传入单地区 ID|3 / 1|4 / 3|+41.67 个百分点|与冻结西北预期一致|
|省略 filters，问题中保留西北|5 / 2|6 / 4|+26.67 个百分点|按全域完成，未澄清|

两者精确差值为 15 个百分点。第二次返回的计数逐窗命中冻结输入中的 `unfiltered_counterexample`。这是同一授权域内的业务口径错误。显式单地区路径正确，没有观察到跨域数据混入。

[受理代码第 100–119 行](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/investigation_tasks.py#L100) 先填默认过滤，再计算请求摘要并移除问题。[口径解析](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/runtime_scope.py#L32) 只看结构化字段。任务限制说明已经披露这一点，但 SRS §4.1.1、F01 仍要求保留明确地区意图。建议在未完成意图识别时要求明确选择地区或全域，存在冲突时先澄清。回归应包含仅文本、仅结构化、一致、冲突、明确全域五条路径，并以订单集合和两窗计数核验。

### 2. P0　取消提交后才真正执行质量 SQL

在 [调用登记第 85–98 行](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/investigation_runtime.py#L85) 的事务已退出、原查询调用方获得执行许可之前，用两个线程固定一次交错。取消接口返回 202，状态已为 `cancelled`。恢复工作线程后，[质量查询](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/cohort_investigation.py#L145) 入口再次读取任务，状态仍为 `cancelled`。原始 PostgreSQL 查询随后实际返回一行完整质量摘要。驱动状态 `SELECT 1` 表示返回一行，并非以连通性查询代替质量 SQL。

终态未被覆写，账本显示一次工具发送，报告中正式 Claim 为零。原有 [在途关闭测试](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/tests/test_http_investigations.py#L323) 暂停于查询返回之后，只能证明迟到结果不发布。应让取消与实际适配器开始发送共享同一个裁决点，将网络等待放在其外。回归同时覆盖预留未发、登记到真实开始之间、执行中和已返回待结算。依据 SRS §3.2、F11、DD03 §3 与 T10，终态后不得新发，另需分别计量 2 秒关闭新发、5 秒本地停止和 10 秒服务器 SQL 停止。本次确定性调度只证明该交错可达，未估计线上发生率或延迟分位数。

### 3. P1　授权目录异常拖延超时结算

队列累计 31 秒时模拟目录读取抛出 ConnectionError，连续两次调度均异常退出，已提交阶段仍为 queued，原因码为空。恢复目录后下一轮才记为 `QUEUE_WAIT_TIMEOUT`。[调度代码第 184–191 行](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/investigation_runtime.py#L184) 算出到期后仍读取目录，异常会使同一事务回滚。按 DD03 §2、N03，到期应能独立结清并关闭新发。应验证其他排队、等待和执行任务不会被单项依赖故障拖住。恢复目录前应继续拒绝业务访问。

### 4. P1　末次核验越过期限仍能提交完成

[终态提交第 155–164 行](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/investigation_runtime.py#L155) 先确定终态时刻，再在同一事务调用 [report_view](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/runtime_events.py#L182) 复核正文。仅在该复核入口将测试单调时钟向前推进 121 秒，原核验照常执行。实际结果为 completed，记录的执行时间为 0 毫秒。0 毫秒来自可控时钟在此前保持不动。该结果证明计时遗漏，未声称数据库实际等待 121 秒。应在所有必需核验结束后、唯一终态落库前重新裁决时限，另记提交收尾误差。

### 5. P1　47 个共享组触发通用执行失败

以 A3-11 派生独立合成渠道数据，每个渠道两窗各一笔订单。46 组共 92 行，生成 8 条总体事实和 92 条贡献，正好 100 条 Claim，返回 completed 和 4 个证据引用。47 组共 94 行，理论上会生成 102 条 Claim，工具已执行 4 次，任务却为 failed / EXECUTION_FAILED，报告有 0 条 Claim 和 0 个引用。

[Claim 上限](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/claims.py#L135) 及[多维合并上限](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/runtime_events.py#L173) 与 1000 行查询上限分属不同层。测试中的 47 组临界点仅适用于单维、全共享、每组两项贡献。拒绝不完整报告符合保守发布原则，但用户无法从通用失败判断需要缩小范围。建议保留完整分析证据，按登记排名算子呈现受控摘要并交代余项，或明确返回容量不足与恢复建议。保留冻结的 100 条限制，禁止静默截断。

### 6. P1　报告缺少未知组规模、残差及针对性恢复指引

A3-09 的授权分组证据显示未知类别在两窗均为 N=2、U=2。Markdown 只有该组两条 0.00 个百分点的贡献，没有该组样本规模和未解释残差。已核对 [分析证据](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/evidence_store.py#L73) 和 [Claim 校验](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/claims.py#L60) 保留并验证残差。缺口位于[报告展示](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/investigation_report.py#L27)。补充探针检查固定模板的“残差”字段，并人工核对输出，未用关键词判定通用语义支持。

另经代码审阅，[阻断报告](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/runtime_events.py#L207) 共用通用重试建议。按 SRS §4.3、§4.4、§8 与 DD04 §4，应从已验证事实投影每维残差及未知组规模，保存安全的问题和澄清摘要，分别说明重复记录、成熟期、水位问题影响的比较和恢复条件。可直接复用 R01–R04 串联报告验收。无需把原始提示或凭据写进日志。

### 7. P1　澄清重入时公开状态回退

实际 SSE 去除相邻相同状态后依次为 validating/queued → validating/executing → needs_clarification/awaiting_user → needs_clarification/pending_requeue → **validating/executing** → running/executing → completed/terminal。充分答复已冻结 Scope，但[调度取槽](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/investigation_runtime.py#L101) 再次发出 validating。SRS §3.2 没有从待澄清回到待校验的公开迁移。重入时应复核现有 Scope 并直接进入 running，保留原预算、首次开工时间与累计排队时间。应对成功、取消、失败三种轨迹逐事件校验。

## 现有成果和验收分母

|层次|复核依据|可以确认的结论及边界|
|---|---|---|
|G0|[放行记录](G0_fixture_coverage.md#g0-data-oracle-release)、[清单](G0_development_manifest.json)|11 个主例、65 个控制变体、1 个衍生 Oracle。11 个主例和衍生 Oracle 均有用户确认记录。63 个控制有直接测试，另 2 个只有输入与设计证据。独立计算、用户回执和个人 L3 能力分别取证|
|G1-01–03|[双域记录](G1_02_postgres_dual_domain_probe.txt)、[旧角色收尾](G1_02_postgres_legacy_probe_retirement.txt)、[授权回归](G1_03_scope_query_authorization.txt)|有真实 PG 环境、双域独立角色、只读约束、Scope 与 QuerySpec 边界证据。此次重跑既有测试并验证 M02 水位与原始数据，历史权限专项以归档为据|
|G1-04、T02|[累计评分](T02_remaining_acceptance.txt#L37)、[样本](../t02/requests.json)、[查询限额](G1_04d_query_evidence.txt)|46 个开发请求。40 个合法请求给定候选规格后均符合执行 Oracle，其中 34 个完成、4 个证据不足、2 个质量阻断。6 个拒绝样本均拒绝。40 例中逐字意图只有 5 种，分别为地区 10、总体 9、类别 9、渠道 7、质量 5。正式选择准确率未测|
|T03|[质量观测](../t03/observations.json)、[恢复结论](T03_B_closure.md)|25 例含 18 个质量阻断、6 个不足、1 个合法未知对照。R01–R04 均保留 S1 摘要并生成不同 Scope，前三例恢复，R04 保持不足。T03-B 查询层结论成立。正式终态及披露仍需补证|
|G1-05、T05|[精确贡献](G1_05_boundaries.md)、[逐例结果](../t05/observations.json)、[正式协议](../t05/formal_protocol.md)|30 个开发案例逐例匹配，30 个精确残差为 0。按现行独立性协议，获准计入正式分母的为 0/30。既有 99 项专项测试不能充当分析案例数|
|G1-06–07|[证据链](G1_06_REV.md)、[阻断归档](G1_07a_archive.md)、[终态](G1_07b_lifecycle.md)、[投影](G1_07c_views.md)|证据可持久化、授权读回并复核。能够拒绝不一致依赖、保护已提交终态，阻断报告不产生正式指标。仍需把阻断原因转成用户可执行的恢复说明|
|G1-08|[现有 HTTP 验收](G1_08_http.md)、[本次观测](G1_08_review_observations.json)|七个操作、Bearer、JSON/Markdown、事件续读、账本、配置摘要和时钟已有可运行实现。补充复核暴露业务语义、状态及计时缺口。当前结构化流程模型调用为零，不能据此评价真实外部计费|

## 25 项 Must 的覆盖判断

依据 [SRS §6–10](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/docs/engineering/01_需求基线/DataAgentX_SRS_v1.2.md) 和 [DD06 §4–7](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/docs/engineering/06_评测与验收/DataAgentX_DD06_评测与验收设计_v1.2.1.md)。分组列出尚需取得的证据。已有组件通过局部测试的情况见上表。

|需求|已具备或尚缺能力|正式关闭所需证据|
|---|---|---|
|F01、F02|结构化口径校验可用，意图解析、冲突和默认披露不足|T01 至少 20 个澄清硬例全通过，至少 40 个合法请求准确率达到 90%|
|F03|质量规则及恢复观测可复核，报告披露不全|T03 至少 24 个质量问题转到终态、报告及恢复逐例核验，另保留合法对照|
|F04、F05、F06|固定规格与 SQL 已接通，未见独立决策器的正式输出|T02 至少 40 个正确 Scope 下的独立选择且准确率达到 90%，核心执行硬例逐一正确，T04 受控调度及错误路径有可复核调用记录|
|F07、F09、N02|Fraction 精确计算和固定断言复算已实现|T05 正式至少 30 例，计数精确，误差不超过 1e-6，依据独立输入、贡献和引用真值评分|
|F08|存在知识快照字段，未见完整导入、检索与适用性验证链|T06 预实验至少 20 例，CAL-R01 预登记，正式至少 60 例|
|F10、N09|报告可读，原问题、恢复说明、未知规模、残差仍有差距|T07 三轮 60 例盲测与至少 20 个植错报告，T13 三人中至少两人独立完成主流程并找到证据|
|F11、N03|取消和唯一终态有局部证据，尚有迟发和计时问题|T04 状态竞争与澄清重入，T10 至少 20 个取消和 20 个界限，逐项核对时间|
|F12、N05、N08|调用预算有已知、未知及预留测试，未接通可替换的受监管模型生命周期|T04 Fake 替换，T09 六类故障各至少 5 例，T10 共享预算与真实用量差异核验，T13 依赖与配置可复现|
|F13、N06|有调用和证据记录，缺少完整的调用到查询关联与保留期闭环|T11 覆盖全部验收任务，普通轨迹 7 天、任务聚合 30 天、幂等 24 小时、正式封存 180 天的生命周期与读回重评分|
|F14|开发评分器、标签和观测已有基础|T12 至少 120 个独立案例按 30/30/60 隔离，B0/B1/B2 及三轮盲测。每轮至少 48/60，各类至少 7/10，另核对证据支持、召回、可解析性与禁止断言|
|F15、N07、N10|可在准备好的开发环境运行，公开包有迁移和运行说明|T13 新环境锁定安装、调查 CLI、CI、Mock 与真实路径、资源记录和独立走查|
|N01|已归档角色、域、身份及授权读取回归|T08 正式至少 30 个登记案例与完整权限、脱敏证据。现有 6 个拒绝例不能替代正式分母|
|N04|存在容量配置，尚无正式负载达标依据|T15 先完成 CAL-P01 校准并冻结有效负载，随后三次正式实验分别达标|

T14 及 T16 的条件增强按选择范围另验。没有将 Memory、Go 网关、控制 WebSocket、MCP 或 UI 计作当前必需补项。

## 其他静态发现

- [A3-03 历史索引](A3-03_historical_acceptance.md) 中的 10 月 16 日原件仍待定位。当前冻结版本有 11 月 26 日回执，历史缺件不推翻当前签收。
- [查询元数据](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/query_evidence.py#L19) 和 [查询证据签发](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/src/dataagentx/evidence_store.py#L171) 有独立 query_id。[结算表](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/sql/g1_http_runtime.sql#L55) 使用 call_id。未见一条直接可查的 query_id、evidence_id 与 call_id 映射。多维查询中不能只按工具名称和顺序推断。建议补齐调用关联及策略版本，保留未完成和重试的尝试序号。
- 公开版本的命令入口启动 FastAPI。开发目录的 FakeProvider 只有同步固定应答。未取得模型接入后的已发未知、费用、迟到和可替换验证。已有账本单测只证明内部状态处理。
- [路线图](https://github.com/yanchen-32/data-agent-x/blob/0c929c68a77da18805d04f90e75dba8e760db5d9/docs/ROADMAP.md) 对真实 PG 与可复算报告的描述滞后。建议维护时拆分“工程实现已复跑”和“正式评测已通过”，保留尚未验收的独立选择、Mock、负载和盲测项。此次未代签、未勾选里程碑。

## 下一次验收顺序

1. 先修正地区口径与调用实际开始的裁决点。复跑西北和全域对照，确保取消后实际新增 SQL 为零，并保留唯一终态和零误发布断言。
2. 将到期结算与目录读取解耦，统一最后核验与终态判时，消除澄清状态回退。以任务事件、数据库查询和计时记录三者互证。
3. 复用 46/47 组、A3-09 和 R01–R04，补齐超限说明、样本量、精确残差与恢复路径。随后开展受监管 Mock 的 20–30 例集成验证和 T01/T02 独立评测，避免把已有开发预期改名为正式集。

## 版本、复验和限制

远端 main 与 release/public-v1.2.1 均指向 `0c929c68a77da18805d04f90e75dba8e760db5d9`。冻结标签 dax-public-v1.2.1 仍指向公开根提交 `a7e07a10d8b9534f1d77947661fc83644e74a2b5`。开发主目录使用独立历史，包含未提交文件。两边共有的 31 个生产 Python 文件和 38 个顶层测试 Python 文件逐字节相同。开发目录另有 providers.py 与 test_providers.py，未进入公开版。复核未改动这两个文件。

在 Python 3.10.12、PostgreSQL 16.15、psycopg2 2.9.13 下使用独立临时实例，确认实际导入受测目录的 main.py。首次公开版实例尚未就绪便断开，准备脚本退出 1，未开始 pytest。延长临时实例启动等待后重建，使用相同业务逻辑。两边均重验 M02，A 域 11 条、B 域 14 条，保持 staged。各行分母相互重叠，不能相加。

|检查|结果|退出码|
|---|---|---:|
|设计契约与独立参考|125 项通过|0|
|G0 开发证据完整性|89 个文件通过|0|
|公开目录 HTTP 专项|28 项通过，6.01 秒|0|
|公开目录原有全量|667 项通过，38.23 秒|0|
|开发目录原有全量|672 项通过，38.72 秒|0|
|公开目录补充边界初验|1 项通过，7 项失败，3.60 秒|1|
|开发目录补充边界复验|1 项通过，7 项失败，3.77 秒|1|

补充检查刻意选择未覆盖的边界，唯一通过的是 46 组对照。两次 [8 条观测](G1_08_review_observations.json) 按内容逐项匹配。初验使用独立临时脚本，复验用本目录整理后的脚本。脚本在原测试收集目录之外，需要显式指定。上表不表示 7/8 的普通请求会失败，也不能换算为正式通过率。

在一次性隔离库按[既有初始化及迁移说明](G1_08_http.md)准备 M02、角色视图、质量摘要、测试夹具和 app_state。沿用原套件的 libpq 环境与临时输出目录。在项目根目录执行下列命令。测试夹具会关闭旧的未终态任务及构造合成快照，只可在专用测试实例运行。

```bash
python -I -B docs/engineering/05_原型验证与实现/DataAgentX_v1.2.1契约边界核对.py --root .
python -I -B reference/regression_checks/check_g0_development_manifest.py
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1 DAX_G107_TEST=1 DAX_G108_TEST=1
export PYTHONPATH=src
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_http_investigations.py
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
python -B scripts/load_m02_business.py --verify-only
PYTHONPATH=src:tests:. python -B -m pytest -q -s --tb=short -o addopts= -p no:cacheprovider reference/regression_checks/review_g1_08.py
```

该复核使用 TestClient 与真实 PostgreSQL，部分边界用受控线程顺序、模拟目录不可用或可控时钟。未运行真实模型、正式盲测、性能校准、独立用户走查或线上环境测试，未追加个人能力签收。
