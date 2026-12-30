# G3 知识检索与运行级模拟计量

2026-12-29，DAX-RB-1.2.1。[G3-01～03](../../docs/G3_PLAN.md) 已通过开发回归。G3-04 已完成配置预检和运行级停发的模拟验证。未连接外部模型，未产生供应商费用。G3、M2 与 R0 均未整体放行。

[逐项观测](observations.json) · [全量汇总、G3 与阶段门测试 ID](review.json) · [独立复核器](check_observations.py) · [受测字节清单](SHA256SUMS) · [架构](../../docs/ARCHITECTURE.md#g3-知识导入检索与引用)

## 当前结果

全量 **1022 项通过，0 失败、0 错误、0 跳过，退出 0**，pytest 用时 181.88 秒。原 G2 修复版含 877 项，G3-01 已有 24 项，本轮新增 121 项。G3 共 145 项，按文件分布见 [review.json](review.json)。各轮重跑有重叠，不累加。此处的调查与故障变体仅用于工程回归，未计入独立 T06 样本或个人能力验收。

### 真实 PostgreSQL 调查

六条主链共用 A3-11 的合成业务输入，逐次新建获批测试快照与授权口径。[测试](../../tests/test_g3_investigation.py)按原始证据 ID 展开各维度的上游，使用 [G2 独立对照逻辑](../../tests/test_g2_integration.py)检查双窗、组窗及分量。支付数 N 和退款订单数 U 分别为 (3, 1)、(4, 3)，退款率由 1/3 变为 3/4，变化为 5/12，约增加 41.67 个百分点。类别、渠道、地区各自的贡献合计均为 5/12，残差为 0。规则原文位置为 `0:214`。

| 开发路径 | 工具 | 模拟模型请求 | 公开证据 | Claim | 本次活动执行时间 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 确定性总体 | 3 | 0 | 3 | 9 | 285 ms |
| 确定性渠道 | 5 | 0 | 5 | 14 | 538 ms |
| 确定性三维 | 9 | 0 | 9 | 36 | 988 ms |
| Mock 总体 | 3 | 2 | 3 | 9 | 419 ms |
| Mock 渠道 | 5 | 4 | 5 | 14 | 706 ms |
| Mock 三维 | 9 | 8 | 9 | 36 | 1520 ms |

三维执行 1 次质量、1 次总体、3 次分组、3 次分析及 1 次检索。首个质量与总体证据 ID 由后续维度复用。实际工具调用逐次计数。Mock 三维输入估算 8252、输出预留 4000，正好用完 8 次模型额度。加入一次超时重试后缺少结束决策，按 `budget_exceeded` 停发，零公开引用和 Claim。上表为单次系统时钟观测。其他调查使用受控时钟，取消耗时另用单调时钟测量。

### 发布与停止条件

32 项调查中，13 项初次提交完成、8 项证据不足、5 项预期技术失败、3 项预算终止、3 项取消。六条主链已包含在其中。三个存储损坏用例先取得有效报告，再在一次性库中分别改变引文、调用 ID 或排名并更新摘要，随后单条证据与报告均拒绝读取。初次提交的状态不代表损坏后仍能读回。

| 检查 | 实际结果 |
| --- | --- |
| 暂存、隔离、过期、缺少必要文档、零匹配、版本错误 | 前两项为 `KNOWLEDGE_UNAVAILABLE`，其余为 `KNOWLEDGE_INCOMPLETE`。终态均为 `insufficient_evidence`，未公开已算出的比较结果 |
| 来源与可见性 | A/B 使用相同文档 ID 与版本时只引用各自正文。重叠片段按起点逐一核对。仅公开指定片段，其他命中不可通过证据接口读取。改变当前授权版本或撤销原登记后拒绝读取 |
| 受控规划 | 客户端提交自定义知识字段被拒绝。模型替换查询词、数量、Scope 或输入引用，均在检索启动前以 `ACTION_DENIED` 停止。文档正文不进入模型请求 |
| 业务阻断 | A3-03 只产生 1 次质量检查。第二维达到 1000 行时完整可算，报告在 100 条 Claim 内保留 5 处必要引文。1001 行时只公开质量和截断查询两个引用，零 Claim，未检索 |
| 并发中断 | 在片段处理期间取消、到期和撤权均只有一个终态，工具已发仍计数。持表锁阻塞首次检索时，取消响应和工作线程退出分别为 28.844、36.103 ms。阻塞最终原文复核时分别为 25.977、26.143 ms。两次均在释放表锁前确认数据库等待已消失。尚未完成正式 T10 测量 |

G2 预登记任务重新执行 24/24 符合预期，共 132 次调用。与[计账修复版](../g2/repair/observations.jsonl)逐例核对终态、原因、调用顺序、尝试、用量、Claim 数和业务对照结果。本次均一致。独立复算通过 23 组快照与 Scope、16 窗、32 条组窗及 32 项贡献与残差。M02 原始 A/B 域 11/14 条均保持 staged。G0 证据 89 文件和冻结契约 125 项通过。

### 运行级计量

[预检](../../src/dataagentx/provider_audit.py)只接收登记字段，模型及估算器身份、输出能力、用量及取消策略、价格版本、日期、币种和停发上限均须明确。[运行](../../src/dataagentx/provider_run.py)由服务端用 UUID 绑定一份不可变配置，随 `InvestigationRuntime(provider=..., provider_run=...)` 注入。沿用现有一个执行进程与一个执行槽。每次发送前按整轮各任务最新事件核算，预留失败和本次候选调用一起回滚。不能在同一运行换价或提高上限。

[模拟联测](../../tests/test_g3_provider_run.py)共 8 个运行 ID、15 个任务。合成价目 `synthetic-rates` 取输入/输出每百万 Token 2.5/5 USD，仅为测试算例。已知输入 734、输出 21 时按有理数得到 0.00194，未知按 734 和输出上限 500 预留 0.004335。两种用量状态分别保留。`reported_or_reserved` 按已知量计并为未知量保留额度，`always_reserved` 还保留已知用量低于原预估时的差额。超估阻止下一发。已证未发可释放，超时重试共用上限。新实例从数据库读回同轮用量。迟到回执影响后续准入，原任务和报告不改写。

真实小样本尚需获准的供应商、模型版本、凭据外置方式、对应日期的真实价格、运行次数及费用上限、实际请求与用量回执和取消残余验证。当前按每次调用最多一条迟到回执处理。若供应商分多次补送用量，还需接入对应的合并核对规则。正式 CAL-R01 须独立审阅至少 20 个开发查询，冻结相关集、必要集、指标和门槛后再运行至少 60 个正式查询。

## 启用知识导入与检索

仓库根目录使用已安装开发依赖的 Python 3.10 环境。仅做复验可直接运行下节的隔离脚本。已有部署先完成 [G1 迁移与目录配置](../regression_checks/G1_08_http.md#启用方法)及 [G2 迁移](../g2/README.md#启用与阶段边界)。下列步骤用于受信管理员和导入人员，不属于 HTTP 或模型工具。

1. 迁移管理员在 `app_state` 一次性执行 `psql -X -v ON_ERROR_STOP=1 -d app_state -f sql/g3_knowledge.sql`。为新角色 `dax_knowledge_import` 外置独立登录凭据。默认没有导入域，按获准范围在 `dax_knowledge.import_grants(role_name, domain_id)` 登记授权。隔离脚本只为测试登记两个 M02 域。
2. 审核 [样例清单](../../examples/knowledge/manifest.json)和原文。导入端在写库前核对 UTF-8、包内路径、原始文件 SHA-256、来源、版本和有效期。清单上限 1 MiB，每批最多 256 份文档，单份 2 MiB，正文总计 8 MiB。相同域、ID 和版本禁止变更原文或元数据。不同业务版本选用新文档版本和新快照。
3. 运行下列第一条命令暂存。核对返回的域、ID 和暂存指纹，经授权确认后才单独执行第二条。需隔离时将第二条的 `approve` 换为 `quarantine`，二者互斥。示例哈希仅用于仓库内原始样例。成功退出 0，格式错误退出 2，存储或审批失败退出 1。

```bash
.venv/bin/python -B -m dataagentx.knowledge_import stage examples/knowledge/manifest.json

.venv/bin/python -B -m dataagentx.knowledge_import approve \
  --domain-id domain_m02_a --snapshot-id rules_m02_a_v1 \
  --staged-hash d952179ce6a81a7c5272468db22007717b5dd26cb129ff19abde131943899105
```

4. 将批准回执的 `snapshot_id` 和 `snapshot_hash` 填入外部授权目录相应业务快照的 `knowledge_snapshot_id` 和 `knowledge_snapshot_hash`。该样例批准指纹为 `d53454408df0d36e5cb1afccd0bf7584103aabd4e705c1eaca72651485f1c400`。业务快照须独立获批。以下内容合并至对应的 `scopes.<requested_scope_id>` 登记，保留其原有业务快照与地区目录。权限变化时同步递增 `auth_version`。

```json
{
  "knowledge": {
    "query": "西北渠道退款规则",
    "top_k": 5,
    "required": [
      {"document_id": "northwest_channel_refund", "document_version": "v1", "start": 0}
    ]
  }
}
```

`start` 是从 0 起算的原文字符位置，按 700 步长切片。必要片段由业务目录预先登记，不接收客户端或模型指定，也不导入评测标签。范围未登记 `knowledge` 时保持原流程。业务查询、计算口径、水位与授权均由精确目录和受控 SQL 决定。

## 复现与核对

Python 3.10.12、PostgreSQL 16.15、psycopg2 2.9.13、pytest 9.1.1、Ruff 0.16.8。沿用 [G2 隔离库要求](../g2/README.md#真实-postgresql-回归)。每次使用新的临时目录。探针仅用合成数据，执行后自动清理测试容器。全量命令和各项复核退出码均为 0。

```bash
sha256sum --quiet -c reference/g3/SHA256SUMS
python3 -I -B reference/g3/check_observations.py
out=$(mktemp -d)
mkdir "$out/observations"
DAX_G2_GATE_REVIEW=1 DAX_G2_OUTPUT_DIR="$out/observations" \
  .venv/bin/python -B scripts/run_g2_postgres.py -s tests \
  reference/regression_checks/review_g1_08.py reference/regression_checks/review_g2_gate.py \
  --junitxml="$out/result.xml" > "$out/run.log" 2>&1
python3 -I -B reference/g3/check_observations.py --log "$out/run.log" --output "$out/g3.json"
.venv/bin/python -I -B reference/g2/check_observations.py --directory "$out/observations" --output "$out/g2.jsonl"
python3 -I -B reference/regression_checks/check_g2_business.py "$out/observations"
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
.venv/bin/python -I -B docs/engineering/05_原型验证与实现/DataAgentX_v1.2.1契约边界核对.py --root .
.venv/bin/ruff check --no-cache --output-format concise \
  src/dataagentx/{agent_*,investigation_agent,investigation_runtime,investigation_tasks,investigation_report,cohort_investigation,postgres_query,evidence_resolver,evidence_store,runtime_accounting,runtime_events,runtime_postgres,main,knowledge*,provider_audit,provider_run}.py \
  scripts/run_g2_postgres.py tests/test_g{2,3}*.py reference/g{2,3}/check_observations.py \
  reference/regression_checks/{review_g2_gate,check_g2_business}.py
```

本轮在临时副本中排除个人 Provider 练习，以本地依赖离线构建 wheel，并安装到独立前缀。已核对 G1 默认入口、G2 Mock 工厂、导入模块、样例哈希和两份契约资源。未验证全新机器安装。

独立复核器从同一份全量日志重新提取的观测与归档逐字节一致。它用样例正文、所属任务、Scope 和已归档的来源摘要重建公开引文哈希。私有来源的核验由真实数据库回归覆盖。另用 15 份临时副本分别改动调查数量、审批状态、原文摘要、公开哈希、来源摘要、费用、调用 ID、工具名、单项贡献、相互抵消的两项贡献、取消耗时、取消任务、阻断报告的 Claim 数、同轮费用上限和停发原因，均触发拒绝。原始观测复核通过。

### 发现与修正

- 首批新增边界测试为 26 通过、1 失败，退出 1。A3-03 用例沿用了 A3-11 的地区目录，受理时返回 503。修正测试快照绑定后，重复订单在业务质量检查阶段阻断。检索和调查专项 52 项通过，退出 0。
- 首次检索和终态复核均需读取目录。将读取放在调度锁外，交接可中断的只读会话。补齐单条证据对回执的复核，删除缺少公开支持时的质量通过表述。调查、G1 计时和 G2 调度回归 65 项通过，退出 0。
- 审查发现 `always_reserved` 可能过早释放差额。修正后用阈值 0.0009 与 0.001 区分不足和恰好足够。主链、授权文件及费用专项 40 项通过，退出 0。

## 历史版本核对

本次开发增量按 [SHA-256 清单](SHA256SUMS)识别，未单独提交。G2 修复版的 14 个文件及 G3-01 的检索代码有后续变更，旧清单不能直接验证当前代码。[差异文件](integration.patch)仅用于在独立临时副本核对历史字节。原回执、原观测和原清单均保留。下列两次核对均已通过。

```bash
old=$(mktemp -d)
cut -c67- reference/g2/repair/SHA256SUMS | xargs cp --parents -t "$old"
cp --parents reference/g2/repair/SHA256SUMS src/dataagentx/knowledge.py tests/test_g3_knowledge.py -t "$old"
tail -n 3 docs/G3_PLAN.md | head -n 2 > "$old/G301.SHA256SUMS"
delta="$PWD/reference/g3/integration.patch"
(cd "$old" && git apply -R "$delta" && sha256sum --quiet -c reference/g2/repair/SHA256SUMS && sha256sum --quiet -c G301.SHA256SUMS)
```
