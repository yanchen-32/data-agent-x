# T05 确定性分析覆盖与首批执行记录

2026-12-18。公开基线 4df0dffb5349d5356137acf934763bfd9ce95781。受测贡献模块、调查入口、查询证据、SQL 模板、装载测试辅助函数及五个参考模块与该版本逐字节一致。新增矩阵、标签、执行器与观测按文末指纹标识。

**开发候选 30/30 逐例匹配，正式 T05 待验收。** 查阅当前工程契约、reference、tests 和公开基线，未找到已审定封存的正式 T05 集。此次新增数据全部登记为 development，formal=false。没有重新执行 B01–B06。

## 条款、已有覆盖与缺口

|依据|已有案例及证据|本轮与剩余项|
|---|---|---|
|DD06 §4 T05、SRS §9.3 T05|[此前 99 项](G1_05_boundaries.md) 包括参考实现、非法输入、同案不同执行层，无法按测试函数数计案例|以矩阵中唯一业务 ID 为分母，新增 30 个确定性分析输入，逐一执行。正式资格仍需审定|
|DD06 §1、§3 独立性|[A3-08 v2](../manual_checks/G0_M03_A3-08_v2_contribution_expected.json) 为一份冻结衍生真值，校准 shared、entry、exit。B01–B04 复用已有输入或等界变体，B05–B06 为同源退款控制|新增十类机制各三例。去除维度名、案例 ID 和组名后，按同一组的双窗 N/U 配对并排序，30 个组合互异。这项检查不能证明机制独立。须按同事件和机制审阅、核对跨集泄漏、封存输入和评分配置|
|SRS §4.3、F07、DD02 §2|既有纯结构示例、同名异 ID、未知组、零变化与抵消控制|01–09 组内、结构和混合，10–18 新增、退出、换组，19–21 未知组，22–24 抵消，25–27 零基期率及归零，28–30 非有限小数。每次只分析一个维度|
|SRS N02、DD06 §3–4|既有 Fraction 守恒及错误输入拒绝|逐组精确比较两窗 N/U、权重、率、加权率、生命周期、适用分量和净贡献，核对总体变化、相对变化及残差。内部浮点容差 1e-6，本批直接比较精确分数。展示舍入待单独验证|
|DD04 §2–4、SRS F09|已有内存 QueryEvidence 与贡献方法版本|归档域、Scope、快照与质量绑定、两条聚合 SQL 及参数摘要指纹。仍缺授权证据 ID、Claim 与报告引用、展示及因果负例的完整验收|

DD06 §1 的 120 例调查拆分及 §2 的多轮配置与 T05 的 30 例分析分别登记。重复运行同一案例不增加样本数。开发标签已公开给测试侧，不能作为未见盲测标签。

## 输入、独立真值与实际链路

- [输入矩阵](../t05/matrix.csv) 的每个组写为 `组ID=N/U`，缺席窗不写该组。全域双窗、UTC、604800 秒，首窗支付在 9 月 2 日，次窗在 9 月 9 日。每组前 U 笔在次日各有一笔成功退款。未知类别由产品的空类别映射产生。矩阵和[确定性生成器](../t05_cases.py)共同定义可重放的订单输入，无随机抽样。
- [独立标签](../t05/labels.json) 在 PG 执行前生成。直接从矩阵按两种替换顺序求组内项的平均值，用加权率差减组内项得到结构项。新增和退出只取实际存在窗的有符号加权率。再从订单独立计算三维参考聚合和 reference.contribution，交叉核验每项标签。未调用生产模块生成预期。
- [执行与核验](../../tests/test_t05_analysis.py) 用隔离库装载合成副本，运行角色 dax_runtime_a 经 investigate_dimension 和 decompose_rate_change 执行。标签只在测试侧比对，快照表只存 Oracle 摘要。input_sha256 对应生成器输入，snapshot_hash 对应重新标识后的实际装载输入，scope_hash 绑定运行范围。匹配以逐组结果为准，单独的残差为零不足以通过。
- [首批观测](../t05/observations.json) 记录 30 个不同运行快照，类别 12 例、地区 9 例、渠道 9 例。共 50 个共享组、14 个新增组、13 个退出组。30 例全部 ready，未执行 0，失败列表为空。所有实际残差为零。

## 逐例结果

|案例|场景|预期变化 ratio|实测变化 ratio|残差|逐项比对|
|---|---|---:|---:|---:|---|
|T05-01|权重相等且仅一组退款率上升|1/4|1/4|0|通过|
|T05-02|总量翻倍而各地区退款率同步下降|-1/2|-1/2|0|通过|
|T05-03|三渠道固定权重且局部方向相反|-1/10|-1/10|0|通过|
|T05-04|完全退款地区缩小而零退款地区扩大|-4/7|-4/7|0|通过|
|T05-05|三个固定率渠道同时重配|1/36|1/36|0|通过|
|T05-06|两组同率权重交换产生相反结构项|0|0|0|通过|
|T05-07|低退款率组扩张压过两组率上升|-3/10|-3/10|0|通过|
|T05-08|高退款率地区扩张压过两组率下降|2/5|2/5|0|通过|
|T05-09|三组规模及退款率同时改变|-3/26|-3/26|0|通过|
|T05-10|仅新增高退款组且原组率不变|1/4|1/4|0|通过|
|T05-11|新增无退款渠道稀释总体|-5/12|-5/12|0|通过|
|T05-12|两个新地区同时进入且退款率不同|-1/6|-1/6|0|通过|
|T05-13|高退款渠道退出且余组率不变|-5/24|-5/24|0|通过|
|T05-14|零退款地区退出导致总体上升|1/3|1/3|0|通过|
|T05-15|多个类别退出且余组退款率归零|-5/9|-5/9|0|通过|
|T05-16|两窗完全换组且总体下降|-7/15|-7/15|0|通过|
|T05-17|一个共享渠道与多进多退并存|1/14|1/14|0|通过|
|T05-18|全部原地区退出且新增唯一地区全退|1/2|1/2|0|通过|
|T05-19|未知类别新增且有退款|8/35|8/35|0|通过|
|T05-20|未知类别退出且已知组扩张|0|0|0|通过|
|T05-21|未知组双窗共享且组内率与权重反向变化|0|0|0|通过|
|T05-22|双渠道组内贡献完全抵消|0|0|0|通过|
|T05-23|单个地区组内与结构非零但净值为零|1/6|1/6|0|通过|
|T05-24|新增贡献与共享组下降精确抵消|0|0|0|通过|
|T05-25|零基期率且仅新增组产生退款|1/9|1/9|0|通过|
|T05-26|零基期率且两共享组首现退款|2/7|2/7|0|通过|
|T05-27|正基期率降至零且含退出和新增|-4/7|-4/7|0|通过|
|T05-28|双窗互素总数且有正负组内项|-23/143|-23/143|0|通过|
|T05-29|极小正变化且两窗均为单组|1/195|1/195|0|通过|
|T05-30|三组循环小数权重与新增及退出|-8/143|-8/143|0|通过|

## 实际命令与退出码

项目虚拟环境，PostgreSQL 16.15，psycopg2 2.9.2。按 G1 已有临时库流程装载 M02、域授权、历史角色收尾、登记质量视图和测试授权。凭据与驱动目录由环境注入。首次生成采用独占创建，复核已有标签直接运行测试。复跑 PG 可省略输出变量，或改用新文件名，避免覆盖首轮证据。

```bash
.venv/bin/python -I -B reference/t05_cases.py
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_t05_analysis.py -k 'registered or order_oracle'
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1
DAX_T05_OUTPUT=reference/t05/observations.json .venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_t05_analysis.py -k postgres_t05
.venv/bin/python -B scripts/load_m02_business.py --verify-only
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_t05_analysis.py tests/test_reference_contribution.py -k 'not postgres'
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

|范围|退出码|结果|
|---|---:|---|
|首次标签生成|0|30 例|
|执行前独立核对|0|31 通过、2 未选，0.14 秒|
|PG 批次|0|1 个批量测试通过、32 未选，1.52 秒。批内逐例核验 30/30，失败项无|
|原始数据读回|0|M02-A/B 仍为 staged，11/14 条|
|归档和参考 Oracle 回归|0|61 通过、1 未选，0.18 秒。包含执行前的 31 项|
|G0 完整性|0|89 文件、11 主例、65 控制变体、1 衍生 Oracle|

准备阶段 Docker 探针起初退出 1，沙箱限制 WSL 访问，获准访问 Docker 后发现引擎未启动。启动既有 Docker Desktop 后隔离库正常执行。没有因环境问题跳过登记样本。

## 文件 SHA-256

```text
de70d29cfdb7c51283db7236b66f8a1b70c38693d65905da592f05654c986673  reference/t05/matrix.csv
f4ba6432f2a3ec3f82ec73010485ce106d297a49b6d7e4f7a229bb1eace6a756  reference/t05/labels.json
a615d0d1c93b36502b8194a6532128691dcf94d4b74cae202c8a111507525bc1  reference/t05/observations.json
6f45c21b2bfe93cf2f2e8ebbe4fa9fa30d154edd6997dcfd693d87002087387c  reference/t05_cases.py
7b3c81b582b5fa9da435f1f7e1e1ccb8cdbab88f05b08f22fb87a60b6f3d0f01  tests/test_t05_analysis.py
596bbce438326ad3f4f537c20a78b80190a36efde4cd97983eff8417e84cb1b3  reference/cohort.py
53507d6ba6671e7ca7ca6cd4f955fa345b53be73bf98edf5fd638d5206f2b216  reference/category_cohort.py
207071252972bbd3cf6de22bc463fbd0c444068966cbb9cfd176b37f2d61629c  reference/channel_cohort.py
4652685bd2a104a047a09e62b8eb26c9aa400330fb1a2268bce4e00987c15dba  reference/region_cohort.py
23076d69d7f9283c7271252539a866bae9d3512c428a45933b2897ddc97a4b62  reference/contribution.py
d01f25c9ce5976428bc44a4491d01541b9148111193a69429ecda4c7e8768532  src/dataagentx/contribution.py
28f13a89447347b9ea866d0a8f83b3fcdcc12f812d9386eac97838f7f9279c04  src/dataagentx/cohort_investigation.py
```

## 开发候选独立性审查

2026-12-20，T05-05 至 T05-08。对照公开提交 3e1442588f887da9029d3bada23f9bae36956792。上节 12 项指纹全部匹配。复用原始矩阵、开发真值及首批 PG 观测，未重写历史文件，未重复执行 PG。

**审查覆盖 30/30，正式准入 0 例，正式成绩未测量。** [逐例矩阵](../t05/independence.csv) 绑定原始行、生成函数、机制、维度、同机制案例、输入指纹、派生筛查和资格结论。30 例都从登记的 N/U 展开，每组前 U 单次日退款，支付时间固定、全域无地区过滤。每个机制标签有 3 例。输入、标签与观测指纹对应，但没有逐例上游业务事件谱系。不能从案例编号或不同快照推断独立来源。

[审查程序](../t05_audit.py) 在组内保留跨窗关联，以缺席标记补齐组集合，按双窗 N/U 排序，忽略名称、维度与 ID。对比原始计数、按两窗总量最大公约数约分的计数及逐窗占比，正向与时间反转各核对一次。仅比较计数特征，无法识别所有语义派生。

|检查范围|配对数|等价命中|
|---|---:|---:|
|30 个开发输入，两两比较，反向对子去重|435|0|
|30 个开发输入与 9 个历史对照|270|0|

历史对照为 [B01–B06](../../tests/test_contribution_boundaries.py)、[A3-08 v2](../../tests/fixtures/order_boundaries/08_category_entry_exit.json)、[SRS 纯结构与零基期全量换组](../../tests/test_contribution.py)。这些对照中含同源变体，不增加正式分母。程序逐例检查双方，表内按无序对统计。正反控制能检出重命名、整体缩放、分窗缩放及反转组合，并区分跨窗配对已改变的输入。

人工可复查的同类关系包括 07/08 的反向混合效应、10/13 的单组进入与退出、19/20 的未知组进入与退出。各对组计数或组间关联不同，未发现严格数值反转。01–03 与 22 都有固定权重的组内变化，06 与 22 都出现抵消，标签类别本身也不保证机制互斥。无直接数值命中只排除了所查变换。开发标签已公开，缺正式封存和独立事件审阅，统一保留为开发校准。

[正式验收协议及 G1-06 关闭条件](../t05/formal_protocol.md) 登记了 30 个待建位置、真值隔离、封存与评分步骤，以及证据 ID、Claim、舍入、非因果和离线复算的交付要求。待建位置不计为已取得案例。

### 本轮复验

```bash
.venv/bin/python -B -m reference.t05_audit
.venv/bin/python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_t05_audit.py tests/test_t05_analysis.py -k 'not postgres'
.venv/bin/python -I -B reference/regression_checks/check_g0_development_manifest.py
```

首次生成和再次核验退出码均为 0。离线测试退出码 0，40 通过、1 个 PG 批次未选，0.29 秒。G0 退出码 0，89 文件、11 主例、65 控制变体及 1 衍生 Oracle 通过。无失败项。

### 审查文件 SHA-256

```text
b8b4eea5072dba5da1462ebb609f077f8322a9ca5ec4853da607bbfe29a2e196  reference/t05/independence.csv
1b5a005a6d60dbf78d6d8fbbaf5f424e905e8e05070e167945cb3966cb3babc7  reference/t05/formal_protocol.md
513be19ca6e889e9cde91d7e33e89441685c7f336cbf85d696846ec5683c1132  reference/t05_audit.py
597d8a4709af2edeac4abea4a69206417c6be26b0d6c5f78777887d8682e1767  tests/test_t05_audit.py
7ce6a972780ca07350a7e28996865674c2c040f57fedc2d2134f0d3d8f03a463  tests/test_contribution.py
2a7fc5bee2c1e49732376e47c874247861571b786d30975865958bd3eed323ac  tests/test_contribution_boundaries.py
```
