# G2 集中复审与 G3 启动判定

2026-12-29，DAX-RB-1.2.1。**G2 暂不关闭，G3 暂缓正式启动。** 已登记的 24 条开发路径通过复验。额外测试确认两项影响调用追溯的 P0 问题，涉及 G2-04 和 G2-07。允许离线准备 G3 接口、样本与预算方案。真实模型调用、M2 整体和 R0 发布均未放行。

依据为 [G2 复审条件](../../docs/G2_PLAN.md#复审条件)、[SRS N05、N06 与 §7](../../docs/engineering/01_需求基线/DataAgentX_SRS_v1.2.md)、[DD03 §3–4](../../docs/engineering/04_详细设计与实现准备/DataAgentX_DD03_Runtime与Provider_v1.2.1.md#budget)、[DD05 §3](../../docs/engineering/04_详细设计与实现准备/DataAgentX_DD05_存储接口与集成_v1.2.1.md#transactions) 和 [DD06](../../docs/engineering/06_评测与验收/DataAgentX_DD06_评测与验收设计_v1.2.1.md)。P0 是本次对修复顺序的建议。

## 两项阻塞

### P0-1　已执行的 SQL 在进程重启后少记一次

测试子进程使用原驱动发起真实只读业务查询，在选定步骤等待 PostgreSQL 确认完成。应用库写入派发事件、事务尚未提交时退出子进程。父进程保留独立观察到的调用 ID，由新运行时执行重启清理。对照组分别在启动前、派发事件提交后退出。

| 退出点 | 实际工具次数 | 终态账本 / 工具 CallRecord 数 | 最后一次记录 | 判定 |
| --- | ---: | ---: | --- | --- |
| 首次业务工具启动前 | 0 | 0 / 0 | released | 通过 |
| 质量查询已执行，回执未提交 | 1 | 0 / 0 | released | 失败 |
| 总体查询已执行，回执未提交 | 2 | 1 / 1 | released | 失败 |
| 分组查询已执行，回执未提交 | 3 | 2 / 2 | released | 失败 |
| 分组派发回执已提交 | 3 | 3 / 3 | abandoned | 通过 |

五例都只有一个 `PROCESS_RESTARTED` 终态，无重放、无正式 Claim。差异发生在计数与审计记录。[SQL 派发](../../src/dataagentx/investigation_runtime.py#L125)启动后用内存保存回执，[补记逻辑](../../src/dataagentx/investigation_tasks.py#L244)依赖原进程。新进程的[重启恢复](../../src/dataagentx/agent_dispatch.py#L125)仅处理模型派发窗口，剩余 SQL 预留被[终态结算](../../src/dataagentx/runtime_accounting.py#L158)释放。此前的同进程写账故障和模型重启用例没有覆盖这个组合。

**关闭条件**　按原调用 ID 持久记录 SQL 可能已发的边界，重启时区分可证明未发、结果未知和回执已提交。保留可能已发调用的次数与可追溯状态，不虚构已收到的结果。上述五例均须通过，取消先于启动时仍释放未发预留，已有同进程补记和禁止重放行为不得退化。

### P0-2　模型用量已知，结算回滚后丢失实际值和超估标记

在 Mock 完成响应规范化后，由测试侧独立记录用量。应用库结算事务一次性中断，后续读写恢复正常。表内数字按输入 / 输出 Token 列示，输入估算均为 712，输出上限均为 500。

| 中断点 | 适配器已返回 | 账本已知合计 | 未知占额 | 核对状态 | 判定 |
| --- | ---: | ---: | ---: | --- | --- |
| 普通响应，提交前 | 712 / 108 | 0 / 0 | 712 / 500 | unknown | 失败 |
| 超估响应，提交前 | 713 / 108 | 0 / 0 | 712 / 500 | unknown | 失败 |
| 超估响应，提交后回执丢失 | 713 / 108 | 713 / 108 | 0 / 0 | estimate_exceeded | 通过 |

三例均为 `EXECUTION_FAILED`，各计 1 次模型、2 次工具，没有新增派发或业务结论。前两例保留未知额度，但实际值无法从 CallRecord、终态账本或迟到用量表恢复。这里只模拟用量，未产生外部账单。

[响应结算](../../src/dataagentx/agent_dispatch.py#L201)和动作记录同事务提交。提交前回滚后，[异常收尾](../../src/dataagentx/investigation_runtime.py#L350)只能读到已派发状态，按用量未知结清。原响应并非终态后到达，没有进入迟到用量表。

**关闭条件**　按调用 ID 幂等恢复已经取得的用量与超估差异。提交前失败能够补记，提交后回执丢失不重复计账。实际超估后停发，真正未知的用量仍占额。恢复账目不得重发模型请求、修改已发布终态或把失败任务变成完成。

## 其余验收结论

| 范围 | 复核结论 |
| --- | --- |
| G2-01、08 登记与追溯 | [原矩阵](../g2/matrix.csv)和[原观测](../g2/observations.jsonl)保留原字节。42 项摘要匹配。新跑 24 项的状态、原因、调用顺序、尝试、用量、Claim 数与业务核对结果均与原归档一致。0 个未执行，0 个无法判定 |
| G2-02、03 工具与授权 | 原测试覆盖本域授权、撤权、错误 Scope、跨任务引用、动作拒绝和中间证据不可公开读取。按已有功能契约及回归判定通过。没有进行攻击性测试，不能给出无安全漏洞的保证 |
| G2-04 预算 | 正常三维 12 次工具、7 次模型。含两次超时的三维申请第九次模型调用前停止。正常与已登记异常通过，以上两个事务中断场景未达标 |
| G2-05 反馈与发布 | 首维类别完成后，第二维渠道触达 1001 行探针。实际 7 次工具、4 次模型，最终只公开 3 项阻断证据，0 条 Claim。未将前一维的完成结果混入调查结论 |
| G2-06 数值 | [独立复算](check_g2_business.py)从冻结输入和登记变体重建 23 组快照与 Scope 指纹，G221 空口径。8 个完成任务共 16 窗、32 条组窗、32 个贡献分量与残差全部对应。另经完整 G2 链路核对 A3-07 同名异 ID 变化 −1/4 和 A3-08v2 含新增、退出变化 +1/2，分析证据及报告逐项一致 |
| G2-07 生命周期 | 满队列答复 200，后台调度器无需手动推进即可完成重入。累计排队 109 → 659 ms，人工等待停止，首次开工时间不变。取消、无 Scope 摘要与唯一终态复验通过。SQL 重启计账待修复 |

本次 24 项产生 8 项完成、4 项证据不足、8 项预期失败、2 项取消和 2 项预算到界。16 项未完成任务均为零 Claim。8 项完成中 7 项使用 A3-11、1 项使用 A3-09，原矩阵的贡献均为共享组。另测的 A3-07、A3-08v2 保持独立计数。原矩阵可证明集成路径，无法据此推断独立业务样本数、正式 T02 选择准确率或正式 T05 达标。

单次实测中，G2 分组查询取消的关停新发、本地退出、SQL 后端退出分别为 17.89、56.33、57.86 ms。G223 模型在途取消为 20.890、41.735 ms，无在途 SQL。上述观测满足本次 2/5/10 秒检查，正式 T10 仍需至少 20 项取消和 20 项界限测试。

## G3 准入顺序

1. **可先离线准备。** 核对真实适配器协议、知识目录与样本。三维成功路径已用满 12 次工具，加入检索前须安排合法复用或明示受限退出。不得隐藏调用或直接增加上限。
2. **本次工程放行条件。** 两项 P0 修复后，对照下表重跑原回归和 12 项补充检查，复核 24 个任务、唯一终态、账本及 G0 完整性。按 G2 路线复审后再正式进入 G3。
3. **真实模型首发条件。** [合成运行配置](../../docs/engineering/04_详细设计与实现准备/DataAgentX_合成运行配置_v1.2.1.json)中 `real_binding` 仍为空。按 DD03 §4 先登记 Provider/模型、完整输入估算及限制、输出 cap、实际与未知用量、取消及残余处理、带日期价格和整次运行的次数与费用停止规则。允许先采用 audited 小样本。不要求先证明 strict_calibrated。
4. **后续独立验收。** [DD04 §1–2](../../docs/engineering/04_详细设计与实现准备/DataAgentX_DD04_检索证据与报告_v1.2.md#retrieval)的最小检索与知识证据，以及 DD06 正式 T04、T09、T10、T11、评测和发布验收仍未关闭。正式用例封存需补足完整配置、Scope、报告、原始证据与可重评分材料。现有摘要可复查版本和部分结果，不能仅凭摘要复原全部正文或证明预登记时间。

## 运行记录

[脱敏观测](G2_gate_observations.json)保留基线清单摘要、增量核对文件摘要、复跑标识、套件计数和补充检查逐项结果。受测版本为本地工作区，G2 增量尚未提交。使用 Python 3.10.12、PostgreSQL 16.15、psycopg2 2.9.13 和隔离合成数据。未改生产实现、原预期或已批准的业务数据。

| 执行范围 | 通过 | 失败 | 跳过 | 退出码 |
| --- | ---: | ---: | ---: | ---: |
| 原全量 848 项及 G1 复审 8 项，122.61 秒 | 856 | 0 | 0 | 0 |
| 补充首轮，11.14 秒 | 5 | 5 | 0 | 1 |
| 新实例复验，增加两项类别业务对照，12.45 秒 | 7 | 5 | 0 | 1 |

两轮补充失败的测试 ID 完全相同，按最终 12 项计数，不叠加首轮。失败为契约断言未满足，未用 xfail 或跳过隐藏。各实例结束时 M02 复验通过，A 域 11 条、B 域 14 条保持 staged。G0 共 89 文件、11 主例、65 控制变体、1 个衍生 Oracle。冻结契约 125 项及 Ruff 检查通过。上述独立检查退出码均为 0。

在仓库根目录复验，使用[原隔离脚本与环境要求](../g2/README.md#真实-postgresql-回归)。以下命令把本次临时路径替换为新目录。最后一条专门运行补充验收，本次返回 1。

```bash
out=$(mktemp -d)
mkdir "$out/observations"
sha256sum -c reference/g2/SHA256SUMS
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
.venv/bin/python -I -B docs/engineering/05_原型验证与实现/DataAgentX_v1.2.1契约边界核对.py --root .
DAX_G2_OUTPUT_DIR="$out/observations" .venv/bin/python -B scripts/run_g2_postgres.py \
  -s tests reference/regression_checks/review_g1_08.py --junitxml="$out/audit.xml"
.venv/bin/python -I -B reference/g2/check_observations.py
.venv/bin/python -I -B reference/g2/check_observations.py --directory "$out/observations"
python3 -I -B reference/regression_checks/check_g2_business.py
python3 -I -B reference/regression_checks/check_g2_business.py "$out/observations"
.venv/bin/ruff check --no-cache reference/regression_checks/{review_g2_gate,check_g2_business}.py
DAX_G2_GATE_REVIEW=1 .venv/bin/python -B scripts/run_g2_postgres.py \
  -s reference/regression_checks/review_g2_gate.py --junitxml="$out/gate.xml"
```
