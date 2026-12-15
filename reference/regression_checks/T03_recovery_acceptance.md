# T03 修复快照与恢复验收

2026-12-15。基线 e8fea57bfdae0d08f445983658b1f40bd2fc219d，测试和观测提交 c6191053916a472f05350555101358a38c8823ca。依据 DD02 §1–2、DD06 §4、SRS §4.4。接续[首批质量验收](T03_quality_acceptance.md)，范围限于隔离 PostgreSQL 的开发调查入口。

## 逐例结果

[修复矩阵](../t03/recovery_matrix.csv) 在执行前登记。[观测](../t03/recovery_observations.json) 中 totals 按基期、当前期排列，每项依次为 N、U、精确退款率。groups 在这三项前列出窗编号、维度、组 ID 和展示名。

|恢复案例|异常快照 S1|修复快照 S2|基期 N、U、率|当前期 N、U、率|
|---|---|---|---|---|
|R01 / Q01|D-B 两个原始来源|核实除来源 ID 外完全相同，仅副本移除 d-row-2，恢复比较|1、0、0%|1、1、100%|
|R02 / Q02|J10-C2 缺产品关联|补入 product_missing，保留该订单和退款，恢复类别分组|2、1、50%|2、1、50%|
|R03 / Q21|退款水位差 1 微秒|按 A3-01-EQUAL 确认补齐区间无事件，水位恰达成熟时刻|1、0、0%|1、0、0%|
|R04 / Q22|观察期未成熟且退款水位不足|仅推进退款水位，仍因观察期未成熟返回 insufficient_evidence|不发布|不发布|

R02 在合成副本指定已登记的 category_a，原始缺失产品没有可推断的类别真值。R03 未虚构退款。R04 的 as_of 保持 2026-09-14T23:59:59.999999Z，退款水位补至 2026-09-15T00:00:00Z。两项水位均达标，当前窗仍差 1 微秒。只执行质量摘要和总体候选 SQL，未执行分组 SQL，比较和分组为空。

## 验证方式与边界

- 从原矩阵重放 Q01、Q02、Q21、Q22，使用新生成的测试 ID。S1 的问题来源或不足原因与冻结预期核对。只读回 S1，修复基于其原始输入深拷贝。两次核对 S1 元数据、raw 输入及全部规范化表的联合摘要。首批观测和 G0 Fixture 保持原样。
- 在临时目录生成 S2 装载包，审批前从数据库重新构造输入并核对 SHA-256 和 Oracle 绑定。运行角色查看 staged 为零行。测试管理员限定同域、ID、指纹和 staged 状态更新恰好一行，运行角色可见批准后的指纹。新授权上下文拒绝旧 Scope，返回 403。新旧 Scope 业务载荷分别重算哈希。
- 每个快照各自通过 dax_runtime_a 真实连接，先执行 registered_quality_summary，核对实际 SQL 指纹、规则版本、Scope、快照和质量依赖。S2 四例摘要均完整且无问题。独立参考 reference/category_cohort.py 和 reference/cohort.py 从修复输入计算，不读取生产查询结果。逐窗与实际总体和类别对照，R03 再核对冻结变体。
- 测试库清理前验证 S1 保留，持久归档为合成观测。测试管理员的审批只覆盖隔离库状态转换。生产审批服务、持久化 task/call 与报告终态、正式样本审核封存仍待验收。正式 T03 保持开放。

## 实测命令和退出码

CPython 3.10.12、pytest 9.1.1、PostgreSQL 16.15、psycopg2 2.9.2。每轮使用独立临时库 dax_g1_probe_db，按首批记录装载 M02、域授权、历史角色收尾、质量视图两次及 tests/fixtures/g1_04_cohort_totals.sql。临时凭据不入库。以下命令使用项目虚拟环境，PYTHONPATH 包含 src 和驱动目录。

```bash
export DAX_G104_TEST=1 DAX_G104_R0_TEST=1
python -B scripts/load_m02_business.py
DAX_T03_RECOVERY_OUTPUT=reference/t03/recovery_observations.json python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_t03_recovery.py -k recovery_chain
python -B -m pytest -q --tb=short -o addopts= -p no:cacheprovider tests/test_t03_recovery.py tests/test_t03_quality.py tests/test_g1_postgres_publication.py tests/test_g1_postgres_totals.py
python -B scripts/load_m02_business.py --verify-only
python -I -B reference/regression_checks/check_g0_development_manifest.py
```

首次生成命令使用独占创建，复跑请省略输出变量或指定未使用的文件名。

1. 首轮恢复专项退出码 1，3 通过、1 失败、1 未选。R04 已正确阻断，测试误用仅支持已发布比较的 assert_dimension_oracle，访问空 comparison.baseline 引发 AttributeError。未写入不完整归档。修正测试，按独立预期区分可发布与阻断断言，未改生产代码。
2. 修正后恢复专项退出码 0，4 通过、1 未选，0.53 秒，生成四条观测。未选项为离线归档核对。
3. 新库综合回归退出码 0，88 通过，11.78 秒，无失败或跳过。恢复 5 项，原 T03 质量 27 项（25 例加矩阵与归档检查），G1 调查 46 项、总体查询 10 项。四条恢复链已包含，不重复累计。
4. 装载与复验退出码 0，M02-A/B 仍为 staged，分别 11/14 条。G0 退出码 0，89 文件、11 主例、65 控制变体、1 衍生 Oracle。独立提交目录复核 G0 及恢复归档均通过。

## 文件 SHA-256

```text
860b181d88cf7f827ecbbb24d05fa45fbb6140dd59652da2822a947979f7bcfd  reference/t03/matrix.csv
40d27659f3810eb8d3983d9aa536ddf46e8765ffac259bdf6115859a7883f043  reference/t03/observations.json
3fdad0171f7b4ae603f67af809b15e060923ccf4f1df02377c0e7722d5d538d0  reference/t03/recovery_matrix.csv
31ed81ac4729a90a365f9ce7e117dc128bff25d4d958d2874f0dbce64412d3e1  reference/t03/recovery_observations.json
953b2f5190bdb8c9183d9c746874e00fdca14328522b684819beaa14e470dc68  tests/test_t03_recovery.py
7645e8aca835f6df95db058ef0ba81bd6bcdd26e489da387158824883607f511  tests/test_g1_postgres_publication.py
596bbce438326ad3f4f537c20a78b80190a36efde4cd97983eff8417e84cb1b3  reference/cohort.py
53507d6ba6671e7ca7ca6cd4f955fa345b53be73bf98edf5fd638d5206f2b216  reference/category_cohort.py
5c54c60fa841fa9b093bb23b1ab9b37f54f4f2ad5a3507c996429c345e2531be  sql/g1_registered_quality.sql
```
