# G2 计账修复与阶段门复验

2026-12-29，DAX-RB-1.2.1。**G2 工程复验通过，允许进入 G3。** [原复审](../../regression_checks/G2_gate_review.md)的 5 个失败点全部关闭。合并后 877 项测试通过，失败、错误和跳过均为 0。24 个预登记任务逐例符合预期。此结论限单进程、Mock Provider 与隔离 PostgreSQL，不替代真实模型、正式评测、M2 或 R0 验收。

[原故障观测](../../regression_checks/G2_gate_observations.json) · [复验结果及测试 ID](review.json) · [新跑 24 例](observations.jsonl) · [受测版本清单](SHA256SUMS) · [三处生产文件差异](accounting.patch)

## G2-04 与 G2-07 关闭依据

依据 [DD03 §3–4](../../../docs/engineering/04_详细设计与实现准备/DataAgentX_DD03_Runtime与Provider_v1.2.1.md#budget) 和 [DD05 §3](../../../docs/engineering/04_详细设计与实现准备/DataAgentX_DD05_存储接口与集成_v1.2.1.md#transactions)，原 [12 项验收](../../regression_checks/review_g2_gate.py)保持原字节。下表按实际故障位置对照。

| 检查 | 修复前 | 修复后 |
| --- | --- | --- |
| 质量、总体、分组 SQL 已执行，应用库派发事件提交前进程退出 | 账本与工具记录分别少 1 次 | 实发、计数与工具记录分别为 1/1/1、2/2/2、3/3/3。调用 ID 集合相同，最后一次为 `unknown` |
| 未进入 SQL 派发窗口就退出，或分组派发回执已提交后退出 | 两个对照通过 | 分别为 0 次 `released` 和 3 次、末次 `abandoned`。5 个重启点均为唯一 `PROCESS_RESTARTED` 终态，零 Claim，无重放 |
| 模型已响应，结算提交前回滚 | 普通及超估均误记未知预留 712/500 | 输入/输出 712/108 记为 `known`，713/108 记为 `estimate_exceeded`。未知预留均为 0/0 |
| 超估结算已提交，提交回执丢失 | 713/108 已正确入账 | 仍仅记 713/108 一次。3 个结算中断点均为 `EXECUTION_FAILED`、模型 1 次、工具 2 次、零迟到记录、零 Claim |

[SQL 发送](../../../src/dataagentx/investigation_runtime.py)先持久化计量调用的派发窗口，再复核会话、取消、授权、Scope 与期限。重启时若缺启动回执，[统一恢复](../../../src/dataagentx/agent_dispatch.py)沿用调用 ID，以窗口起点为时间锚点，记 `SQL_DISPATCH_UNKNOWN`，不推断成功或以停机时间补算耗时。窗口提交后即使进程在驱动启动前退出，新进程也无法证明未发，按一次占额。[5 项新增测试](../../../tests/test_g2_sql_recovery.py)还验证存活进程能在取消、到期、撤权时释放未发预留，以及驱动回执中断时保守占额。

[模型结算](../../../src/dataagentx/agent_dispatch.py)在事务异常且进程存活时保留已验证用量。[收尾](../../../src/dataagentx/investigation_tasks.py)只补记同一任务、调用 ID 和 Scope 下尚未结算的模型调用。未提交动作不会被执行，已落库结算和终态不改写。[4 项新增测试](../../../tests/test_g2_usage_recovery.py)覆盖结算事务打不开、取消或监督线程抢先收尾时的零用量、普通、输出超额与真实未知。若补记前进程也丢失，已发请求仍按未知占额，无法还原未持久化的实际值。

## G2-08 复核

- 主矩阵仍为 24 例。8 完成、4 证据不足、8 预期失败、2 取消、2 预算到界。16 个未完成任务均为零 Claim。每个任务只有一个终态，任务和报告账本一致。
- 共 132 次调用，含质量 27、聚合查询 40、贡献分析 12、模型 53。对照原观测，终态、原因、调用顺序、尝试、用量、Claim 数和业务核对结果一致。每次使用新的隔离快照和任务，快照 ID、Scope 和含目录的配置摘要随实例变化。
- [独立复算](../../regression_checks/check_g2_business.py)核对 23 组快照和 Scope。G221 在冻结前取消。8 个完成任务的 16 窗、32 条组窗和 32 项贡献及残差全部相符。另测 A3-07、A3-08v2 变化分别为 −1/4、+1/2。后续维度截断仅公开 3 个引用、零 Claim。澄清自动重入累计排队 108 → 655 ms。
- 分组取消关闭新发、本地退出及 SQL 连接退出为 26.22、66.39、68.12 ms。G223 在途模型取消前两项为 28.26、48.364 ms，无在途 SQL。这是单次开发实测。
- M02 A/B 域 11/14 条均保持 staged。G0 清单 89 文件、11 主例、65 变体、1 衍生 Oracle。冻结契约 125 项通过。个人 Provider 练习文件和历史验收材料均未改动。

## 可复现命令

Python 3.10.12、pytest 9.1.1、PostgreSQL 16.15、psycopg2 2.9.13、Ruff 0.16.8。按[隔离环境说明](../README.md#真实-postgresql-回归)在仓库根目录执行。临时目录以新路径替代。下列验收命令退出码均为 0。初次原 12 项复验用时 13.84 秒。合并两类窗口的恢复逻辑后，全量用时 142.26 秒，含原 848 项、9 项新增、G1 补验 8 项和 G2 补验 12 项。两次运行重叠，按最终一次计数。新增 G3 测试后全量分母会增加。

```bash
out=$(mktemp -d)
mkdir "$out/observations"
sha256sum -c reference/g2/repair/SHA256SUMS
DAX_G2_GATE_REVIEW=1 .venv/bin/python -B scripts/run_g2_postgres.py \
  -s reference/regression_checks/review_g2_gate.py --junitxml="$out/gate.xml"
DAX_G2_GATE_REVIEW=1 DAX_G2_OUTPUT_DIR="$out/observations" .venv/bin/python -B scripts/run_g2_postgres.py \
  -s tests reference/regression_checks/review_g1_08.py reference/regression_checks/review_g2_gate.py \
  --junitxml="$out/full.xml"
.venv/bin/python -I -B reference/g2/check_observations.py --directory "$out/observations" --output "$out/observations.jsonl"
python3 -I -B reference/regression_checks/check_g2_business.py "$out/observations"
.venv/bin/python -I -B reference/g2/check_observations.py
python3 -I -B reference/regression_checks/check_g2_business.py
python3 -I -B reference/regression_checks/check_g2_business.py reference/g2/repair/observations.jsonl
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
.venv/bin/python -I -B docs/engineering/05_原型验证与实现/DataAgentX_v1.2.1契约边界核对.py --root .
.venv/bin/ruff check --no-cache --output-format concise \
  src/dataagentx/{agent*,investigation_agent,investigation_runtime,investigation_tasks,investigation_report,cohort_investigation,postgres_query,evidence_resolver,evidence_store,runtime_accounting,runtime_events,main}.py \
  scripts/run_g2_postgres.py tests/test_g2*.py reference/g2/check_observations.py \
  reference/regression_checks/{review_g2_gate,check_g2_business}.py
```

本次以 [61 项摘要](SHA256SUMS)标识受测代码、关键输入及观测，尚无单独提交号。原 42 项清单对应旧代码。已验证在独立临时副本还原后全部匹配，原工作区不回退。

```bash
old=$(mktemp -d)
cut -c67- reference/g2/SHA256SUMS | xargs cp --parents -t "$old"
cp reference/g2/SHA256SUMS "$old/reference/g2"
delta="$PWD/reference/g2/repair/accounting.patch"
(cd "$old" && git apply -R "$delta" && sha256sum -c reference/g2/SHA256SUMS)
```
