# G1 调查 HTTP 与运行账本增量验收

本次核对 DD01 §1–2、DD03 §2–3、DD05 §2–4 和 DAX-RB-1.2.1 的 OpenAPI。原 G1-07c 历史结论保留。原 `TaskViews` 子集仍供内部兼容使用。只有在新运行时登记过的任务才提供完整 HTTP 投影。

## 启用方法

1. 在项目虚拟环境执行 `python -m pip install -e ".[dev]" -r requirements-investigations.txt`。冻结的 G0 项目清单保持原样。`setup.cfg` 将现有 OpenAPI 和合成运行配置打包进 wheel。
2. 复用 G1 的 PostgreSQL 业务库、域授权视图及已登记的质量摘要。用独立管理员在应用库 `app_state` 首次执行 `sql/g1_evidence_store.sql`，接着执行 `sql/g1_task_events.sql` 和 `sql/g1_http_runtime.sql`。已有证据与最新事件表时只需最后一项迁移。业务库连接使用服务端 libpq 配置的 `PGHOST`、`PGPORT`、`PGDATABASE`，应用库固定使用 `app_state`。由部署端为各业务角色与 `dax_evidence` 提供独立凭据，凭据文件留在仓库外。
3. 将 `DAX_AUTH_FILE` 设置为外部授权目录 JSON 的路径。顶层是数组，每个主体有下表字段。用高熵随机令牌，服务端只保留其 ASCII 字节的 SHA-256 小写十六进制校验值。客户端通过 `Authorization: Bearer <token>` 传入原令牌。文件及连接凭据限制为服务账户可读。凭据或权限变化时递增 `auth_version`。
4. 启动 `dataagentx`，单进程运行。配置授权文件后关闭热重载，使用应用库会话锁限制执行进程。未配置目录时保留原基础接口，匿名调查请求得到 401。外部部署需提供 TLS。可在 `/openapi.json` 核对路径、方法及对象。测试中的目录和令牌均临时生成。

|目录字段|服务端来源及约束|
|---|---|
|`enabled`、`role`、`token_sha256`|仅启用的 `analyst` 可使用业务接口。主体 ID 和令牌摘要各自唯一|
|`authorization`|对应 [AuthorizationContext](../../src/dataagentx/scope.py) 的 principal_id、domain_id、auth_version、metric_version、database、snapshots、default_all_regions|
|`authorization.database`|域绑定的 domain_id、role、view_schema。使用已授权的非所有者角色|
|`authorization.snapshots[]`|按 SnapshotAccess 配置域、业务及知识快照 ID 和指纹、支付及退款水位、登记地区和允许地区、状态、规则版本。只允许使用既有 approved 快照|
|`scopes`、可选 `default_scope`|键是请求可选择的 requested_scope_id，值含 snapshot_id 及可选 defaults。defaults 使用 ClarificationAnswers 的业务字段。default_scope 指向该登记表的键|

## 验收映射

|核对项|实现及实测行为|
|---|---|
|冻结接口|[适配器](../../src/dataagentx/investigation_http.py) 装配创建、读取、澄清、取消、SSE、报告及证据七个操作。按冻结 Schema 核对请求与投影。拒绝未知字段、重复键和超过 65536 字节的正文。原 items 保留独立的 422 行为|
|身份与可见性|[目录](../../src/dataagentx/http_contract.py) 逐请求读取，常量时间比较令牌摘要。调查对象要复核主体、授权版本、域和 Scope。显式越权 403，其他主体、跨任务证据或不可见对象 404。SSE 仅回放已提交的脱敏事件，重连使用 Last-Event-ID，越界 409|
|受理和澄清|[任务服务](../../src/dataagentx/investigation_tasks.py) 使用 24 小时幂等键，先查重再判容量。偏移等价时间可重放，异请求 409。部分答复继续等待，充分答复在同一事务中冻结 Scope 并进入 pending_requeue。重复相同答复不会再次排队。并发重放只产生一次受理|
|三时钟|排队和重入合计 30 秒，持槽执行合计 120 秒，人工等待合计 1800 秒。到界即关闭新发。分段以纳秒累计，投影为毫秒。端到端另计。重启保留最后已记账分段，仅以 UTC 恢复全程观测，旧任务 failed/PROCESS_RESTARTED，不重放|
|账本与配置|[账本](../../src/dataagentx/runtime_accounting.py) 将预留、派发和结算写入事件。已发 CallRecord 与终态同事务保存。任务和报告的 active_elapsed_ms 与 active_execution_ms 相等。规范化配置包含基线、策略、限额、容量、指标及质量版本、授权版本、连接目标摘要、登记映射摘要和快照信息。读回验证 config_hash。原问题和认证材料不进入事件|
|合法调查|复用 A3-11 真实 PostgreSQL 数据，总体、单维、三维分别发送 2、4、12 次工具调用，公开 2、4、12 项证据。三维依次执行独立单维计算。质量检查、总体查询、分组查询、贡献计算按实际执行计数。A3-03 重复订单只执行一次质量检查，报告无正式 Claim|
|取消与失败|[调度器](../../src/dataagentx/investigation_runtime.py) 只允许一个执行槽。取消先写 cancel_requested 与 cancelling，关闭新调用，再写唯一终态并尝试中断业务连接。首次取消 202，已有终态返回 200 和原 TaskView。在真实质量查询返回后暂停交付，分别触发取消、撤权和执行到界，确认仅一条已派发记录、无后续 SQL 或业务结论|
|报告|[投影](../../src/dataagentx/runtime_events.py) 对已提交报告重验授权证据及正文。未就绪 409，支持 JSON 与 Markdown，不支持的格式 406。未冻结口径的终态摘要使用空 Scope、空断言及空证据引用。已冻结后的阻断保留真实范围及可用证据|

## 复验记录

Python 3.10.12，PostgreSQL 16.15，psycopg2 2.9.13。本次增量的父提交为 `d80df4d03473`。验收版本以本次文件内容为准。

使用一次性 PostgreSQL 实例。按现有 G1 隔离测试流程装载 M02、域授权、质量摘要和测试视图，随后初始化应用库及迁移。下列命令在隔离实例的 libpq 环境中运行，临时输出路径由测试夹具提供。运行开发全量时开启 DAX_G104_TEST、DAX_G104_R0_TEST、DAX_G106_TEST、DAX_G107_TEST、DAX_G108_TEST。各套件的数量存在重叠。

```bash
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_http_investigations.py
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_task_views.py
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_task_lifecycle.py
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_stopped_evidence.py
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_evidence_store.py tests/test_claims.py tests/test_investigation_report.py
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py tests/test_sql_templates.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
python -B scripts/load_m02_business.py --verify-only
python -I -B reference/regression_checks/check_g0_development_manifest.py
```

|运行范围|通过数|pytest 耗时|退出码|
|---|---:|---:|---:|
|HTTP 与账本专项|28|6.24s|0|
|历史视图|9|4.82s|0|
|任务生命周期|7|3.98s|0|
|非 ready 证据|6|3.64s|0|
|存储、Claim 与报告|42|3.15s|0|
|查询、贡献与参考 Oracle|177|10.99s|0|
|开发工作区全部已启用用例|672|37.47s|0|

公开目录在独立 PostgreSQL 16.15 实例复跑同一 HTTP 专项和全量命令，分别通过 28 项（6.50 秒）和 667 项（38.58 秒），退出码均为 0。开发工作区另含 5 项未发布的 Provider 测试。公开目录复跑设计契约检查 125 项全部通过，单独统计。

M02 校验退出码 0，A 域 11 条、B 域 14 条，均为 staged。G0 完整性检查退出码 0，包含 89 个文件、11 个主例、65 个控制变体及 1 个衍生 Oracle。新增模块及专项测试通过 Ruff。使用 `python -m pip wheel --no-build-isolation --no-deps --no-cache-dir` 构建并从独立解包目录加载，确认包含冻结资产及全部七个调查路径。

以下脚本对受测的 20 个文件计算版本摘要，结果为 `20b6ca918ef907b8a813cee7c4aa445d8871d9ba71beed12f84dd8f224329399`。

```python
from hashlib import sha256
from pathlib import Path

modules = (
    "claims cohort_investigation evidence_store investigation_report main scope "
    "task_directory task_lifecycle http_contract investigation_http investigation_tasks "
    "investigation_runtime runtime_accounting runtime_events runtime_scope"
)
files = [Path("src/dataagentx") / (name + ".py") for name in modules.split()]
files.extend(map(Path, [
    "sql/g1_http_runtime.sql", "requirements-investigations.txt", "setup.cfg",
    "tests/test_http_investigations.py", "tests/test_task_views.py",
]))
print(sha256(b"".join(
    f"{f.as_posix()} {sha256(f.read_bytes()).hexdigest()}\n".encode() for f in sorted(files)
)).hexdigest())
```

开发过程中发现并修正四项问题。FastAPI 重建 OpenAPI 后丢失调查路径，改为在生成时合并契约。新增依赖影响冻结清单，改用独立依赖文件。Python 3.10 无法直接解析 PostgreSQL 省略尾零的四位小数秒，改用显式格式并覆盖零至六位精度。兼容入口默认上下文误将工具名传给 SQL 超时参数，已分离不计账入口。

本次使用 TestClient、真实数据库及可控时钟，另有后台自动调度的实时时钟正例。结构化调查不调用模型，Token 预留、未知用量和超额差异使用账本单测验证。未测真实模型计费、服务器取消延迟分位数或外部负载，不据此关闭 T04、T09、T10、T11 或 G1 整体阶段门。
