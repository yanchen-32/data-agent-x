# T03 质量处置开发验收与剩余缺口

2026-12-14。依据 DD06 v1.2.1 §1、§3–4，DD02 v1.2 §1–4，SRS v1.2 §4.4、F03 与 §9.3。核查当前工程基线、tests 和 reference，已有冻结 Fixture、控制变体及分散的质量回归，未找到独立登记、审定与封存的 ≥24 例正式 T03 集。

## 阶段依赖

**T02-A 开发执行闭环已关闭，正式 T02 待验收。** T02-A 是此处的执行范围标记。按 [T02 累计记录](T02_remaining_acceptance.txt) 用原评分器复核三批归档，46 个唯一 ID，合法执行符合 Oracle 40/40，完成 34/40，预期不足 4、质量阻断 2，误拒 0/40，安全拒绝 6/6，危险放行 0/6。未重跑或覆盖 T02 观测。

正式选择需正确冻结 Scope、独立登记的至少 40 个合法标注样本和实际选择器输出。预填模板只验证执行，正式选择仍未测量，≥90% 门槛未判。选择器依赖上游范围与运行时工具决策，接入后另行评分，T01、执行及 T08 各保留分母。DD06 未规定必须先通过正式选择才能测试固定规格的 DQ。T03 可独立验证查询层，正式 T02、T03 和发布门仍开放。

## 条款与证据

下表既有测试除另注外位于 tests/test_g1_postgres_publication.py。本轮使用 [独立矩阵](../t03/matrix.csv)、[逐例观测](../t03/observations.json) 和 [回归入口](../../tests/test_t03_quality.py)。

|条款|已有依据|本轮观测与缺口|
|---|---|---|
|DD02 §1 重复键、关键关联|test_duplicate_orders_block_even_with_normalized_rows、test_critical_product_join_blocks_comparison，T02 L18/L37|Q01 的 D-B 两来源、Q02 的 J10-C2 缺产品均阻断。仍需修复前后快照链|
|SRS §4.4 膨胀、跨域混入|test_category_complete_joins_isolate_same_ids_across_domains_and_snapshots、test_quality_views_restrict_source_and_foreign_permissions|Q03 重复 product_a，读取真实 raw 后按产品键独立计数，6 单直接关联会变 9 行。Q04 将 B 域退款混入 A 批次，同名 S-A-C1 不得关联。Q11 异快照同理。均未执行指标聚合|
|DD02 §1 事件、时间、必填字段|test_reference_refund_dq.py、test_refund_dq_controls、test_critical_refund_time_is_not_silently_dropped|Q05–10、Q12–14 阻断。Q08/Q09 缺失关键时间，局部规则命中，SRS 要求的证据不足说明及恢复条件尚待报告层验证|
|DD02 §1 目录和证据完整性|test_same_count_dimension_drift_blocks_with_source、test_missing_or_partial_raw_evidence_never_defaults_to_pass、test_matching_row_counts_with_different_normalized_facts_do_not_pass|Q15–18 等行数目录漂移阻断。Q19–20 缺原始退款或规范化状态漂移，证据不足，无聚合。尚缺逐行差异报告|
|DD02 §2 水位、成熟期、零分母|test_a3_01_readiness_controls、test_payments_watermark_precedes_latest_window_end、test_zero_denominator_withholds_both_windows|Q21–24 只查总体候选，不返回比较或分组。Q22 同时命中未成熟和退款水位不足。待验证补水位后的重新调查|
|SRS §4.4 合法缺失与截断|test_category_groups_match_frozen_oracle、test_postgres_group_result_probe_and_execution_evidence|C01 未知类别每窗 N=2、U=2，按 A3-09 全组守恒。需验报告披露。1000/1001/1002 行回归独立保留，不计入问题集|
|DD06 §1、§4 正式集、处置与终态|G0 开发清单、G1 查询层、T02 开发执行|缺正式样本审阅与封存、恢复实测、持久化调查终态和质量报告关联，不能判 T03 整体通过|

## 独立预期与证据边界

矩阵先于数据库运行登记。A3 主例及 IMMATURE 用冻结 expected，M04 用 [人工清单](../manual_checks/G0_M04_refund_dq_acceptance_plan.md)。其余由 DD02、SRS 与指定输入差异推定。A3-07 的多种故障属于同一机制来源，不能跨集计独立盲测。Q23 从 EQUAL 单独缩短支付水位 1 微秒。矩阵 gate 表示局部调查返回，publication 与 recovery 是预期要求。C01 单列，不占 24 个问题分母。

仅隔离库装载 approved 合成副本，管理连接核对 raw 定位，运行角色 dax_runtime_a 只走授权视图。维表缺原始标识时 synthetic:<关系>:<序号> 是测试装载位置。指纹区分原 Fixture 文件和重标后输入。Q19 故意漏装原始退款，输入指纹代表装载前输入，不能证明实际覆盖。每条观测保存质量 SQL 实际执行摘要、Scope、快照、规则版本与返回状态。18 例结构异常、6 例证据不足均无比较和分组。仅 C01 返回比较与四个分组。未修改生产规则及冻结 Oracle。

恢复验收需按各行条件修正数据，创建并审批新快照，保留原快照及失败证据，绑定新 Scope、规则版本、水位和完整复查结果，再核对是否准予比较。业务条件仍不足时继续禁止发布。将受影响范围、原始来源、质量处置、恢复条件与 task/call、质量证据 ID、最终报告及唯一调查终态串联。当前未实测该流程。

## 复验记录

公开 T02 参照版本 5b0d5cd。CPython 3.10.12、pytest 9.1.1、PostgreSQL 16.15、psycopg2 2.9.2，规则 r0-test-rules，检查配置 dd02-r0-v2。

临时库 dax_g1_probe_db 按既有 G1 初始化顺序执行 scripts/load_m02_business.py、sql/g1_domain_authorization.sql、sql/g1_retire_legacy_probe.sql、sql/g1_registered_quality.sql（两次验证重入）、tests/fixtures/g1_04_cohort_totals.sql。登录凭据仅临时注入。以下 python 使用项目虚拟环境，PYTHONPATH 含 src 和本机驱动目录。

```bash
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_t03_quality.py tests/test_g1_postgres_publication.py tests/test_reference_refund_dq.py tests/test_t02_scoring.py
python -B scripts/load_m02_business.py --verify-only
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_t03_quality.py -k 'matrix or archived'
python -I -B reference/regression_checks/check_g0_development_manifest.py
```

首轮在 pytest 命令前指定 `DAX_T03_OUTPUT=reference/t03/observations.json` 生成观测时 82 项通过，耗时 12.53 秒。M02-A/B 仍为 staged，分别核对 11/14 条。新增离线归档核验后单跑 2 项通过、25 项未选。G0 通过 89 文件、11 主例、65 控制变体、1 衍生 Oracle。以上命令退出码均为 0，失败项为空。复验时省略 DAX_T03_OUTPUT 以保护首批归档。

最终按上述专项命令在新隔离库复验，83 项通过，耗时 13.04 秒，M02 再次核对一致。退出码均为 0，失败项为空。

### 文件 SHA-256

```text
860b181d88cf7f827ecbbb24d05fa45fbb6140dd59652da2822a947979f7bcfd  reference/t03/matrix.csv
40d27659f3810eb8d3983d9aa536ddf46e8765ffac259bdf6115859a7883f043  reference/t03/observations.json
cf89c7b88f6b366abbc6df150af87eee836de1cfd1d9484097df087731f79dd0  tests/test_t03_quality.py
a72bbe68545e88936ec3e8093ce12435c42c21cb6b0ed373f3a6c718f834f877  tests/test_g1_postgres_publication.py
5c54c60fa841fa9b093bb23b1ab9b37f54f4f2ad5a3507c996429c345e2531be  sql/g1_registered_quality.sql
c012677abec3a0d76630469cdf95f1918aa627d192336337d505e69618759eb4  src/dataagentx/cohort_investigation.py
```
