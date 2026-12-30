# DataAgentX 当前实现架构

本文描述公开分支已实现的基础 API、独立订单字段校验、调查服务及开发联调。规划能力见 ROADMAP.md，项目边界见 PROJECT_CHARTER.md。当前开发工作区的未提交 Provider 不属于本分支。

- **最小订单字段校验**：`order_validation.py` 的 `validate_order()` 接收单行 Python 字段映射，合法时返回不可变的 `OrderRecord`，非法时抛出带字段说明的 `ValueError`。这是依据 DD02 v1.2 和 SRS §4.1 定义的局部实现，不是已冻结的外部 API 或完整导入契约。必填字符串字段为 `source_row_id/domain_id/snapshot_id/order_id/product_id/region_id/channel_id`，须非空且非纯空白；支付有效性在本实现中命名为 `is_payment_valid`，只接收布尔值，False 保留供后续规则筛选；必填 `paid_at` 只接收带时区的 `datetime` 并转 UTC，保留微秒，不解析外部 RFC3339 字符串。缺失或额外字段拒绝，`__unknown__` 维度保留，输入不被修改。本函数仅覆盖带支付时间的订单行，不处理未支付且时间为空的原始记录；不验证重复主键、单品/单次支付事实、域授权、维度目录关联、退款关系、成熟期、水位或导入批准状态，尚未接入 API/数据库。`tests/test_order_validation.py` 覆盖正常输入、非法类型/空值、缺失/额外字段、无时区时间、偏移转 UTC、False 和未知维度保留。

- **src layout**：业务包放在 `src/dataagentx/`，与项目根目录和测试分开，减少从当前目录误导入源码的问题，让开发和测试通过安装后的包访问代码。
- **pyproject.toml**：统一声明构建方式、项目元数据、Python 版本、运行与开发依赖、`dataagentx` 命令入口及 pytest 配置。
- **环境配置**：`config.py` 的 `load_settings()` 每次调用都通过标准库 `os.getenv` 读取 `DATAAGENTX_HOST` 和 `DATAAGENTX_PORT`，默认值为 `127.0.0.1` 和 `8000`，返回不可变的 `Settings` dataclass；端口转换为整数并检查 1～65535 范围，非法值抛出 `ValueError`。`main.run()` 在启动时加载配置并传给 Uvicorn。`tests/test_config.py` 使用 pytest `monkeypatch.setenv` / `delenv` 控制环境、验证默认值与覆盖、重复读取和端口校验，并替换 `uvicorn.run` 验证启动参数；monkeypatch 在测试结束时自动恢复环境和替换对象。
- **类型标注**：函数参数、返回值和容器具有明确类型，例如 `ItemService.get()` 返回 `Item | None`，提醒调用方处理查询不存在的情况；类型标注本身不执行运行时校验。
- **Pydantic**：`schemas.py` 中的 `ItemCreate` 校验请求名称长度，`ItemRead` 定义响应字段，配合 FastAPI 完成响应校验与 JSON 序列化。
- **dataclass**：`models.py` 中的 `Item` 表达内部领域数据，自动生成初始化等方法，使用 `frozen=True` 限制字段赋值；默认不校验字段类型，也不负责 HTTP 输入校验。
- **测试组织**：`tests/test_health.py` 检查健康接口状态码与响应体，`tests/test_items.py` 检查创建成功、空名称拒绝和查询不存在；二者通过 FastAPI `TestClient` 调用接口。`tests/test_service.py` 使用函数级 pytest fixture 为每个测试创建独立的 `ItemService`，直接验证初始状态、创建与查询、缺失查询、合法 ID 下界和 ID 递增，不经过 HTTP 层。运行 `.venv/bin/python -m pytest` 执行全部测试。
- **日志处理**：使用标准库 `logging`，`logging_config.py` 在根 logger 没有 handler 时添加 stdout 输出及时间、级别、模块名格式，默认级别为 INFO；业务模块通过 `getLogger(__name__)` 记录创建成功（INFO）和查询不存在（WARNING）。

## 独立参考计算

`reference/cohort.py` 的 `calculate_reference(input)` 仅使用标准库，位于生产包外，不导入 `dataagentx` 或共享生产校验工具，也不读取 Fixture 的 `expected`。它对小型合成输入独立解析 UTC 时间、构造半开支付队列、检查逐单成熟与两类水位，按订单集合去重成功退款，使用 `Fraction` 计算率及变化。前提不足时业务指标为空，候选订单另列为诊断。重复订单/事件、域快照混入、孤立或支付前退款以 `ValueError` 拒绝。退款缺少必需时间 `refund_at` 也会抛出 `ValueError`，错误包含退款 ID 和来源行。生产 DQ 状态映射属于独立验收范围。该入口的职责限于订单队列和总体退款率。

`reference/manual_checks/2026-10-14.md` 与 JSON 先于参考函数保存两个 Fixture 的输入驱动逐单推导及静态数值，标注输入 hash 和既有预期曾被阅读的限制；不声称首次盲审或用户独立验收。`tests/test_reference_cohort.py` 将实际参考计算与该记录、原静态预期对照，并验证水位/未成熟控制变体、重复订单拒绝、空队列阻断和输入不被修改。

同一测试文件使用 `pytest.mark.parametrize` 对 A3-04/05 固定输入调用既有参考函数，并与冻结预期核对候选订单、发布指标及变化。A3-04 的测试侧局部核验另按输入的支付有效性、半开支付窗、闭合退款观察期、as_of 和退款订单去重规则复核诊断 N/U/率，不读取参考函数结果来计算诊断，不把静态 `diagnostic_cohort_metrics` 当作参考函数已返回的字段，也不把未发布的 `metrics.N=null` 改写成0。A3-05 同时核验 `Fraction` 精确数值和类型。[初始回归记录](../reference/regression_checks/A3-04_A3-05.md) 保持原样；[参数化运行记录](../reference/regression_checks/A3-04_A3-05_parametrized.md) 保存本次命令、结果及静态文件核验信息。未扩展参考函数接口、引入框架或回填冻结预期。

`test_reference_a3_06_counts_refund_orders_not_events` 对已具备输入和人工预期的 A3-06 直接调用既有参考函数，核验同单两笔不同事件ID的成功退款只计一个退款订单、双窗候选集合、N/U/率及变化，并检查 `Fraction` 类型和 Fixture 不被修改。[A3-06 回归记录](../reference/regression_checks/A3-06.md) 保存实际运行命令、结果及冻结文件核验信息；没有将静态事件诊断当作参考函数返回值，也未修改预期或参考实现。

`reference/category_cohort.py` 的 `calculate_category_reference(input)` 新增最小类别分组参考计算，仅依赖标准库和既有总体参考函数，不导入生产业务包或读取 `expected`。它复用总体参考函数的候选队列、输入检查和比较前提，保持 `reference/cohort.py` 不变；再按订单/退款复合键重建成功退款订单集合，通过 `(domain_id,snapshot_id,product_id)` 关联产品，以类别ID归组。类别目录只补展示名，同名ID不合并；所有输入订单的产品关联先核验，缺失产品复合键抛出带订单及来源定位的 `ValueError`；只有合法产品的非关键类别ID缺失归入 `__unknown__`，已知ID无展示名时保留ID，目录重复键或域/快照混入抛出 `ValueError`。结果保留总体字段，另返回率为 `Fraction` 的 `aggregate_rows` 及两种订单归组台账；每窗只输出有候选订单的类别，总计身份字段均为空，前提阻断时不发布聚合行。`tests/test_reference_category_cohort.py` 对照 A3-07 冻结四条类别行及两条总计行，验证来源追溯、互斥穷尽、N/U汇总、精确比率和关键控制变体。[运行记录](../reference/regression_checks/A3-07_category.md) 单独保存；未接入生产SQL、正式序列化、授权、批准导入或贡献分解，不将共享总体前提说成两套独立总体算法。

A3-08 当前输入为修订v2：`08_category_entry_exit.json` 使用新快照、八笔支付和六笔有效退款，A两窗共享且退款率0→1、支付占比1/2→1/4，B仅基期、C仅当前且二者均有有效退款。来源与先行静态数值保存在 `reference/manual_checks/A3-08_v2.json/.md`，缺席组不补行，成熟水位、唯一复合键和分组N/U汇总由静态检查核对。另在 `reference/manual_checks/A3-08_v2_expected.json/.md` 保存仅据input逐单推导的预期后，实际调用既有类别参考函数，六条聚合行及总计变化与冻结expected全部一致；该记录包含可复现命令与hash。旧六单输入原字节保存在 `08_category_entry_exit.v1.json`；四项原计算回归仍绑定v1及原SHA-256，旧手填JSON不改。v2已增加四项专门pytest计算回归，绑定先行冻结哈希，复用既有辅助函数核对六行精确结果、来源、生命周期与守恒，并逐项检查输入及预期不变；v1原四项保持不变且通过，运行证据见 `reference/regression_checks/A3-08_v2.md`。仍待用户独立人工验收，不将v1通过记录冒称v2验收；本阶段未实现贡献分解，也未更新路线图完成状态。

## 首批业务边界样例

`tests/fixtures/order_boundaries/` 保存 11 个主合成 JSON 样例及 A3-08 v1 冻结历史副本及 `ORACLE.md` 独立人工推导记录，覆盖成熟期/退款水位、UTC 半开支付窗口/闭合退款观察期、重复订单阻断、单窗口分母为零、单地区过滤、同单多笔成功退款、同名不同ID类别分组、类别共享/新增/退出、合法产品关联下的非关键未知类别保留、缺失关键产品关联阻断及单地区过滤后的渠道分组。成熟水位样例包含等号通过和提前 1 微秒未成熟两个控制变体。零分母样例分别记录未发布的比较指标和人工队列诊断；地区样例同时保存被排除来源行及漏过滤反例；A3-06 保存不同事件ID的合格退款事件集合与退款订单集合，两窗事件数同为2而U分别为1和2，区分正常多次退款与重复事件ID异常。A3-07 保存两个同名类别的独立ID、产品复合键关联、分组来源台账，以及双窗各两条类别行和一条总计行；每窗分组N/U汇总等于总计，展示名不作身份键。输入、业务规则、计算依据及预期结果一并保存，预期值静态填写，不调用待测代码或参考函数生成。`tests/test_boundary_fixtures.py` 只验证样例完整性、来源关联、事件诊断与订单计数及预期算术一致性；A3-07 另核对静态分组身份、来源互斥穷尽、汇总以及输入的成熟与水位约束，不证明业务计算器、批次 DQ、SQL 或分组计算已实现，未扩展参考函数。记录尚待用户独立人工复核。这里只完成首批样例，不将调查原型里程碑标记为完成。

A3-07 另有四项按“支付窗 × 类别ID”参数化的来源追溯检查，使用人工固定的订单和退款来源行台账，与原始输入的复合订单键关联、静态组身份及N/U/率核对，覆盖两个无退款组。该检查只验证这一合成样例的一致性，不实现通用退款筛选或分组计算；创建阶段的待补清单在 `ORACLE.md` 中保留为历史，2026-10-21 新增的分组参考计算覆盖另行记录。

A3-09 `09_unknown_category_preserved.json` 固定八单五退款，两窗同时包含已知类别及非关键未知类别。订单完整关联同域/快照的唯一产品，只有product_unknown的category_id为null；未知组身份为(category,__unknown__)，不以产品关联失败制造未知。先行逐单依据见 `reference/manual_checks/A3-09.md`；静态检查核对窗口、成熟水位、唯一复合键、退款来源及分组N/U守恒。两窗总率的先行预期为1/2→3/4，已知/未知组退款率不同。现已先保存 `reference/manual_checks/A3-09_expected.json` 独立台账，再新增一项固定计算回归，绑定Fixture、台账和input指纹；从input调用既有类别参考函数，对照六行精确Fraction、总计变化、来源及守恒，并核对输入/预期与文件未变。冻结及实际输出见 `reference/regression_checks/A3-09.md`，不改创建阶段记录或既有未知变体；未实现关键产品关联异常的生产DQ映射。

A3-10 `10_missing_product_join_blocks.json` 新增四笔支付、两笔合法退款，仅当前窗J10-C2 / r10-row-c2缺失产品复合键关联。独立说明和来源台账保存在 `reference/manual_checks/A3-10.md/.json`，先行预期为blocked_by_quality，两窗发布指标及变化均null、无聚合行或归组台账，不降级成unknown。静态检查核验唯一故障、来源和其余时间/成熟水位/键约束均合法。现已新增固定拒绝回归，先确认真实红灯后定点修复：参考层在比较门槛之前拒绝任一输入订单缺失产品复合键，不再降级unknown；合法category_id=null与已知ID缺展示名仍保留。旧missing=product变体更正为ready/immature拒绝测试，来源及实际输出见 `reference/regression_checks/A3-10.md`。冻结Fixture与原独立台账不改；当前以ValueError拒绝，不是生产blocked_by_quality状态映射，未验收生产DQ。

## 订单字段的依据与校验边界

当前有效契约为 DAX-RB-1.2.1 清单中的 DD02 v1.2、SRS v1.2 和对象 Schema v1.2.1。对象 Schema 的 26 个定义描述调查接口和证据，尚无 `OrderRecord` 或原始 `orders` 行定义；本地结构不等于已冻结的订单导入 Schema。函数只使用标准库，不在运行时加载设计文件。

| 字段 | 当前单行校验 | 依据 |
| --- | --- | --- |
| `source_row_id` | 必填、非空且非纯空白字符串 | DD02 §1 的原始来源追溯；字符串类型是局部实现约定 |
| `domain_id`、`snapshot_id` | 必填、非空且非纯空白字符串，最多 256 字符 | DD02 的域/快照隔离语义；共享标识长度与有效 `ScopeSpec` 的 `minLength=1/maxLength=256` 一致 |
| `order_id`、`product_id`、`region_id`、`channel_id` | 必填、非空且非纯空白字符串 | SRS §4.1 的订单语义；字符串类型是局部实现约定 |
| `paid_at` | 必填、带时区的 Python `datetime`；转 UTC 并保留微秒；转换超出可表示范围时抛出 `ValueError` | DD02 的必需支付时间及时间规范化语义；不实现外部 RFC3339 字符串解析 |
| `is_payment_valid` | 必填、严格布尔值，False 保留 | SRS 的支付有效性语义；字段名和布尔类型是局部实现约定 |

校验顺序为映射类型、字段完整性、额外字段、ID 类型与长度、支付时间、布尔值、UTC 转换；合法时构造不可变 `OrderRecord`，输入不被修改。`tests/test_order_validation.py` 分别验证正常输入、缺失必填字段、非法字段值，并覆盖 256/257 字符、UTC 日期上下界、整数 0/1 不能替代布尔值，以及已有 tzinfo 但实际偏移为空的时间。`__unknown__` 标识保留不等于验证过维度目录；单行字段校验不证明授权、唯一性、退款关联、成熟期、水位或批准状态已通过。

## 最小渠道参考计算与A3-11

`reference/channel_cohort.py` 的 `calculate_channel_reference(input)` 位于生产包外，只依赖标准库及既有总体函数。它复用过滤后的支付队列、成熟/水位及总体字段，从原始退款按完整订单复合键重建成功退款订单集合，按订单channel_id归组，用Fraction计算渠道率与同Scope总计并核对总体一致性。产品/渠道/地区目录核对完整复合键、唯一性和域快照，全部原始订单关键产品关联在不足返回之前检查；渠道目录只提供展示名。本最小参考范围要求已登记渠道，未知渠道明确拒绝为支持范围限制，不将此行为宣称为DD02的正式未知维度业务处置。

返回保留总体字段并新增aggregate_rows、group_order_ids、group_refunded_order_ids；A3-11 ready输入产生四渠道行和两总计行，总计身份字段为空。比较不足时无聚合行/组台账，异常以ValueError拒绝；没有新增生产DQ映射、鉴权、SQL、贡献或正式序列化。

`tests/test_reference_channel_cohort.py` 已完成实施方案C01及按双窗参数化的C02，共3项固定回归；直接从冻结input计算，与先行A3-11_expected.json比较六行及总体变化、精确Fraction、渠道身份、订单/退款来源、东南排除和分组守恒，并绑定四项既有指纹、逐测试检查输入与文件不变。另有C03全地区控制：仅在深拷贝上清空地区过滤，假定该合成控制已另获授权，对照先行unfiltered_counterexample核对各渠道精确数值、新增东南订单/退款及来源；两种Scope均检查分组互斥穷尽和N/U守恒，西北结果在全地区调用前后不变。C04补齐产品/地区/渠道目录重复及域快照混入拒绝，确认西北和过滤外东南订单的产品缺失在ready/immature两种前提下均拒绝并定位订单/来源/完整键；产品合法而类别未知的兼容性保持。C05先保存独立控制预期，再核验成熟/支付水位/退款水位各差1微秒及空基期的不足阻断、三个等号允许和正分母零退款的正常发布；不足时两窗指标和分组均不发布，合法零退款时保留Fraction(0)且基期率0只使相对变化为空。C06按已发布定义补四类退款追加事件的双窗控制：同单第二笔有效success按订单去重，failed、H后或as_of后事件不增加U，实际六行和总体变化仍匹配原冻结预期；as_of后事件同时在H后，不声称孤立覆盖as_of。C07复用_InputOnly及既有冻结保护，补充重复调用、修改旧返回值与交错Scope的隔离检查，以及订单、退款、产品、类别、渠道、地区分别逆序和联合逆序后的聚合与台账不变性；单行产品/类别目录只在深拷贝控制中补合法未引用项后重排，各变体均重复调用并恢复原输入核对，两个窗口的率显式保持Fraction，总体候选按集合比较。当前渠道测试共42项，运行及限制见[渠道回归记录](../reference/regression_checks/A3-11_channel.md)。C08展示名补强仍待后续，不据固定样例与合成控制关闭G0其余缺口；总体/类别/渠道函数和生产Runtime均未因C03～C07修改。

公开候选工作树按顺序通过渠道42项、相关110项及全量170项，主冻结输入/预期与45份运行文件指纹不变；[逐项评审](../reference/regression_checks/A3-11_Must_review.md)仅关闭A3-11最小渠道参考C01～C07 Must。C07与评审随公开追加交付，源码及执行证据由[公开版本摘要](../reference/regression_checks/A3-11_full_regression_public_manifest.json)绑定；此前开发树175项单独保留历史范围，C08、G0其余缺口、生产及用户本人验收保持开放，本地公开pytest不是CI。

## 最小地区参考计算

`reference/region_cohort.py` 的 `calculate_region_reference(input)` 已实现，位于生产包外，只依赖标准库和总体参考入口。复用总体过滤后的双窗候选、成熟/水位和比较状态，独立按完整订单复合键扫描成功退款并去重，按订单region_id归组，以Fraction计算组/总计并核对总体。地区/产品目录核对完整键、唯一性及域快照，所有原始订单关键产品关联检查先于不足返回；不通过产品类别或channel计算地区结果。

已登记ID缺label保留ID；调用侧已预审的合成Scope内，非关键未登记地区或显式__unknown__留在候选并归未知组。非法过滤、源地区坏格式及关键关联故障拒绝，unknown归类不证明权限；函数不实现授权、不接受权限开关、不读取expected/文件或修改input。输出保留overall并增加aggregate_rows、group_order_ids及group_refunded_order_ids；不足时不发布聚合行或组台账，异常用ValueError，不新增生产DQ映射。

RG01.W返回四行，RG02.A合成全地区返回六行，均匹配先行冻结Oracle；首批13项同时检查来源/守恒、SE退款去重、过滤Scope成熟差异、关键产品拒绝、代表性未知/缺label及输入隔离。运行与版本见[region回归记录](../reference/regression_checks/G0_M01_region.md)。公开工作树地区13项、相关123项及全量183项实际本地通过，源码和冻结文件由[公开版本清单](../reference/regression_checks/G0_M01_region_public_manifest.json)绑定；开发188项保留原版本/范围。完整矩阵和三维共同Scope仍待验收，M01/G0未关闭，没有生产Runtime或真实授权能力变更，本地公开pytest不是CI。

## 最小贡献参考计算

`calculate_contribution_reference(grouped_result, dimension_id=...)` 接收同一 Scope 的一次完整参考聚合。可直接传入类别、地区或渠道参考入口的双窗结果。调用方负责保持 Scope 与上游聚合的来源绑定。现有聚合行没有域或快照字段，分解入口能检查维度、聚合完整性和统计一致性，无法从聚合数字重建 Scope 或验证授权。[贡献参考函数](../reference/contribution.py)

函数校验 `ready` 状态、成熟期和两类水位、双窗总计、行身份唯一性以及 N/U 守恒，再按 DD02 计算 `within`、`structure`、`entry` 和 `exit`。结果包含互斥且穷尽的生命周期集合、实际组窗、各项贡献和精确残差。权重、率与贡献采用 `Fraction`，贡献单位为比例差。缺席窗口从组窗映射省略。非法输入抛出 `ValueError`。函数只依赖标准库，从输入计数构造新结果，保留输入对象的原始内容。

## PostgreSQL 业务表与 M02 装载

[初始化 SQL](../sql/g1_business.sql) 在业务数据库建立 `dax_raw` 与 `dax_normalized`。原始层按 `(domain_id, snapshot_id, relation_name, source_position)` 识别批次中的行位置，JSONB 保留完整字段、时间原文和 `source_row_id`，可查询重复业务键、缺失时间和孤立关联。快照保存冻结文件、输入和 Oracle 指纹、规则版本、Scope 上下文、导入状态、`as_of` 与两类水位。规范化层有订单、退款、产品、类别、地区、渠道六张表，均按 `(domain_id, snapshot_id, 局部 ID)` 定义业务主键。退款引用同域同快照订单。支付时间、退款时间和快照时间均为 `timestamptz`，装载与核对会话使用 UTC。

[M02 装载脚本](../scripts/load_m02_business.py) 需要 Python 能导入 `psycopg2`，连接参数由 libpq 读取，如 `PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER` 和仓库外的密码文件。用装载账号连接已创建的业务数据库，在仓库根目录运行：

```bash
python scripts/load_m02_business.py
python scripts/load_m02_business.py --verify-only
```

脚本仅装载 G0 冻结的 M02 A/B。初始化及首次装载在同一事务完成。脚本先核对指纹并从原始表读回，再显式检查作用域、重复业务键、必需时间、缺少产品、孤立退款及退款早于支付，随后写入并逐字段读回规范化表。重跑时对已存在的两域数据执行一致性核对，并发首次装载按事务锁串行。快照状态为 `staged`。当前 G1-01 的结果覆盖双域结构和数据一致性，生产批准、只读角色及授权视图由后续阶段验收。

PostgreSQL 16.15 实测 A/B 分别读回 11/14 条原始记录。两个域可存放相同局部订单与退款 ID，完整键联接返回各自来源。六条原始层 DQ 探针在回滚前可查询，回滚后仅保留 25 条冻结记录。[实际 SQL 和输出](../reference/regression_checks/G1_01_business_postgres.txt)

## PostgreSQL 基础只读角色

G1-02 的[历史角色配置 SQL](../sql/g1_readonly_role.sql) 只在独立临时 PostgreSQL 实例中复现，由管理员在装载数据后执行。它建立非所有者、非超级用户的登录角色 `dax_g1_reader`，仅显式授予验收模式 `USAGE` 和订单视图 `SELECT`。角色默认使用只读事务和固定 `search_path`。凭据在仓库外配置，例如由管理员在 `psql` 中运行 `\password dax_g1_reader`。该历史验收视图包含两个域的 `staged` 订单。

以运行时角色独立连接，运行 `python scripts/check_g1_readonly.py`。探针核对实际登录角色和对象所有权，再显式开启读写事务，确认 `INSERT`、`UPDATE`、`DELETE` 均因权限不足返回 `42501`。各次失败后回滚，并在原连接验证合法查询恢复。所有者对照使用相同语句且三次均能影响一行，再分别回滚。[实际探针记录](../reference/regression_checks/G1_02_postgres_readonly.txt)

## PostgreSQL 域授权视图

[域授权 SQL](../sql/g1_domain_authorization.sql) 由管理员在已初始化业务表的专用业务数据库中执行一次。业务底表和授权视图由不可登录角色 `dax_business_owner` 持有。两个运行时角色 `dax_runtime_a`、`dax_runtime_b` 分别获业务库的 `CONNECT`、己域模式的 `USAGE` 和七个视图的 `SELECT`。脚本撤销 `PUBLIC` 对本库及受管业务模式、表和视图的授权。其他所需的非所有者数据库账号须显式获授 `CONNECT`。运行时角色使用固定的 `search_path` 和默认只读事务，凭据在库外配置。

`dax_domain_a` 和 `dax_domain_b` 分别固定到合成域 `domain_m02_a` 和 `domain_m02_b`。每域的快照视图仅返回本域 `approved` 快照，订单、退款和四张目录视图按完整域及快照键继承该过滤。视图使用显式列清单和 `security_barrier`。两份冻结 M02 快照当前仍为 `staged`，所以新运行时视图返回空集合。域授权 SQL 只配置权限和可见性，导入状态由独立的审批流程管理。

在 PostgreSQL 16.15 上，两角色使用独立凭据验证己域视图可查询。对方域视图、原始表和规范化底表的直接查询，以及切换至对象所有者，均返回 `42501`。实测目录核查覆盖 `PUBLIC` ACL、对象所有权和角色成员关系。用回滚事务中的合成记录验证了同名快照跨域共存时的 `staged`、`approved` 和 `quarantined` 可见性。应用库隔离、受控查询模板及地区授权按各自契约验收。[实际初始化与查询记录](../reference/regression_checks/G1_02_postgres_domain_authorization.txt)

[双域权限探针](../scripts/check_g1_domain_permissions.py) 使用两条独立登录连接，以测试库中共享同一快照 ID 的 A/B 合成 `approved` 数据检查己域七个视图的记录和来源。将绑定的 `domain_id` 换成对方域时，两个角色的七个己域视图都返回零行。直接查对方视图、底表以及切换为对方角色或所有者的 34 项探针均返回 `42501`。每次拒绝后均回滚，最终用原连接重新读回己域订单。冻结 M02 数据保持 `staged`。[执行日志与复现步骤](../reference/regression_checks/G1_02_postgres_dual_domain_probe.txt)

### 旧验收路径收尾

管理员在专用业务库完成域授权初始化后、应用开启运行时连接前，执行 `psql -X -v ON_ERROR_STOP=1 -f sql/g1_retire_legacy_probe.sql`。旧角色保留为 `NOLOGIN`，已配置的密码和相关授权被撤销。禁用提交后结束当前业务库的旧会话，再移除 `dax_g1_probe.orders`。同一业务库可以重复执行收尾 SQL。[收尾 SQL](../sql/g1_retire_legacy_probe.sql)

G1-02 数据库权限局部验收已通过。真实 PostgreSQL 验证了收尾前持有视图读锁的旧连接被结束，旧凭据无法新建连接，A/B 访问旧视图或切换到旧角色均返回 `42501`。A/B 在显式读写事务中各执行三项写入，均因权限被拒，回滚后可以继续读取己域。原始层共 25 条冻结记录，文件与 Oracle 指纹匹配。[收尾及局部关闭证据](../reference/regression_checks/G1_02_postgres_legacy_probe_retirement.txt)

## Scope 冻结与受控 QuerySpec

[`freeze_scope()`](../src/dataagentx/scope.py) 接收已解析的业务字段和单独传入的服务端 `AuthorizationContext`。请求体中的域、快照、指纹、水位和身份授权字段会被结构校验拒绝。目标域和快照选择须匹配已认证主体的服务端授权，快照必须在当前域的目录中处于 `approved`。地区过滤仅接受零个或一个 ID。空列表表示全域，须已获全域授权。省略过滤时，只有服务端登记全域默认且主体有全域授权才允许。数据库目标和快照目录均绑定当前域。

`ScopeSpec` 和窗口不可变。显式 offset 的时间统一成 UTC 微秒 `Z`，基期和当前各自须起点早于终点，且基期的两个对应边界早于当前窗。窗口顺序用于比较，地区和维度集合按冻结规则规范。Scope 哈希覆盖完整业务口径、快照和知识版本、水位与过滤，排除分配型 Scope ID 和版本。业务准入在总体调查入口检查成熟期、比较水位和有效样本，关键关联由登记质量规则核验。

[`build_query_spec()`](../src/dataagentx/query_spec.py) 构造不可变 `QuerySpec`。请求仅接受 `template_id`、`scope_hash` 和分组模板必填的 `dimension`，这些字段使用 Python 内建 `str`。模板白名单为 `cohort_totals`、`cohort_by_dimension`、`registered_quality_summary`。分组维度必须同时属于系统白名单和当前 Scope，Scope 哈希必须匹配当前冻结值。指标、两个支付窗、观察期及过滤一律从可信 Scope 继承。

构造规格时按当前主体、授权版本、地区和快照目录重查授权，数据库角色和视图模式只取服务端配置。即使模板、维度和 Scope 哈希均有效，地区权限撤销后同一查询仍会被拒绝。`dispatch_query()` 仅在通过全部检查后才调用注入的服务端执行器。规格校验失败、缺少可信身份、未授权范围分别对应 400、401、403。

M02 回归使用两域冻结输入构造独立授权上下文。替身执行器核对 A/B 只会收到各自的角色和视图，拒绝请求均在执行器前停止。[G1-03 执行记录](../reference/regression_checks/G1_03_scope_query_authorization.txt)

## PostgreSQL 总体队列查询

`compile_query()` 仅编译 `cohort_totals` 固定模板，其余已登记模板返回 `UNSUPPORTED_TEMPLATE`。模板通过 `psycopg2` 绑定域、快照、可选地区、两段支付时间窗、`as_of` 和 `horizon_seconds`。视图模式由可信 `DatabaseTarget` 指定，关系名固定。支付窗采用 `[start, end)`，退款通过 `(domain_id, snapshot_id, order_id)` 关联，并用 `EXISTS` 判断是否存在处于闭合观察期内且不晚于 `as_of` 的成功事件。同一订单计入 U 至多一次。[SQL 模板](../src/dataagentx/sql_templates.py)

`execute_postgres()` 通过 `dispatch_query()` 获取重新校验后的规格，再以目标角色打开独立连接。启用 `REPEATABLE READ READ ONLY`、固定 `search_path` 为 `pg_catalog`，每条 SQL 最长执行 10 秒。执行前检查 `session_user`、`current_user` 及只读状态，并在同一事务核对域授权视图中匹配快照的 `input_sha256`、支付水位和退款水位。事务成功后提交，异常时回滚，随后关闭连接。运行环境需安装 `psycopg2`，数据库地址、名称与角色各自的凭据由服务端通过 libpq 配置。[只读执行器](../src/dataagentx/postgres_query.py)

`execute_postgres()` 返回两个支付窗的候选 N、U 和精确 `Fraction` 退款率，N 为零时率为空。真实 PostgreSQL 使用隔离测试库的合成 `approved` 副本，A/B 双窗结果与冻结 Oracle 一致。测试还验证退款事件去重、跨域参数、回滚释放和原 `staged` 输入完整性。[候选查询执行记录](../reference/regression_checks/G1_04_postgres_cohort_totals.txt)

### 登记质量规则与总体发布

在域授权初始化后，由管理员在 PostgreSQL 16 或以上版本执行 `psql -X -v ON_ERROR_STOP=1 -f sql/g1_registered_quality.sql` 安装或更新质量视图。每个运行时角色只获得本域 `registered_quality_summary` 的读取权，快照可见性继承本域 `approved` 视图。`query_quality_summary()` 使用已登记 `QuerySpec` 绑定域、快照和输入指纹。服务端授权目录的 `SnapshotAccess.rule_version` 随 Scope 内部绑定，摘要只有在快照规则版本及质量规则版本 `dd02-r0-v2` 均匹配时可用。异常来源包含关系、原始行位置和来源 ID，供服务端使用。[质量视图](../sql/g1_registered_quality.sql) · [查询入口](../src/dataagentx/quality_query.py)

质量规则覆盖重复业务键、域快照混入、必需时间、孤立和支付前退款及关键产品关联。覆盖校验要求有原始数据、各关系行数一致、订单及退款事实逐行相符。产品类别映射及类别、地区、渠道目录按完整键、来源 ID 和字段值逐行核验，行数相同而字段不同仍触发阻断。产品类别为空可进入 `__unknown__`。合法类别 ID 的展示资料缺失允许保留 ID，展示名为空。[G1-04c 维度质量回归](../reference/regression_checks/G1_04c_category_publication.txt)

`investigate_totals()` 校验 R0 的固定 604800 秒观察期，复用已授权的全域或单地区过滤，并在同一只读事务先读取质量摘要。关键异常返回 `blocked_by_quality`，质量证据缺失或不完整返回 `insufficient_evidence`。质量通过后，用同一总体 SQL 取候选计数及各窗最晚有效支付。成熟期和退款水位须达到该订单观察期的截止时刻，支付水位须覆盖两个窗口末端。任一不足或空窗均返回 `insufficient_evidence`，并保留相应原因。仅 `ready` 时返回两窗 N/U/率及绝对、相对变化，基期率为零时相对变化为空。HTTP 调查在受信调用边界登记工具次数，SQL 按剩余执行期与十秒上限取较小值。[业务准入](../src/dataagentx/business_admission.py) · [受控发布](../src/dataagentx/cohort_investigation.py) · [发布控制回归](../reference/regression_checks/G1_04_postgres_r0_publication.txt)

`investigate_dimension()` 接受 `cohort_by_dimension` 的 `category`、`region`、`channel`，一次执行 Scope 已登记的单个维度。三个分支复用总体的域、快照、地区过滤、支付窗及退款判定，并在同一只读授权事务内先通过 R0 准入和 DQ。类别用完整订单产品键取得 `category_id`，地区和渠道用订单对应 ID 与同域同快照目录匹配。分组身份使用维度和组 ID，展示名缺失时保留合法组 ID。空类别以及未登记的合法地区或渠道归入 `__unknown__`，并通过组行披露其计数。[单维度 SQL](../src/dataagentx/sql_templates.py)

通过窗口内组键唯一及 N/U 分别与总体守恒的校验后，`dimension_rows` 返回分组，`comparison` 返回同口径总体结果。质量阻断或证据不足时分组为空。原有 `investigate_category()`、`CategoryTotal` 与 `category_rows` 继续适用。[分组执行器](../src/dataagentx/cohort_investigation.py) · [真实 PostgreSQL 回归与阶段门盘点](../reference/regression_checks/G1_04c_dimension_publication.txt)

### 聚合结果限额与执行证据

固定总体与分组 SQL 在聚合和排序后应用 `LIMIT 1001`，执行器最多读取 1001 行并至多保留 1000 行。1000 行为完整结果。读到第 1001 行时设置 `truncated=true`，只记录探针和留存行数，调查返回 `insufficient_evidence`，比较及正式组行均不发布。上限以上的精确总行数不在探针中计算。[限额 SQL](../src/dataagentx/sql_templates.py)

受控调查的 `query_evidence` 逐条记录已完成的聚合 SQL，包括 Scope 和快照、水位、模板及指标版本、质量规则与快照绑定、驱动实际执行文的 SHA-256、绑定参数名及规范摘要、PostgreSQL 列名和类型 OID、探针行数和执行耗时。记录只保留 SQL 与参数的摘要。聚合前 DQ 阻断时集合为空。完成总体探针后若成熟期或水位不满足，保留总体执行证据并沿用证据不足状态。调用方可显式保存完整调查，由证据存储层签发证据 ID。HTTP 运行时按任务记账，G2 还将真实调用 ID 与对应查询证据一起归档。[执行证据](../src/dataagentx/query_evidence.py) · [字段映射与验收记录](../reference/regression_checks/G1_04d_query_evidence.txt)

### 单维度退款率贡献分解

[decompose_rate_change](../src/dataagentx/contribution.py) 接收服务端从 `investigate_dimension()` 或 `investigate_category()` 得到的完整 `CohortInvestigation`。入口复核可比性、质量检查、总体和分组查询证据、窗口计数及变化值。分组按维度内的组 ID 配对，保留未知组。用 `Fraction` 对共享组计算组内和结构贡献，单窗组仅计算新增或退出贡献。不可用输入抛出 `ValueError`。

不可变的 `RateDecomposition` 记录方法版本、原始双查询证据、组窗计数与权重、贡献和总体比例差。每次只解释一个维度，精确残差必须为零。该入口依赖受控调用方提供原始查询对象，不能从数字重建授权。G2 的 `analysis.run` 按已授权的总体和单维查询证据 ID 重新读取输入，验证同一质量上游后调用该入口。

### PostgreSQL 证据存储

[EvidenceStore](../src/dataagentx/evidence_store.py) 使用与业务库分开的 `app_state` 和专用 `dax_evidence` 身份。管理员在该库执行[初始化 SQL](../sql/g1_evidence_store.sql)，服务账号只有证据表的读取和追加权限。服务端显式调用 `save()`，将一次完整 ready 调查的质量摘要、总体查询、可选分组查询与相应贡献证据写入同一短事务。写入前按当前授权和冻结 Scope 重建受信查询规格，校验模板版本、参数名及参数摘要，不重新执行查询。[来源绑定与端到端验收](../reference/regression_checks/G1_06_REV.md) 记录了实测结果。受信任务 UUID 首次绑定主体、授权版本和单个冻结 Scope，后续访问沿用该关系。任务服务可预先建立该绑定，调用方负责提供最新授权。

`read()` 重新校验授权，在同一只读快照内检查上游关系、完整性及内容摘要。冻结 EvidenceEnvelope 与服务端的精确分数及执行来源分开保存。内部读回对象含受控明细，不能直接返回给外部。报告接口通过任务绑定读取证据。知识证据还需复核原文和检索回执。TTL 尚未接入。[字段映射与实测记录](../reference/regression_checks/G1_06a_evidence.md)

调查提前停止时，`save()` 仅接受受控调查返回且带有实际质量摘要的对象。质量证据保留阻断原因和来源明细，对外仅投影规则计数、可比性和快照指纹。已执行的查询保留执行记录，公开聚合行为空。完全没有质量摘要时拒绝签发证据。该路径不产生分析、正式比较或贡献断言。[非 ready 归档契约与验收](../reference/regression_checks/G1_07a_archive.md)

### 证据授权解析

[EvidenceResolver.resolve(task_id, evidence_id)](../src/dataagentx/evidence_resolver.py) 默认通过[持久化任务目录](../src/dataagentx/task_directory.py)读取创建事件。服务端每次提供当前读取者，目录复核主体、域和授权版本，从冻结数据重建 Scope，校验当前快照、地区、目录版本和完整口径。证据与任务在同一只读事务中核验，成功只返回 EvidenceEnvelope。跨关系与不存在统一返回 404。显式 task_scope 回调仅供既有独立证据测试兼容，正式装配省略该参数。对受管 HTTP 任务，解析器还检查最新已提交事件为终态且证据 ID 出现在该任务的发布链中。

### 调查数值断言与报告正文

[数值 Claim](../src/dataagentx/claims.py) 以任务、冻结 Scope 和授权证据为输入。总体调查核验质量与总体查询。每个分组维度另取分组查询和分析证据，从完整组窗计数复算精确贡献与残差。验证器重新授权，按固定谓词逐字段比对引用、语义、数值和陈述。任一分量未通过验证都会阻止发布，包括没有逐组展示的分量。

[报告渲染](../src/dataagentx/investigation_report.py) 使用重验后的断言生成结构化正文和 Markdown。比率使用 `Fraction`，展示按百分数或百分点保留两位。新版 HTTP 报告逐维披露残差，以及存在未知组时该组两窗的支付订单数和退款订单数。缺席窗的样本量为零，退款率未定义。

整份报告共享 100 条 Claim。多维报告先核对各维总体一致，再分配空间。大组数下保留未知组，其余组按分量绝对值之和降序排列，同分按 ID 升序。一个组的各分量一起展示或一起归入余项。报告列出总组数、余项组数及余项正负分量合计和净贡献。完整组窗和分量保留在授权证据中。达到第 1001 行探针的查询仍阻断分解。质量、成熟期、水位、空窗或截断引起的证据不足按实际原因给出影响范围和恢复条件。

渲染器只生成正文，由任务服务在提交时保存。HTTP 读取时按受理时的 `report_policy` 重验正文，旧任务按原策略核验。[原始单维示例](../reference/regression_checks/G1_06c_report.md)与[集中修复回归](../reference/regression_checks/G1_08_fixes.md)分别保留。

### 已冻结 Scope 的最小任务生命周期

[TaskLifecycle](../src/dataagentx/task_lifecycle.py) 复用应用库证据绑定。管理员在证据表之后执行[任务事件 SQL](../sql/g1_task_events.sql)。服务端签发任务 UUID，按 validating、running 和唯一终态依次追加版本。终态提交在同一事务中重新检查身份、Scope、证据关系与摘要。完整单维度分析经 Claim 核验及报告渲染后保存 completed 正文。质量阻断或证据不足保存 insufficient_evidence 原因和证据引用，不生成业务结论。任务版本主键约束并发竞争，应用角色无更新或删除权限。[状态迁移与实测范围](../reference/regression_checks/G1_07b_lifecycle.md)

### 任务与报告的公开字段投影

[TaskViews](../src/dataagentx/task_views.py) 的 task 和 report 只接收任务路径 ID。新创建事件保存冻结 Scope 及规则版本，终态提交时签发唯一报告 ID 和首版版本号。读取时从已提交事件投影任务状态及实际记录时间。报告未就绪返回 409，终态正文需与同任务证据复核一致。旧表需重新执行[任务事件 SQL](../sql/g1_task_events.sql)，不会补造旧任务的口径或报告身份。这个兼容入口只投影原有字段。历史事件没有运行账本，HTTP 层只开放新运行时受理的任务。[字段映射与回归](../reference/regression_checks/G1_07c_views.md)


### 调查 HTTP 与运行账本

[HTTP 适配器](../src/dataagentx/investigation_http.py) 将冻结 OpenAPI 的七个操作挂到 FastAPI，保留原有 health 和 items。创建、澄清、取消、任务、事件流、报告与证据都先校验 Bearer，再以当前主体、域、授权版本和冻结口径核查访问。外部目录仅接纳启用的分析者。

[地区核对](../src/dataagentx/runtime_scope.py) 在应用默认过滤前核对问题中的地区 ID、已登记名称、全域表述和结构化过滤。服务端可在当前范围的 `region_labels` 中按地区 ID 登记快照目录的名称。名称歧义、范围冲突及识别到的未解析地区线索要求澄清。明确越权的请求被拒绝。未指定地区时才尝试获授权的登记默认值，并在任务和报告中披露。其他业务条件仍按结构化口径处理。原问题参与请求摘要，事件仅保存规范化业务字段、地区来源及澄清字段名，诊断信息不含令牌、问题原文和连接串。

[受理服务](../src/dataagentx/investigation_tasks.py) 在应用库短事务中处理幂等、容量、澄清与取消。[迁移](../sql/g1_http_runtime.sql) 在原事件表上增加受理登记和运行快照。充分答复在同一事务内冻结口径并进入 `needs_clarification/pending_requeue`。重新持槽时复核授权和冻结口径，直接进入 `running/executing`，保留首次开工时间与累计用量。单进程持有 PostgreSQL 会话锁，调度线程监督到期和撤权，工作线程串行使用一个执行槽。重启后原非终态按 PROCESS_RESTARTED 关闭。

[账本](../src/dataagentx/runtime_accounting.py) 以单调时钟分别累计就绪排队、持槽执行、人工等待，并单列全程耗时。工具预留、发送、结算随事件追加。已发和无法确认是否已发的 CallRecord 与唯一终态同事务落库。默认 G1 路径执行质量、SQL 和确定性贡献分析，模型调用为零。G2 在同一账本登记规划请求、尝试和实际用量状态。

[调度器](../src/dataagentx/investigation_runtime.py) 让取消、到界和[业务查询的非阻塞启动](../src/dataagentx/runtime_postgres.py)共用同一裁决锁。每次调查查询使用独占连接和只读事务，等待业务结果时释放裁决锁。未发预留释放，已发调用保留计数。若驱动已启动且本次写账短暂失败，当前进程按调用 ID 和 Scope 恢复发送记录。取消关闭新调用后通知该连接中断，迟到结果不发布。独立同步查询保留原连接接口。

调度器在读取授权目录前后检查到期，目录临时不可用时仍可结清到期任务。候选报告在只读事务中生成并复核。终态事务重新校验授权、任务版本及证据原文摘要，在末次核验后判定执行期限。取消或其他终态先提交时丢弃候选报告。

[公开投影](../src/dataagentx/runtime_events.py) 从已提交事件恢复 TaskView 和 ReportView。两者共用计时、预算及配置摘要，任务还提供 cancel_requested。总体调查核验质量及总体查询，分组调查逐维核验四项证据。无口径终态仅提供状态摘要，非完成状态不公开正式比较断言。终态报告读取时重验证据关系，SSE 只发送脱敏的已提交事件。[配置与回归记录](../reference/regression_checks/G1_08_http.md)

### G2 有界 Mock 调查

[服务工厂](../src/dataagentx/main.py)的 `create_mock_app()` 向同一个 `InvestigationRuntime` 注入[离线 MockProvider](../src/dataagentx/agent_provider.py)。执行模式由服务端选择，HTTP 请求不能指定模型、工具、SQL 或数据库身份。配置摘要包含适配器版本、估算方法、策略指纹、故障序列摘要和单次输出上限。任务与报告披露模拟模式。

[调查循环](../src/dataagentx/investigation_agent.py)按冻结维度逐一处理。服务端强制执行质量检查和总体查询。地区、类别、渠道分组按同一授权口径处理，模型依据已返回的工具摘要提议下一步。[动作校验](../src/dataagentx/agent_policy.py)先验证冻结的 `AgentAction`，再核对当前步骤、授权、模板、维度和上游引用。仅接受受控分组查询、对称贡献计算和空主张的结束建议。截断时禁止分析，终态和发布由服务端核验。总体、单维、三维正常路径依次需要 2、4、12 次工具和 1、3、7 次模型调用。

分组前释放首个业务连接。再次打开本域只读事务时，核对授权视图中同一获批快照的 ID、输入指纹、规则版本与两类水位。这依赖已批准快照不可变的导入约定。[分段归档](../src/dataagentx/agent_evidence.py)在首次规划前记录已完成的总体查询 ID 和执行摘要。分组返回后才统一签发质量和查询证据。算子按两个已授权查询 ID 读回总体和组窗计数，复核调用来源、完整性及共同的质量上游，使用精确分数计算。写入分析证据时再次核验上游，未绑定到终态报告的中间证据不对外开放。

[模型调度](../src/dataagentx/agent_dispatch.py)将完整模拟请求按 UTF-8 字节数除以 3 向上取整估算输入，每次请求输出上限为 500。累计上限为输入 20000、输出 4000、模型 8 次、工具 12 次。每次启动前重查授权、配置、Scope、撤销与期限，等待响应及退避不持协调锁或数据库事务。暂时超时每个逻辑操作最多重试两次，语义修正全任务最多两次。已证未发才释放，超估继续记账并阻止后续派发。

计量 SQL 和模型请求先持久化派发窗口，再在锁内重查并启动。进程重启后，尚未进入窗口的预留释放。已进入窗口但没有持久化启动回执的调用保留原 ID，分别以 `SQL_DISPATCH_UNKNOWN` 和 `MODEL_DISPATCH_UNKNOWN` 计入次数。窗口起点是时间锚点，零时长表示缺少可确认的持续时间。已确认启动但未结算的调用按 `abandoned` 结清。模型用量不明时继续保留额度。原非终态任务以 `PROCESS_RESTARTED` 关闭，不重放。

模型已返回合法用量而结算事务失败时，工作进程在释放锁前保留计量回执。收尾时按任务、调用及 Scope 版本和哈希，仅补记仍处于 `dispatched` 的同一模型调用，保留超估差异，丢弃未提交的动作。已提交的结算以数据库为准。若进程也在补记前退出，只能按未知用量占额。终态后收到的响应仅向[迟到用量表](../sql/g2_model_audit.sql)追加用量和调用 ID，原报告与账本保持不变。[G2 开发验收](../reference/g2/README.md)

### G3 知识导入、检索与引用

[导入命令](../src/dataagentx/knowledge_import.py)核对 UTF-8 清单和包内 Markdown 或文本文件的原始字节摘要。[知识目录](../sql/g3_knowledge.sql)位于 `app_state`。独立角色 `dax_knowledge_import` 按域经授权函数暂存和签审，默认没有域授权。批次写入在一个事务内完成。同域、文档 ID、版本相同的内容和元数据必须一致。按暂存指纹显式批准或隔离后保留原文、审批人、审批时刻与新指纹。运行时身份 `dax_evidence` 在该目录中只能读已批准视图，受信应用按当前 Scope 的域、知识快照 ID 和指纹选取并[重建清单](../src/dataagentx/knowledge_catalog.py)。

[KnowledgeSnapshot](../src/dataagentx/knowledge.py) 接收受信服务端准备的内存文档，每域每份文档只选一个版本。清单按域和文档 ID 排序，指纹覆盖快照 ID、文档元数据与正文。搜索先用现有 `authorize_scope` 复核主体、授权版本、地区和当前快照，再核对知识快照 ID 与哈希。仅本域、approved 且在 Scope 的 `as_of` 时刻有效的文档参与切片与排名。有效期采用左闭右开区间，结束时间可空。

切片沿用冻结配置，每片最多 800 个原文字符，相邻片重叠 100 个字符。仅分词时应用 NFKC 与大小写折叠，连续中文按二元组、英文数字按词处理。BM25 按片段统计词频与文档频率，同分按文档 ID 和起始位置排序。返回最多 5 条候选，含来源、片段 ID、原文及从 0 起算的半开字符区间。无匹配时返回空元组。[离线验证](../tests/test_g3_knowledge.py)

仅服务端已[登记必要规则](../src/dataagentx/knowledge_policy.py)的范围启用 `knowledge.search`。检索词、数量上限和必要片段随配置冻结，模型只能提议当步允许的参数。模型看不到原文或必要片段清单。确定性调查与 Mock 调查均在准入通过后按维度串行处理，后续维度引用最初质量和总体证据，逐维在新业务事务重验授权和快照。若后续分组截断，仅公开原质量和该次截断查询的证据，排除已完成维度的业务数值。全部维度成功后执行一次检索。总体、单维、三维正常路径分别发送 3、5、9 次工具，Mock 各需 2、4、8 次规划请求。未登记知识的范围保持 G1/G2 流程。

检索及最终核验使用[可取消的应用库只读会话](../src/dataagentx/runtime_postgres.py)，片段排名期间释放数据库连接。命中写入[知识证据](../src/dataagentx/knowledge_evidence.py)，关联任务、Scope、调用、快照、策略和片段位置。必要片段不齐时以 `insufficient_evidence` 结束。模型和文档均不能更改指标公式或授权。报告在 100 条 Claim 内为必要片段留位，以 `knowledge_rule` 逐字引用，Markdown 使用缩进代码块。仅终态选中的引用可由 HTTP 读取，读回时复核当前授权、证据哈希、原文和检索回执。[联测](../tests/test_g3_investigation.py)

### G3 运行级计量

服务端可以为 `InvestigationRuntime` 绑定 [ProviderRun](../src/dataagentx/provider_run.py)，将运行 UUID、模型身份、估算方法、输出能力、取消策略、带日期单价和次数及费用上限计入配置摘要。相同运行禁止换价或提高上限。单进程内，每次规划预留与整轮准入共用调度锁和事件事务。按各任务最后一个事件的调用列表对账，已证未发释放，已发未知按输入估算和请求输出上限预留。迟到用量仅用于后续准入。已知计量可按登记策略保留预估差额。费用按有理数计算，明细保留用量状态和估算金额。当前仅有[合成价格和 Mock 验证](../tests/test_g3_provider_run.py)，未装配真实模型适配器。

### G3-04a～04c 开发中转

隔离实验通过 [LunaRelay](../reference/g3/luna/adapter.py) 实现规划接口，显式标记为 `mock`。应用仅向内存 HTTP 传输提交请求，受信中转程序在调度锁外收发文件。调用 ID 和请求摘要均须匹配，工具决定仍经原授权入口校验。多维实验在计算请求摘要前为[已执行分组标明维度](../reference/g3/luna/receipts.py)。没有新增公开端点或自动调用子代理的后台进程。

中转记录按未知用量预留。调用耗时含本地等待，取消终止本地接收。运行时不会从中转文件推断供应商费用或远端取消结果。[原答及重放记录](../reference/g3/luna/README.md)区分子代理决策、故障注入与隔离库重放。原答中出现的旧标识只在测试代码中按对应回执替换，新任务使用本次数据库签发的证据重新核验。
