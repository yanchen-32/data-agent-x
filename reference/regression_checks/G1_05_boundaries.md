# G1-05d–f 增量验收

2026-12-17。以公开提交 b015a796712bfc89e5a59f859e0aec0e10677d57 为对照。依据 SRS §4.3–4.4、DD02 §2–4、冻结 ScopeSpec 与 AggregateRow、DD06 §4 T05。

## 前置核对

- [T03-B](T03_B_closure.md) 与 [恢复记录](T03_recovery_acceptance.md) 的四条链路复核通过。R01–R03 恢复，R04 仅剩未成熟，未返回比较或分组。原始失败证据、审批可见性、旧 Scope 拒绝、新质量检查及独立预期均有核验。恢复报告的 9 个文件指纹匹配，未发现需优先修复的实质缺陷。
- [上一轮报告](G1_05_contribution.md) 的 6 个文件在本轮开工前核对一致。已有 decompose_rate_change、不可变组窗及分解结果、A3-08 v2 逐项 Oracle、SRS 纯结构示例、零基期整组更替和三维 PG 回归。继续使用该入口和公式。历史报告指纹对应原提交，当前增量指纹另列。
- 原有重复组键、计数、双窗守恒、截断、质量与证据错绑拒绝逻辑保留。本轮将错误定位到具体窗口、字段或查询模板，补充契约要求的缺失校验。未修改 G0 输入、参考计算、冻结预期或生产 SQL。

## 新增逐例结果

[边界测试](../../tests/test_contribution_boundaries.py) 分别以离线聚合和隔离库的受控查询为生产输入。独立侧先从订单调用 category_cohort 或 channel_cohort，再用 reference.contribution 计算，额外以手算净贡献交叉检查。六例只按业务输入计一次。B01–B04 复用原始输入或冻结变体，B05–B06 是 A3-08 v2 副本上的开发控制，未将新标签登记为冻结真值。

|案例|输入与边界|独立预期与实际贡献（ratio）|总变化|残差|
|---|---|---|---|---|
|B01|A3-07，同名不同 ID，两组共享且组内变化反向|A 组内 +1/4，B 组内 −1/2，两项结构均为零|−1/4|0|
|B02|A3-09，未知组在两窗均存在|`__unknown__` 两窗各 2 单、退款 2 单，组内和结构均为零。A 组内 +1/4|+1/4|0|
|B03|A3-11，单地区渠道，非有限小数|app 组内 −13/72、结构 +25/72，web 组内 +11/24、结构 −5/24|+5/12|0|
|B04|A3-01-EQUAL，双窗均有支付且均无退款|共享组的组内和结构均为零|0|0|
|B05|A3-08 v2，将 ER2-A-C1、ER2-C-C3 标为 failed|A 组贡献为零，B 退出 −1/2，C 新增 +1/2，净变化为零且保留两项|0|0|
|B06|A3-08 v2，B 和 C 的退款均标为 failed|A 组内 +3/8、结构 −1/8，B 退出和 C 新增均为精确零，缺席窗保持为空|+1/4|0|

逐组核对生命周期、实际窗的 N、U、权重与率、各适用分量和净贡献。贡献以 Fraction 计算，未按显示精度取整。B04 全零与 B05 正负抵消分别核对。

## 输入拒绝与范围

修复前用合成调查逐一替换五项输入，版本同为零、分组冒充总计、257 字符展示名、字符串 false 充当成熟标记、空参数摘要均错误返回 1/2。修复后这些输入均抛出 ValueError。共享行校验分别定位 N 和 U 的错误，保留同名异 ID、空展示名 null、长度 256 的合法字段与未知组。合成单测指纹改为符合冻结格式的占位值，真实执行证据由 PG 测试提供。

校验只能确认受控调查对象中已有的绑定和一致性。授权证据 ID 解析、持久化与报告层仍待集成。六个开发场景不替代 T05 至少 30 个独立分析案例的正式验收，T03 正式阶段状态沿用 T03-B。

## 实际复验

项目虚拟环境，PostgreSQL 16.15，psycopg2 2.9.2。隔离库按 G1-05 前轮配置初始化，驱动与凭据由测试环境注入。

```bash
.venv/bin/python -B -m pytest -q -o addopts= tests/test_t03_recovery_audit.py tests/test_t03_recovery.py tests/test_t03_quality.py -k 'archive or matrix or replay'
.venv/bin/python -B -m pytest -q -o addopts= --tb=short -p no:cacheprovider tests/test_contribution_boundaries.py tests/test_contribution.py tests/test_reference_contribution.py -k 'not postgres'
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution_boundaries.py tests/test_contribution.py tests/test_reference_contribution.py tests/test_t03_recovery_audit.py tests/test_t03_recovery.py tests/test_t03_quality.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider
.venv/bin/python -B scripts/load_m02_business.py --verify-only
```

各命令退出码 0，无失败。T03 离线复核 4 项通过，29 项未选。离线贡献 90 项通过，9 项未选。真实 PG 专项 188 项通过（13.58 秒），全量 539 项通过（15.49 秒），均无跳过。以上范围有重叠，不相加。G0 核对通过 89 文件、11 主例、65 控制变体、1 衍生 Oracle。M02 双域原始记录仍为 staged，分别 11 和 14 条。

## 贡献专项与独立 Oracle 复验（2026-12-17）

使用本页绑定的增量版本，原有 12 项指纹全部匹配。先分开执行，再在隔离 PostgreSQL 16.15、psycopg2 2.9.2 环境合并执行。数据库初始化沿用前述配置。以下命令按执行顺序列出，末三条由临时测试脚本在同一环境执行，python 路径统一写作项目虚拟环境的相对路径。

```bash
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_reference_contribution.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py -k 'not postgres'
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_contribution.py tests/test_contribution_boundaries.py tests/test_reference_contribution.py
.venv/bin/python -B scripts/load_m02_business.py --verify-only
```

|范围|退出码|实测结果|
|---|---|---|
|独立参考 Oracle|0|29 通过，0.04 秒|
|生产贡献离线专项|0|61 通过，主动排除 9 个 PG 用例，0.16 秒|
|G0 清单|0|89 文件、11 主例、65 控制变体、1 衍生 Oracle|
|含 PG 的合并回归|0|99 通过，0 失败，0 跳过，0.61 秒|
|M02 读回|0|A 域 11 条、B 域 14 条，均为 staged|

合并回归含前两轮的 90 项，另有 3 个真实单维度查询和 6 个边界场景。各轮不重复累计。最初 WSL 沙箱的 Docker 连通性探针退出码 1，获准访问现有引擎后探针退出码 0，数据库用例均已实际执行。

### 对称分解推导与核算

记每窗总体有效支付单数为 N，组内有效支付与退款订单数为 n、u。某组支付占比 w=n/N，组内退款率 r=u/n，于是 wr=u/N。下标 0、1 分别代表基期与当前期。共享组两窗均有订单，可在同一差值中分别加减两个不同的中间项。

```text
先换率再换权重   w₁r₁ − w₀r₀ = w₀(r₁ − r₀) + r₁(w₁ − w₀)
先换权重再换率   w₁r₁ − w₀r₀ = w₁(r₁ − r₀) + r₀(w₁ − w₀)
两式取平均       within    = (w₀ + w₁)(r₁ − r₀)/2
                 structure = (r₀ + r₁)(w₁ − w₀)/2
```

平均后结果与替换顺序无关。新增组只有当前窗的加权项，entry = w₁r₁。退出组从基期总和移除，exit = −w₀r₀。缺席窗 n=0，组内率未定义。实际有订单且无退款时才有确定的零率。

A3-08 v2 中 A 的权重从 1/2 降至 1/4，退款率从 0 到 1，所以 within=3/8、structure=−1/8。B 退出贡献 −1/2，C 新增贡献 3/4。四项相加得 1/2，等于 4/4−2/4，即上涨 50 个百分点。

同一维度包含未知组，逐窗分组 N、U 与总体分别守恒，因而 Σwr=Σu/N=U/N。用 Fraction 保留精确分数，残差 ΔR−Σ贡献 必须严格为零。B05 的 +1/2 与 −1/2 完全抵消，净变化为零仍需保留两个分量。守恒只核对算术一致性，不能单独证明分组身份正确或存在因果关系。

### 文件 SHA-256

```text
639c432993cec581a5428cda3100c85835c4992af26e968622791cd607b96ff1  tests/test_reference_contribution.py
8a583a41f4bb557c016fd1c548345d9f824ed1450911f6bf262252e0cf271a0d  reference/manual_checks/G0_M03_A3-08_v2_contribution_expected.json
d01f25c9ce5976428bc44a4491d01541b9148111193a69429ecda4c7e8768532  src/dataagentx/contribution.py
28f13a89447347b9ea866d0a8f83b3fcdcc12f812d9386eac97838f7f9279c04  src/dataagentx/cohort_investigation.py
7ce6a972780ca07350a7e28996865674c2c040f57fedc2d2134f0d3d8f03a463  tests/test_contribution.py
2a7fc5bee2c1e49732376e47c874247861571b786d30975865958bd3eed323ac  tests/test_contribution_boundaries.py
23076d69d7f9283c7271252539a866bae9d3512c428a45933b2897ddc97a4b62  reference/contribution.py
53507d6ba6671e7ca7ca6cd4f955fa345b53be73bf98edf5fd638d5206f2b216  reference/category_cohort.py
207071252972bbd3cf6de22bc463fbd0c444068966cbb9cfd176b37f2d61629c  reference/channel_cohort.py
115afb0b7d40387dc0ef39e22af64af7ede26854d7b923e5ca33ba921d9fadba  tests/fixtures/order_boundaries/01_maturity_watermark.json
e03a1c005e6f99f5e497e452bb3de5e75aa2096f83106f730a45ebcbbec737ac  tests/fixtures/order_boundaries/07_same_label_distinct_category_ids.json
79912e4cec13c3ab34482b02c24deeda4ec443caf569839e4ee5572958550e58  tests/fixtures/order_boundaries/08_category_entry_exit.json
d9677959c20e91b6965e984035742a6524592896fbf9ce40728192a43bd8439e  tests/fixtures/order_boundaries/09_unknown_category_preserved.json
d652f050a45279f86b5900b76fdb1327ad9cefdaa114ad61a5d8e6457038f6f8  tests/fixtures/order_boundaries/11_single_region_channel_grouping.json
```
