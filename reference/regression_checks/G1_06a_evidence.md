# G1-06a 证据持久化接口与验收

2026-12-21。公开基线 9f78b16。依据 DD04 §2、DD05 §1–3、DD02 §2–4、DD01 授权版本规则、冻结对象 Schema v1.2.1。现有 ItemService 处理基础示例，原查询执行只生成内存记录。此增量复用调查对象，不改动冻结 Schema 或查询计算逻辑。

## 接口和字段来源

[EvidenceStore](../../src/dataagentx/evidence_store.py) 的调用者是受信服务端。上层提供真实任务 UUID、已冻结 Scope 和本次重新取得的 AuthorizationContext。测试用 UUID 仅属隔离任务。存储层不接受外部提交的证据 ID、哈希或任意依赖列表来写入。

|接口或字段|绑定与限制|
|---|---|
|save(result, task_id=…, scope=…, authorization=…)|完整 ready 总体调查返回质量、总体两个 UUID。完整单维度调查再返回分组、分析两个 UUID。先复核可比性和执行来源，再调用原分解算子。全部 ID 在服务端生成，写入失败整笔回滚。重复调用是新一次追加，未实现调用幂等|
|read(evidence_id, task_id=…, scope=…, authorization=…)|重新执行 authorize_scope，按主体、授权版本、域、任务与 Scope 关系读取，再在同一只读事务校验整条上游链。返回内部字典，envelope 为冻结结构，private 为受控存储字段，禁止整体当成 HTTP 响应|
|身份与关系|evidence_id、query_id、analysis_id 各为独立 UUID。task_id 由上层提供。首写 evidence_scopes 绑定一个任务到主体、授权版本、域、scope_id、scope_version、scope_hash。复合外键限制证据所属范围。scope_id 存于内部关系，不增补到外部 Schema|
|quality|QualitySummary、CohortReadiness 与 Scope 形成来源，source_id 为快照 ID，version 为质量 profile。仅保存通过的完整调查，payload 含 comparable、issues 和 checked_snapshot_hash。快照规则与质量规则均核对|
|query|QueryEvidence.as_record() 存于 private.details，保留模板和指标版本、快照、水位、SQL 与安全参数指纹、列型、行数和耗时。QueryPayload.rows 取自同次 comparison 或 dimension_rows。总体维度及组 ID 为 null。source_id/version 取模板及其版本。拒绝截断和行数不符，不保存原始 SQL 与连接凭据|
|analysis|由 decompose_rate_change 生成 RateDecomposition。source 指算子与方法版本。AnalysisPayload 按组、分量输出跨窗 ratio、window_index=null 及残差。仅输出适用分量，服务端在 private.details.fractions 同序保留分子分母。组窗权重可用分组与总体 N 重建|
|精确值|内部用 Fraction，query 可从整数 U/N 恢复。写入规范十进制字符串采用 50 位有效数字、ROUND_HALF_EVEN、去无效尾零。不得将循环小数的十进制投影当成原始精确分数|
|哈希约定|UTF-8、键排序、紧凑 JSON、保留数组顺序、拒绝 NaN 和无穷。source.content_hash 为内部来源包（scope_id、details、有序上游内容哈希）的 SHA-256。envelope.content_hash 覆盖去掉自身 content_hash 的整个 envelope，含来源和有序上游 ID。两个字段语义不同，均不授予访问权|

依赖固定为质量无父节点，两条查询各依赖同一质量记录，分析按顺序依赖总体、分组查询。写前及读回均检查类型、父节点存在、无环、无重复、任务与 Scope 一致、完整性和双层摘要。重算单个上游的哈希仍会与子节点留存摘要冲突。哈希不能抵御同时改写全链及摘要的特权方。

## 初始化与复验

管理员在专用测试实例建立业务库和 app_state 两个数据库，业务侧沿用 G1-04 初始化。应用库在新库中一次性执行下列命令，角色密码由外部临时配置。业务库已有 PUBLIC CONNECT 收尾。证据角色无表所有权、UPDATE 或 DELETE 权限。应用读写使用独立连接并检查实际库及 session_user、current_user。凭据通过 libpq 注入。

```bash
createdb -U dax_g1_admin app_state
psql -X -v ON_ERROR_STOP=1 -U dax_g1_admin -d app_state < sql/g1_evidence_store.sql
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py tests/test_sql_templates.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
.venv/bin/python -B scripts/load_m02_business.py --verify-only
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

实际环境 PostgreSQL 16.15、psycopg2 2.9.2。建库和 psql 在一次性容器内执行，Python 使用项目虚拟环境和既有驱动路径。指定 DAX_EVIDENCE_SAMPLE 可导出本轮合成 envelope 到临时文件。[归档样本](G1_06a_envelopes.json) 来自修正后的首次成功读回，四个 ID 仅在那次隔离库有效。系统 jsonschema 3.2.0 用 Draft7Validator 核对冻结 EvidenceEnvelope 所用的兼容字段与引用，四份均通过。未宣称完整 Draft 2020-12 一致性验证。

A3-11 真实单地区渠道调查在新连接读回后，原 QueryEvidence 各字段逐项规范化比较一致。基期退款率 1/3，当前 3/4。四项贡献精确值依次为 −13/72、25/72、11/24、−5/24，合计 5/12，残差为零。测试覆盖授权撤销、异任务、异 Scope、替换上游、父节点缺失、篡改行或来源、循环引用及父节点重算哈希。强制第二条插入发生主键冲突后，任务绑定和证据均没有残留。双业务角色不能连应用库，证据角色不能连业务库或修改已有证据。

## 回归结果与边界

测试运行于含未提交增量的工作区，增量版本由下方文件摘要标识。以下各项最终退出码均为 0，专项与全量存在重叠。

|范围|实际结果|
|---|---|
|未启用数据库的证据专项|7 通过，11 跳过，0.10 秒|
|独立临时库证据专项|18 通过，0 跳过，1.12 秒|
|查询、贡献及参考 Oracle|177 通过，11.66 秒|
|全量|598 通过，17.13 秒|
|M02 只读复核|A 域 11 条，B 域 14 条，均保持 staged|
|G0 清单|89 个文件，11 主例、65 控制变体及 1 衍生 Oracle 通过|

首次数据库专项退出码 1，7 通过、9 个准备错误，修正任务绑定七列的参数占位后复验通过。加入样本检查后首次离线专项退出码 1，7 通过、1 跳过、10 个准备错误。未启用数据库时夹具提前导入驱动，现已在夹具初始化前判断跳过条件。最终数据库专项在新实例中全部执行。

证据 ID 用于定位记录。内容哈希用于比对内容和依赖的完整性，无法单独证明签发者身份，也无法抵御有权重写整条链及全部摘要的主体。凭证用于认证身份，每次访问还需按当前授权和任务范围判断。持有 ID 或哈希均不授予访问权。个人独立解释待本人完成，未登记 L3。

## 本次增量文件 SHA-256

```text
17300f995a869a77332dac6f89b6abb47f5935b64c865e4808d35f0060178b8d  src/dataagentx/evidence_store.py
e350329d0a7a3624e49f481cfd6ca07b8c3dcdd2fe1c26592c0cd9ce71d3160c  sql/g1_evidence_store.sql
d86d8c26f33f366e7eedd2648269438bde3fcd47646c4e35d63f1b333525c1c7  tests/test_evidence_store.py
da1276c89a65886e4d9e7918d012a565e2b687904119ba0d8e9169dcd613559f  reference/regression_checks/G1_06a_envelopes.json
```
