# G1-05 单维度对称贡献分解

2026-12-16，基线 7385d2c。[T03-B](T03_B_closure.md) 已通过开发恢复验收。契约依据为 SRS §4.3–4.4、DD02 §2–4、对象 Schema 的 decompose_rate_change 与 contribution_type、DD06 §3–4。

## 生产接口与验收映射

`decompose_rate_change(result: CohortInvestigation) -> RateDecomposition` 是内部纯函数，接收已授权的单次调查。调用方负责保持对象来源可信。生产模块不导入 reference，不接受 SQL、脱离调查的数组或用户指定的分组维度。仅从分组查询证据提取维度。独立计算结果按组 ID 排序。

|契约|实现与证据|tests/test_contribution.py|
|---|---|---|
|单 Scope、单维度|总体与分组证据绑定同一授权域、Scope、数据指纹、规则版本、指标版本、水位、质量依赖。输出保留两条查询证据和 symmetric-dd02-v1.2 方法标记|test_rejects_unbound_evidence、test_postgres_contribution|
|可发布性|仅接受 ready，无不足原因，质量完整无异常，成熟期与水位通过。无分组、缺证据、行数不符或截断均拒绝|test_rejects_unpublishable、test_refuses_incomplete_quality|
|守恒|两窗总计与各组 N 正整数、U 为 0 到 N 的整数，同窗组 ID 唯一，逐窗分别验证 ΣN 和 ΣU。双窗总体率差及相对变化需符合计数，零基期率时相对变化为空|test_rejects_bad_rows、test_rejects_invalid_comparison|
|共享、进入、退出|只按 group_id 配对，展示名随原组窗保留。未知组参与分解。缺席窗及不适用贡献为 None，实际零贡献为 Fraction(0)|test_frozen_and_order_independent、test_zero_baseline_full_turnover、test_srs_structure_only_with_duplicate_labels|
|数值与证据|GroupWindow 保存原组行及权重，组率取 U/N。GroupContribution 保存生命周期、两侧组窗、适用分量和净贡献。RateDecomposition 输出 ratio 单位总体变化、贡献之和与残差。非零残差拒绝，满足 N02 的 1e-6 容差|冻结 A3-08 v2 逐窗逐分量对照，另跑 test_reference_contribution.py|

所有拒绝均在产生分解结果前抛出 ValueError。当前模块不承担查询结果认证、对外序列化、排名、报告生成或持久化证据 ID 授权。DD06 T05 要求至少 30 个分析样本，参数化拒绝测试数量不能替代正式分析样本数。

## 理解笔记（AI 整理，供本人独立复述）

总体退款率是各组支付占比 w 与组内退款率 r 的乘积之和。若先换率再换权重，组内项按旧权重计算，结构项按新退款率计算。反过来先换权重再换率，组内项按新权重计算，结构项按旧退款率计算。平均两条路径即可消除先后顺序的影响。展开后交叉项相消，每组留下当前加权率减去基期加权率。

- 共享组的 within = (w₁+w₀)(r₁−r₀)/2，structure = (r₁+r₀)(w₁−w₀)/2。
- 新增组只有当前窗的 w₁r₁。退出组只减去基期的 w₀r₀。缺席窗没有可计算的退款率，填零会把进入或退出误解成组内率变化。
- A3-08 v2 中 A 组从 2 单退 0 单变成 1 单退 1 单，权重从 1/2 降为 1/4。组内贡献 3/8，结构贡献 −1/8，净贡献 1/4。B 退出贡献 −1/2，C 进入贡献 3/4。合计 1/2，恰好解释总体从 50% 到 100% 的 50 个百分点变化。
- SRS 的两组退款率始终为 10% 和 40%。高退款率组的权重从 20% 到 40%，总体从 16% 到 22%，全部 6 个百分点来自结构变化。它能解释数字如何变化，不能证明顾客行为或具体运营措施造成了变化。不同维度各自解释同一个差值，不能相加。

自测建议为独立推导两条路径、说明缺席窗与零退款率的差别，并手算一次守恒。当前没有本人独立实操或 L3 签收记录。

## 专项回归记录

CPython 3.10.12、pytest 9.1.1、PostgreSQL 16.15、psycopg2 2.9.2。使用项目虚拟环境。数据库沿用 T03 的独立临时库和初始化顺序，运行角色只读授权视图，测试结束清理容器。驱动与登录配置由环境注入。

```bash
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_reference_contribution.py -k 'not postgres'
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_reference_contribution.py tests/test_t03_recovery_audit.py tests/test_t03_recovery.py tests/test_t03_quality.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B scripts/load_m02_business.py --verify-only
```

以上退出码均为 0。离线贡献测试 63 项通过，3 个数据库用例未选。G0 完整性通过 89 文件、11 主例、65 控制变体和 1 个衍生 Oracle。综合回归 155 项通过，0 失败，0 跳过，耗时 12.77 秒，包含离线专项。真实 PostgreSQL 的 A3-08 v2 三个单维度各自守恒，类别逐项匹配冻结贡献预期。M02-A/B 分别 11、14 条，保持 staged。

### 文件 SHA-256

```text
82b37fcca33922a13d5fbda4687087213a4ad669453268abef25ebd6734bbe9e  src/dataagentx/contribution.py
9ef99f3c66ff126934d0965d08c3db62c2d3c4be9d574c57971ec8c859feeb92  tests/test_contribution.py
639c432993cec581a5428cda3100c85835c4992af26e968622791cd607b96ff1  tests/test_reference_contribution.py
c979a28db162d1021eb92568bd6b50e5260ea600d17fa439265145eccc40685a  tests/test_t03_recovery_audit.py
8a583a41f4bb557c016fd1c548345d9f824ed1450911f6bf262252e0cf271a0d  reference/manual_checks/G0_M03_A3-08_v2_contribution_expected.json
79912e4cec13c3ab34482b02c24deeda4ec443caf569839e4ee5572958550e58  tests/fixtures/order_boundaries/08_category_entry_exit.json
```
