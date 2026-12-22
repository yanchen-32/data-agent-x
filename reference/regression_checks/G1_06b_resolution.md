# G1-06a 增量验收与 G1-06b 授权解析

2026-12-22，公开基线 e63a325。依据 DD01 §1–2、DD04 §2、DD05 的任务与 Scope 关系、getEvidence 和冻结 OpenAPI。复用[昨日存储契约和样本](G1_06a_evidence.md)，未修改历史观测或冻结输入。

## G1-06a-05 前置验收通过

- 昨日存储源文件、建表 SQL 和样本的摘要复核通过。原测试已跨实例读回。本次增加独立实例再次读回、逐对象相等及来源和内容摘要重算。开发解析前，PostgreSQL 16.15 双库专项 18 通过，退出码 0，1.29 秒。
- A3-11 渠道调查在写事务关闭后继续使用新连接。总体和分组 QueryEvidence 与原执行记录规范化后一致。整数 U/N 可恢复精确退款率 1/3 和 3/4。按分子分母还原的贡献与分解对象逐项相等，变化 5/12，残差为零。
- 两项查询共用质量父节点，分析依次引用总体、分组。逐层比对上游 ID 和摘要，缺失、替换、循环、内容或来源损坏均拒绝。此项验证覆盖存储实例重建，未模拟数据库崩溃恢复。
- 本轮最终专项中的总体查询 ID 为 `bcaf91a1-aa47-48f8-9315-5a302269d313`，内容 SHA-256 为 `c302034bc113543b8c78397dd09b8a9751311b8ac79e2d9276bd7ec3927f28e2`。该 ID 只在已回收的临时库中有效。

## G1-06b-01/02 接口与实测矩阵

[解析入口](../../src/dataagentx/evidence_resolver.py) 对应 GET /v1/investigations/{task_id}/evidence/{evidence_id}。输入仅为两个 UUID 字符串，输出为状态码与响应对象。current_reader() 每次取得服务端认证且具备本人证据读取能力的 AuthorizationContext。task_scope(task, auth) 按主体查找当前可见的冻结 Scope，不可见返回 None。两者仅由服务端装配。即使任务查找返回其他有效范围，[存储层](../../src/dataagentx/evidence_store.py) 仍按持久化绑定查验。内部 read 返回的 private、精确分数及诊断信息不对外返回。

|已执行条件|返回与判定|
|---|---|
|本人同任务、域、Scope、授权版本、approved 快照、地区与依赖链有效|200，四份返回值逐项等于内部 envelope，含两项 query|
|无认证且路径错误|401，先认证，未查任务|
|任一路径 UUID 格式非法|400，仅列字段名|
|跨域同快照 ID、同域换快照、快照摘要变化或回到 staged|404，隐藏关系|
|主体替换、授权版本更新、地区授权撤销|404，同一解析器不会复用上次成功授权|
|同主体同 Scope 两个真实任务间替换证据 ID、任务不存在、伪造合法 UUID|404，统一 NOT_FOUND|
|已授权查询行被篡改、读取依赖该行的分析|500，统一 INTERNAL_ERROR，无业务内容|
|连接工厂模拟驱动不可用|503，可重试，不透出驱动异常|

失败响应按 ErrorEnvelope 核对 request_id、code、message、retryable、details 全部字段。显式未授权域或地区请求按 DD01 为 403，本入口没有该类输入。未挂 HTTP 或真实 Bearer，读取者与任务目录由测试注入。尚缺持久化任务生命周期、多版本 Scope、阻断证据、TTL 和报告集成。未验收这些能力。

证据 ID 定位对象。内容哈希校验所读内容与依赖摘要的一致性，无法独立保证签发者身份。凭证用于认证，授权由当前权限、任务归属与冻结范围共同决定。即使 ID 和摘要都正确，权限撤销后仍拒绝访问。此说明不登记个人 L3。

## 回归命令与版本

沿用 G1-06a 的一次性双库初始化、虚拟环境及 psycopg2 2.9.2。首次沙箱无法访问 WSL 套接字，随后发现 Docker 引擎未启动，均在测试前退出 1。启动 Docker Desktop 后复验。离线专项在未设置数据库开关时执行。

```bash
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1 DAX_G106_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py tests/test_sql_templates.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
.venv/bin/python -B scripts/load_m02_business.py --verify-only
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

|范围|结果|退出码|
|---|---|---|
|离线证据专项|8 通过，22 跳过，0.10 秒|0|
|双库证据专项|30 通过，2.36 秒|0|
|受影响查询、贡献与参考 Oracle|177 通过，13.45 秒|0|
|全量，包含上述专项|610 通过，21.07 秒|0|
|冻结数据与 G0|M02 A/B 分别 11、14 条，保持 staged。89 文件、11 主例、65 控制变体、1 衍生 Oracle 通过|0|

本轮工作区实测文件 SHA-256

```text
65aad6a568230aa664978ab5a13c5d86ec9863e244c36879f8886d7972567fd3  src/dataagentx/evidence_resolver.py
9afce67c5862839507b254587ecdf8b68e3dc474de86c5ff758d3186656e8866  src/dataagentx/evidence_store.py
89d769e9e263aa7d445d687e91df931fe1f9981baa9c2b7b7b03072c8622aa7d  tests/test_evidence_store.py
```
