# G1-06 增量验收与证据链复验

2026-12-25。以 GitHub 两个公开分支实际返回的提交和独立公开检出为基线，不使用主工作区缓存的远端引用判定发布状态。下列 SHA 为修改前所见。未切换或重置任何工作分支。

|位置|main|release/public-v1.2.1|
|---|---|---|
|GitHub 实际分支|7dbaea536186a123c226b46dabfdf2e5bbbb09a9|7dbaea536186a123c226b46dabfdf2e5bbbb09a9|

独立公开检出 HEAD 与 GitHub 一致。公开历史中 `git diff --stat 9f78b16..7dbaea5` 共 15 文件，新增 1948 行、删除 3 行。修改前逐文件比对，13 份字节一致，另两份差异为架构文档早期章节及 06a 记录中本地版本说明。G1-06 的代码、SQL、测试及样本一致。公开提交历史中没有 12 月 23 日的独立提交。

|提交|公开差异|历史执行依据|
|---|---|---|
|12 月 21 日 e63a325|6 文件，+760 / −3|[持久化](G1_06a_evidence.md)，18 项专项、598 项全量|
|12 月 22 日 2588464|5 文件，+252 / −8|[授权解析](G1_06b_resolution.md)，30 项专项、610 项全量|
|12 月 24 日 7dbaea5|8 文件，+944 / −0|[断言与报告](G1_06c_report.md)，39 项专项、619 项全量|

## 能力矩阵

|能力|代码与实测依据|本轮判定|
|---|---|---|
|持久化|[EvidenceStore](../../src/dataagentx/evidence_store.py)、[专项](../../tests/test_evidence_store.py) 的 test_real_chain_and_exact_readback 和 test_persistence_rechecks_compiled_source|发现并修复来源校验缺口。完整 ready 调查跨实例读回，分数、摘要与上游一致，错误来源拒写|
|授权解析|[EvidenceResolver](../../src/dataagentx/evidence_resolver.py)、[关系与撤权测试](../../tests/test_evidence_store.py) 的 test_resolve_hidden_relationships 等|服务层通过。跨任务、域、快照或主体隐藏，损坏不泄露内容。身份和任务目录由测试注入|
|数值 Claim|[构建与重验](../../src/dataagentx/claims.py)、[test_authorized_claims](../../tests/test_claims.py)|通过。按授权计数复算并核对单位、引用、分量、版本、窗口与陈述，拒绝缺项与因果改写|
|确定性报告|[渲染](../../src/dataagentx/investigation_report.py)、[test_report_from_authorized_channel 和 test_report_boundary](../../tests/test_investigation_report.py)|正文通过。相同输入输出一致，撤权后拒绝渲染，覆盖零基期及正负抵消|

## 仅修复持久化入口

依据 DD02 §4。原逻辑接受非空旧模板版本、格式正确但内容错误的参数摘要以及不完整参数名。复用 A3-11 真实调查，每次只改一项，修复前三例均未抛出预期异常。现在 save 在写事务前调用已有 QuerySpec 构造器和编译器，逐项比对当前模板版本、排序参数名及规范参数 SHA-256。未重跑业务 SQL，未改动历史读回规则。每例先核对合法记录，拒绝变体后再确认任务仍只有原四份证据，读回内容不变。此检查依赖受信执行器提供实际 SQL 指纹，不证明任意外部记录的真实性。

本轮不扩大到阻断调查归档、多版本任务、HTTP 身份认证、完整 ReportView、预算计时或正式 T07。未声明 G1 阶段放行。

## 实际命令与结果

使用既有隔离双库初始化流程和外部注入的临时凭据，PostgreSQL 16.15，psycopg2 2.9.2。首次环境准备因 Docker 引擎未启动退出 1，未执行用例。启动后先跑修复前负例，再在新实例复验。DAX_REPORT_SAMPLE 指向临时导出文件。专项与全量有重叠。

```bash
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py -k persistence_rechecks_compiled_source
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py tests/test_claims.py tests/test_investigation_report.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py tests/test_sql_templates.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
.venv/bin/python -B scripts/load_m02_business.py --verify-only
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

|范围|实测|退出码|
|---|---|---|
|来源负例修复前|3 失败，30 未选，0.47 秒|1|
|来源负例修复后|3 通过，30 未选，0.48 秒|0|
|四项能力专项|42 通过，3.85 秒|0|
|查询与贡献回归|177 通过，13.35 秒|0|
|全量|622 通过，23.42 秒|0|
|M02 与 G0|A/B 分别 11、14 条保持 staged，89 文件、11 主例、65 控制变体、1 衍生 Oracle 通过|0|

## 本次 A3-11 端到端回执

真实业务库执行质量、总体和渠道分组查询，贡献计算后写入独立 app_state，再经授权解析、Claim 构建与重验生成正文。以下来自同一次报告导出，临时库已回收。旧示例未覆盖。

基期 1/3，当前期 3/4，增加 41.67 个百分点，相对变化 125.00%。四项贡献 −13/72、25/72、11/24、−5/24，精确合计 5/12，残差为零。独立核对 12 条断言值、正文、逐项引用、Scope 摘要、四份内容摘要和依赖边均通过。

任务 ID 为 62ada737-dc7b-47a0-bb82-e34ef5dcc112 ，Scope SHA-256 为 57c67b8ffc8e0887e8d761b7f1f4241052b31ba5965da5fa87a9cd51025450cd 。

|节点|证据 ID|内容 SHA-256|
|---|---|---|
|质量|d3046716-1af1-48e7-97f1-090b90e7afa1|ea282955bf15f6348a896543aba1972f242780e3d3fe7cb5d03a5a7bdb77274d|
|总体|14b6592f-f431-4374-bf42-74c692941dae|c129a8475b4898894208634f9667628e680628e2ba1e52fd010f36dcb670823b|
|渠道|083c2379-5e76-4d8a-a061-7906a571f639|c7f3d5c3d3221cf36ab2718e2a2a962b9153b5523661849673ea04090f2c8824|
|分析|9ec1c2ce-c7f1-4514-ad04-e41a46d2d49f|885b5888a676d0ab64bb631a008a33fdc3b8342c11b8f0d667d3e65fc852dce2|

本轮代码及专项 SHA-256

```text
32e078a9bf09c87e6f313cda0af0ca1ed207d5a0b17be3adf834f0cfce9d40de  src/dataagentx/evidence_store.py
aea6791369de012740d442d953e2ee62197c319d368cc86957178a44237ea368  tests/test_evidence_store.py
```
