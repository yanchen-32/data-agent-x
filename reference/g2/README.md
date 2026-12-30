# G2 有界模拟集成契约与开发验收

**最新结论见 [G2 计账修复与阶段门复验](repair/README.md)。** [原集中复审](../regression_checks/G2_gate_review.md)的两项计账问题均已关闭，G2 工程复验通过。下文保留修复前的开发矩阵与观测。

2026-12-29 的 24 个预登记任务逐例符合预期，未达预期 0 个，未执行 0 个，缺少判定证据 0 个。8 个任务生成完整报告，另外 16 个按预期停止，正式 Claim 均为空。G3、M2 整体与 R0 仍未验收。

[预登记矩阵](matrix.csv) · [逐例实际观测](observations.jsonl) · [离线复核器](check_observations.py) · [受测版本清单](SHA256SUMS)

## G2-01 先行登记

按 [G2 路线](../../docs/G2_PLAN.md)和 DAX-RB-1.2.1 的 DD02、DD03、DD05 登记。开始实现前，开发目录与已发布 G1 版本 `711fdec2c1dc70c6832b06090a8c875bf4779836` 的顶层生产、测试、SQL 和脚本文件逐字节核对，差异仅为开发目录独有的两个 Provider 练习文件。保留它们，G2 采用单独的 DD03 适配协议。

[开发矩阵](matrix.csv) 在实现前登记 24 项，SHA-256 为 `0bd4ea5fc4b15c090ff275ce5548110325345927c46e8d06c69ccaebec7a1802`。未特别指定时取 A3-11 的 A 域西北渠道，采用受控合成快照。每例只计主任务，辅助任务、补充边界和重跑不增加分母。工具列仅统计已发，模型列仅统计已开始的模拟请求。开发预期由冻结规则、手工路径计数、G0 逐单独立参考和贡献参考给出，独立于生产调查和 Mock。脚本故障只由测试端注入，模型不接收案例编号、预期、原始问题、令牌或数据库连接信息。

## 预算与证据时序

| 受信状态 | 决策与实际动作 | 证据及限制 |
| --- | --- | --- |
| 授权及冻结前 | 服务端完成受理、澄清、重入和 Scope 冻结 | 无模型或业务工具。冻结后按排序维度串行执行 |
| 维度开始或总体调查 | 服务端强制 `quality.check`，通过后执行 `sql.query/cohort_totals` | 质量异常或成熟期不足直接保存实际阻断链并结束。总体调查完成后请求一次结束决策 |
| 维度尚缺分组 | 模型提交 `sql.query/cohort_by_dimension`，服务端校验模板、维度与 Scope | 计划阶段可见可比性和工具摘要。再次核对当前授权、获批快照标识、指纹、规则及水位。等待规划不持业务连接 |
| 分组返回 | 服务端将质量、总体和分组证据写入同一短事务，关联各自调用 | 分组截断时禁止分析。完整时才允许引用同批总体与分组的两个查询证据 ID |
| 需要贡献 | 模型提议 `analysis.run/decompose_rate_change` | 服务端按受信任务、Scope、同一质量上游及内容校验原记录，只执行一次，分析证据沿用这两个 ID。内部步骤读取不赋予公开权限 |
| 可以结束 | 模型仅提议 `finish`，服务端按完整链生成并复核 Claim 和报告 | 过早提交、夹带未经核验的主张或越权引用不得发布。仅终态绑定的证据可公开读取。无有效证据不伪造引用 |

总体为 2 次工具和 1 次模型。每个成功维度 4 次工具、2 次模型，最后全任务共享一次结束决策，三维共 12 次工具、7 次模型。失败、已发重试、语义修正照常计账。未发送且可证明时才释放。次数刚好用完不影响已经具备条件的核验，仍需请求时停发。授权拒绝不重试，每逻辑操作最多两次暂时故障重试，语义修正全任务最多两次，均受共享额度约束。

`AgentAction` 与 `ToolResult` 复用冻结定义。服务端登记调用身份和执行结果，工具结果的完整性及截断由执行器决定。模型仅消费授权 Scope、已登记动作、必要证据摘要与短历史。服务端掌握业务参数、必需检查、准入、发布与唯一终态。开发轨迹只留受控摘要和关联 ID，模型用量为本地模拟值，不能推断真实价格、供应商效果或正式选择准确率。

## G2-02～07 实测结果

| 开发任务 | 真实观察与判定 |
| --- | --- |
| G201～G204 正常调查 | 全域总体两窗 N/U 为 5/2、6/4，比例差为 4/15。B 域单地区为 3/1、4/3。未知类别两窗均为 2/2。三维按 category、channel、region 顺序逐维守恒，变化均为 5/12，残差均为 0。三维输入估算 5839，输出预留 3500，使用 12 次工具、7 次模型 |
| G205～G208 业务阻断 | 重复订单与产品关联缺失各触发 1 条关键规则，内部为 `blocked_by_quality`。补齐水位后观察期仍未成熟。分组探针读到 1001 行时保留 1000 行的执行计数。四项公开状态均为 `insufficient_evidence`，均未执行贡献分解 |
| G209～G212 动作校验 | 未登记模板、替换 Scope、引用另一任务的查询均为 `ACTION_DENIED`。提前结束为 `INCOMPLETE_PLAN`。保留实际已发调用，未授权动作未执行 |
| G213～G216 反馈恢复 | 非法 JSON 经 1 次语义修正完成。一次超时后完成，原超时仍保留未知用量。三次连续超时以 `MODEL_TIMEOUT` 退出。重复分组耗尽 2 次修正后以 `NO_PROGRESS` 退出，全程仅执行 1 次分组查询 |
| G217～G220 调用额度 | 已证未发的模型请求释放预留。已发未知保留 500 输出额度。模拟实际输入 713 超过估算 712 后停发。三维含两次超时时已用 12 次工具、8 次模型和 4000 输出额度，缺少结束决策，未发第九次请求，12 份内部证据均未公开 |
| G221～G224 状态竞争 | 冻结前取消保留空 Scope 与零调用。受控时钟下重入累计排队 5000 ms、等待答复 4000 ms。模型在途取消只中止 1 次，迟到用量单独留存。子进程在启动回执持久化后退出，重启以 `PROCESS_RESTARTED` 关闭，未重放 |

[业务对照](../../tests/test_g2_integration.py)从冻结输入用包外逐单参考与独立贡献算法核对 N/U、率、组窗、各精确分量和残差。G201 仅移除地区过滤。G202 把相同业务事实装在 B 域的独立合成快照。G207 复用 R04 的部分修复。G208 使用合成行数探针。模型只收到本次调查的受控上下文。[同一请求策略对照](../../tests/test_g2_policy.py)仅改变分组完整性，下一步由分析切换为结束。[真实数据库边界](../../tests/test_g2_dispatch.py)另证完整 1000 行可分析，超限分支见 G208。

24 项共 132 次已发调用，包含质量检查 27 次、聚合查询 40 次、贡献分析 12 次和模型请求 53 次。签发 63 份内部证据，公开引用 45 份。每个任务在应用库只存在一个终态，任务与报告的时钟、配置摘要及账本一致。除 G222 的时钟外，主矩阵使用系统时钟。故障与用量差异由测试端注入。

### 取消、异常中断及修复

| 探针 | 关闭新发 | 本地退出 | 服务器 SQL 退出 |
| --- | ---: | ---: | ---: |
| G223 在途模型 | 18.395 ms | 33.877 ms | 无在途 SQL |
| 真实 PostgreSQL 分组语句等待锁 | 19.42 ms | 58.87 ms | 60.88 ms |

以上均自 TestClient 发起取消计时。以收到 202 作为关闭新发耗时的上界，以工作线程返回作为本地退出，以管理连接确认目标后端消失作为 SQL 退出。G223 的原账本保留未知输入 712、输出 500，迟到的 712/108 只进入应用库审计表。此处是两次开发观测，没有测量真实供应商残余调用或网络 SLA。

归档复查发现，规划提前失败时已完成的总体 SQL 缺少可追溯的查询 ID。现于首次规划前保存执行来源，检查分组后签发的证据与原记录一致。另在派发回执提交前强制子进程退出，首次专项失败 1 项，退出码 1，已接收调用误计为 0。现先持久化派发窗口，实际启动前再次核验。进程丢失且无回执时按 `MODEL_DISPATCH_UNKNOWN` 保守占额，使用窗口起点作为本地派发时间，时长只计已持久化部分。该窗口内无法断言下游是否接收。进程存活且取消先于启动时仍释放预留。两种中断时机和取消对照均已复测通过。

## G2-08 复验与交付

运行环境为 Python 3.10.12、PostgreSQL 16.15、psycopg2 2.9.13、pytest 9.1.1、Ruff 0.16.8。开发增量尚未独立提交，以 [42 个文件的 SHA-256](SHA256SUMS) 绑定本次代码、测试、关键输入、参考算法及观测。观测文件摘要为 `e3bde95d829170156806cd69f6f45836e068d80d8c3724c63ce44f90566233ce`。归档每行对应一个主任务，保留调用、用量、受控决策摘要、证据与上游 ID、SQL 指纹、可公开引用、报告摘要和比对结果。未保存令牌、数据库凭据、模型原文或原始来源行。

### 只读复核

在仓库根目录运行。第一条核对 G3 集成后的受测字节，第二条核对原归档及矩阵，第三条独立复算复验归档。核对历史代码时先在[临时副本还原 G2 复验版](../g3/README.md#历史版本核对)，再按需还原[修复前版本](repair/README.md#可复现命令)。重新运行会生成新的任务、快照、调用 ID 和时间，结果按相同矩阵判定。

```bash
sha256sum -c reference/g3/SHA256SUMS
python3 -I -B reference/g2/check_observations.py
python3 -I -B reference/regression_checks/check_g2_business.py reference/g2/repair/observations.jsonl
```

### 真实 PostgreSQL 回归

沿用 [G1 开发依赖](../regression_checks/G1_08_http.md#启用方法)。[隔离脚本](../../scripts/run_g2_postgres.py)需要 Docker 和本机已有的 PostgreSQL 镜像。默认固定镜像摘要，允许通过 `DAX_TEST_POSTGRES_IMAGE` 指定本机兼容的 PostgreSQL 16 镜像。运行时禁止自动拉取，仅绑定回环地址随机端口，临时凭据与结果目录位于仓库外。脚本初始化业务库和应用库，启用 G1 真实 PG 开关，结束时复验 M02 并清理本次容器。下列命令用新建临时目录代替当次随机路径。

```bash
out=$(mktemp -d)
DAX_G2_OUTPUT_DIR="$out" .venv/bin/python -B scripts/run_g2_postgres.py -s \
  tests/test_g2_dispatch.py tests/test_g2_evidence.py tests/test_g2_integration.py \
  tests/test_g2_policy.py reference/regression_checks/review_g1_08.py
.venv/bin/python -I -B reference/g2/check_observations.py --directory "$out" --output "$out/run.jsonl"
.venv/bin/python -B scripts/run_g2_postgres.py
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
.venv/bin/python -I -B docs/engineering/05_原型验证与实现/DataAgentX_v1.2.1契约边界核对.py --root .
.venv/bin/ruff check --no-cache --output-format concise \
  src/dataagentx/{agent*,investigation_agent,investigation_runtime,investigation_tasks,investigation_report,cohort_investigation,postgres_query,evidence_resolver,evidence_store,runtime_accounting,runtime_events,main}.py \
  scripts/run_g2_postgres.py tests/test_g2*.py reference/g2/check_observations.py
```

| 最终核对范围 | 结果 | 退出码 |
| --- | --- | ---: |
| G2 专项及 G1 复审探针 | 83 + 8 项通过，41.48 秒 | 0 |
| 开发目录全量 | 848 项通过，112.18 秒 | 0 |
| 已脱敏 G1 基线叠加 21 个工程增量文件与登记矩阵，排除个人练习，同一全量命令 | 843 项通过，112.10 秒 | 0 |
| M02 与 G0 | A 域 11、B 域 14 条均保持 staged。G0 共 89 文件、11 主例、65 变体、1 衍生 Oracle | 0 |
| 冻结契约与 Ruff | 契约 125 项通过，21 个 Python 文件无报错 | 0 |
| 逐例离线复核 | 24/24 与预登记矩阵一致，逐条与本次导出比对一致 | 0 |

套件相互重叠，禁止累加为业务案例数。另在临时副本分别删除案例、改写分析上游、抹去未知预留、破坏组计数或贡献、加入未发布引用、重复调用 ID、清除截断标志，8 项均被复核器拒绝，各退出 1，未写出归档。

独立副本另用 `python -B -m pip wheel --no-cache-dir --no-index --no-build-isolation --no-deps` 构建 wheel，安装至独立前缀，复用本机已安装依赖。隔离加载核对七个调查路径、G1 默认入口及 G2 工厂。首次沙箱内 TestClient 等待超时，限时复查退出 124。同一安装包在允许本地线程通信的环境复查，健康接口返回 200，退出码 0。此结果不覆盖全新机器部署。

### 启用与阶段边界

服务端沿用 [G1 的数据库角色、授权目录和业务快照配置](../regression_checks/G1_08_http.md#启用方法)。管理员在 `app_state` 完成 G1 迁移后执行 `psql -X -v ON_ERROR_STOP=1 -d app_state -f sql/g2_model_audit.sql`。已配置 `DAX_AUTH_FILE` 和独立 libpq 凭据后，单进程启用模拟模式。

```bash
PYTHONPATH=src .venv/bin/python -m uvicorn dataagentx.main:create_mock_app --factory --host 127.0.0.1 --port 8000 --workers 1
```

默认 `dataagentx.main:app` 继续运行 G1。同一个应用库同时只启用一个调查进程。分段查询依赖获批快照不可变，重查标识、指纹、规则和水位，不在请求内对所有物理行重新计算指纹。

[DD06](../../docs/engineering/06_评测与验收/DataAgentX_DD06_评测与验收设计_v1.2.1.md) 仍要求正式 T04 的契约与状态竞争覆盖、T09 六类故障各至少 5 例、T10 至少 20 个取消与 20 个界限任务、T11 全部验收任务的完整追溯。G3 还需绑定真实模型、小样本费用停止规则、取消与未知用量审计，并验收最小知识检索。此次未发外部模型请求，未计入正式 T02 选择、独立盲测、个人 L3 或 R0 放行。
