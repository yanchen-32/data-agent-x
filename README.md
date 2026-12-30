# DataAgentX

Evidence-Grounded Business Data Investigation Agent：面向成熟历史退款队列的证据调查项目。

公开分支在 DAX-RB-1.2.1 设计基线上提供七个调查 HTTP 操作，支持结构化退款调查、澄清、取消、事件订阅、报告与证据读取。原有健康检查和内存 items 示例仍可独立启动。默认服务不调用外部模型 API。确定性调查链路已通过 [G1 集中修复与工程复验](reference/regression_checks/G1_08_fixes.md)，R0 正式验收仍在进行。

默认入口沿用 G1 确定性调查。服务端也可显式启用 [G2 有界 Mock 调查](reference/g2/README.md)，使用离线规划器和真实 PostgreSQL。24 个预登记的开发场景均符合预期，其中 8 个发布完整调查结果。两项计账缺陷已修复，[G2 工程复验通过](reference/g2/repair/README.md)。

[G3](docs/G3_PLAN.md) 已接通受信知识导入、审批、检索、证据读取和报告引用。仅在服务端为调查范围登记必要规则时启用。确定性调查和 Mock 调查共用同一套授权、检索和核验逻辑。见[启用说明与回归证据](reference/g3/README.md)。

[G3-04a～04c 开发联调](reference/g3/luna/README.md)使用 GPT-6 Luna 子代理决策、内存模拟 HTTP 和真实 PostgreSQL。12 项单步首答中 10 项符合预期，另完成双维度调查、错误恢复和截断阻断三条链路。默认服务未连接外部模型 API，费用控制仅用合成价格验证。正式评测与 R0 发布仍待验收。

2026-12-30 公开副本复验通过 1060 项，0 失败、0 错误、0 跳过，包含 43 项 Luna 回归和 20 项 G1、G2 阶段门测试。开发记录中的 1065 项另含 5 项未随公开分支交付的个人练习。复验使用临时 PostgreSQL 16.2 实例、原初始化脚本和[全量测试范围](reference/g3/luna/review.json)，测试结束后 M02 两域仍为 staged。

设计与实现范围见[当前工程基线](docs/engineering/BASELINE.md)、[项目章程](docs/PROJECT_CHARTER.md)、[里程碑](docs/ROADMAP.md)和[实际架构](docs/ARCHITECTURE.md)。

使用 Python 3.10 及以上版本，在项目根目录安装并运行。

```bash
python -m venv .venv
python -m pip install -e ".[dev]" -r requirements-investigations.txt
python -m pytest
dataagentx
```

启用调查请先按[运行配置与验收说明](reference/regression_checks/G1_08_http.md)迁移 PostgreSQL 应用库，并通过 `DAX_AUTH_FILE` 指向仓库外的授权目录。未配置目录时，调查接口拒绝匿名请求。

先激活所创建的虚拟环境再执行安装命令。启动默认127.0.0.1:8000，可通过DATAAGENTX_HOST与DATAAGENTX_PORT覆盖；端口须为1至65535的整数。基础接口为GET /health、POST /items、GET /items/{item_id}。

使用本地测试镜像可运行 `python -B scripts/run_g2_postgres.py`，自动建立并清理隔离测试库。开发联调的原答复核命令见 [Luna 验收记录](reference/g3/luna/README.md#复核和再次运行)。

安装调查依赖后，可单独核对设计契约。

```bash
python "docs/engineering/05_原型验证与实现/DataAgentX_v1.2.1契约边界核对.py" --root .
```

公开冻结基础API的22项现有测试全部通过，并已确认导入本快照源码，见[基础API核对](verification/基础API核对.json)。本次设计核对固定125项全部通过，详见[结果](verification/契约与独立参考核对.json)和[维护记录](verification/公开维护核对.json)。内部旧独立包116项与完整归档125项均通过，旧记录保留；新脚本的17份固定文档清单使结果不再受归档数量影响。以上属于静态契约及独立语义参考核对，不能替代应用集成验收。

## 订单字段校验

公开分支新增独立函数 `validate_order(data)` 和不可变对象 `OrderRecord`，详见[代码](src/dataagentx/order_validation.py)与[测试](tests/test_order_validation.py)。输入为单行 Python 字段映射：七个来源/域/快照/订单/维度 ID 必须是非空字符串，`paid_at` 必须是带时区的 `datetime`，`is_payment_valid` 必须是布尔值。缺失、额外及非法字段抛出 `ValueError`；时间统一转 UTC，输入不被修改，False 和 `__unknown__` 保留。

域与快照 ID 最长 256 字符，沿用有效 `ScopeSpec` 的共享标识约束；有效 Schema 尚未定义订单行。支付时间必须有实际时区偏移，UTC 转换溢出以 `ValueError` 报告。`is_payment_valid` 只接受布尔值，整数 0/1 不作隐式转换。

本函数不校验批次唯一性、域权限、维度关联、退款关系、成熟期或水位，尚未接入调查 API。此前 49 项测试结果保留在[订单校验历史核对](verification/订单校验核对.json)。本次订单校验 38 项、Fixture 完整性 3 项、原有基础功能 22 项，全量共 63 项通过，见[本轮核对记录](verification/订单边界与Fixture核对_2026-10-13.json)。开发目录的 Provider 及其 5 项测试未纳入本分支。

## 首批业务边界 Fixture

- [成熟与水位](tests/fixtures/order_boundaries/01_maturity_watermark.json)：成熟恰到界但退款水位差 1 微秒时阻断；包含水位等号通过与 as_of 提前 1 微秒未成熟两个控制变体。
- [UTC 时间边界](tests/fixtures/order_boundaries/02_utc_boundaries.json)：半开支付窗口和闭合退款观察期；两窗各 N=2/U=1、率为 0.5，同单多笔成功退款只计一次。
- [重复订单](tests/fixtures/order_boundaries/03_duplicate_orders.json)：同域/快照业务键重复时阻断，保留两条来源行，不默默去重。

每份包含输入、静态预期、业务规则和计算依据。[人工 Oracle 推导记录](tests/fixtures/order_boundaries/ORACLE.md)按逐行列举与算术推导填写，预期独立于待测代码，尚待用户独立人工复核。[Fixture 测试](tests/test_boundary_fixtures.py)只检查样例完整性和静态预期算术，不代表业务计算器或批次 DQ 已实现。当前仅 3 个主样例和 2 个变体，不能据此标记完整调查原型里程碑通过。

## 独立参考计算与逐单复算

[参考函数](reference/cohort.py)只使用标准库，位于生产包外，不导入 `dataagentx`、不读取 `expected`。它计算固定合成输入的支付窗口、成熟/水位、成功退款订单数和精确 `Fraction` 率；前提不足时阻断。完整目录和使用方式见[参考说明](reference/README.md)。

[2026-10-14逐单复算](reference/manual_checks/2026-10-14.md)和[静态数值记录](reference/manual_checks/2026-10-14.json)先于参考函数保存，再与原预期对照，两个主样例语义差异为0。记录明确说明此前已读过预期，不能称为首次盲审，用户独立人工复核仍未完成；`Fraction(1,2)` 与文本 `0.5` 按精确值比较。

2026-10-15 公开分支当轮全量69项测试通过：基础功能22项、订单字段校验38项、Fixture完整性3项、参考计算6项，见[本轮公开核对](verification/独立参考计算核对_2026-10-15.json)。复算记录中的74项是先前开发目录的全量结果，包含未进入公开分支的Provider测试5项；二者测试范围不同。原Fixture和Oracle未改写，当时的生产调查、数据库与权限等尚未验收。

早期公开快照的文件清单见[RELEASE_MANIFEST](RELEASE_MANIFEST.json)。标签 `dax-public-v1.2.1` 保留独立根提交的设计及基础 API 快照，分支 `release/public-v1.2.1` 在该公开历史上继续开发。
