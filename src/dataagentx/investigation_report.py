"""已授权总体或单维度调查的确定性报告正文，不签发任务终态。"""

from .claims import verify_claims
from .evidence_resolver import EvidenceResolver
from .quality_query import ISSUE_REASONS
from .scope import ScopeSpec

REPORT_POLICY = "verified-group-summary-v2"

_CLARIFICATIONS = {
    "requested_scope_id": "数据范围",
    "metric_id": "指标",
    "metric_version": "指标版本",
    "windows": "支付窗口",
    "horizon_seconds": "观察期",
    "as_of": "观察截止时间",
    "business_timezone": "业务时区",
    "dimensions": "分组维度",
    "filters": "地区过滤",
}


_ISSUE_REPAIRS = {
    "DUPLICATE_ORDER_KEY": "按同域、同快照订单业务键核对原始来源，核实并修正重复订单。",
    "DUPLICATE_REFUND_KEY": "核对退款事件业务键和来源，区分重复事件与同一订单的多次真实退款。",
    "DUPLICATE_DIMENSION_KEY": "修正维度目录中重复的业务键，复验联接前后的订单集合与计数。",
    "DIMENSION_FACT_MISMATCH": "逐条核对原始维度和规范化目录的 ID、映射与展示名。",
    "INVALID_DIMENSION_VALUE": "校正原始维度映射，按登记规则保留合法未知组。",
    "MISSING_PRODUCT_JOIN": "补齐同域、同快照的产品关联，核对每笔订单只有一个有效映射。",
    "ORPHAN_REFUND": "核实退款关联的订单及来源，补齐同域、同快照的订单关联。",
    "REFUND_BEFORE_PAYMENT": "核对支付与退款的原始时刻和时区，修正异常先后关系。",
    "INVALID_REFUND_AT": "补齐或修正必需的退款时间。",
    "INVALID_PAID_AT": "补齐或修正必需的支付时间。",
    "SCOPE_MISMATCH": "核实各来源所属的域与快照，重新装载匹配的数据。",
    "MISSING_SOURCE_ID": "为缺失来源的记录补齐可核验的原始来源标识。",
    "MISSING_BUSINESS_KEY": "核实并补齐缺失的业务键。",
    "INVALID_PAYMENT_FLAG": "按指标目录修正支付有效性标记。",
    "MISSING_REFUND_STATUS": "从原始来源补齐退款状态后重新判定是否成功。",
}
_RECOVERY = {
    **{ISSUE_REASONS[code]: text for code, text in _ISSUE_REPAIRS.items()},
    "支付水位不足": "补齐支付数据，确认支付水位覆盖两个支付窗口的结束时刻。",
    "退款水位不足": "补齐退款数据，确认退款水位已覆盖两窗最晚有效支付时刻加完整观察期。",
    "观察期未成熟": "等待两窗最晚有效支付满观察期，确认新的观察截止时刻和退款水位均已覆盖。",
    "支付窗口无有效样本": "核对支付有效性与过滤条件，选取两窗均有有效支付的可比时间范围。",
    "分组结果超出查询行数上限": "确认可缩小的授权范围或选择组数较少的维度，重新取得完整分组。",
    "缺少完整质量证据": "补齐匹配授权快照及规则版本的完整质量证据。",
    "QUALITY_EVIDENCE_MISSING": "补齐匹配授权快照及规则版本的完整质量证据。",
    "KNOWLEDGE_UNAVAILABLE": "请核实知识快照审批状态、版本指纹及当前授权，再重新调查。",
    "KNOWLEDGE_INCOMPLETE": "请核对必要规则的文档版本、适用时间和检索范围，补齐证据后重新调查。",
    "USER_CANCELLED": "如需继续调查，请确认原请求的范围后重新发起。",
    "CLARIFICATION_EXPIRED": "重新发起调查，并在澄清时限内确认缺失或冲突的口径。",
    "QUEUE_WAIT_TIMEOUT": "待执行槽可用后重新发起调查。",
    "ACTIVE_DEADLINE_EXCEEDED": "执行超时，请确认能否减少维度或缩小范围后再试。",
    "CALL_BUDGET_EXCEEDED": "调用额度已耗尽，请核对额度并减少分析维度后再试。",
    "RUN_CALL_LIMIT": "本轮模型请求额度已用完，请先复核本轮调用记录。",
    "RUN_COST_LIMIT": "下一次模型请求将超出本轮费用预算，请先复核用量和预留。",
    "ESTIMATE_EXCEEDED": "本轮出现超过估算的用量，请先核对计量记录与估算方法。",
    "OUTPUT_CAP_UNSUPPORTED": "请核对本轮模型支持的单次输出上限。",
    "ACTION_DENIED": "规划动作或引用未获授权，请核实登记工具与调查范围。",
    "INCOMPLETE_PLAN": "调查尚缺必需证据，请核对规划配置后重新调查。",
    "NO_PROGRESS": "重复动作未补充必需证据，请核对规划策略。",
    "MODEL_INVALID_RESPONSE": "请核对规划响应与冻结动作契约。",
    "MODEL_TIMEOUT": "规划请求超时，请核对服务状态和调用记录。",
    "MODEL_NOT_SENT": "规划请求未发出，请检查适配器配置。",
    "MODEL_DISPATCH_UNKNOWN": "规划请求的发送状态不明，请先核对调用和用量。",
    "MODEL_ERROR": "规划服务异常，请核对适配器与用量记录。",
    "PROCESS_RESTARTED": "服务已重启，确认运行环境恢复后重新发起调查。",
    "DB_TIMEOUT": "数据库操作超时，请确认数据服务恢复后再试。",
    "DEPENDENCY_UNAVAILABLE": "依赖服务暂不可用，请确认服务及授权目录恢复后再试。",
    "AUTH_REVOKED": "请核实当前访问授权后重新发起调查。",
    "EXECUTION_FAILED": "请依据任务标识核查执行故障，排除故障后再试。",
}


def _code(value):
    if not value.isprintable() or "`" in value:
        raise ValueError("标识包含不安全的展示字符")
    return f"`{value}`"


def scope_notes(state, scope):
    notes = []
    if state.get("region_source") == "default":
        region = f"地区 ID 为 {_code(scope.region_ids[0])}" if scope.region_ids else "覆盖全部授权地区"
        notes.append(f"本次采用服务端登记的默认范围，{region}。")
    fields = state.get("clarified_fields")
    if fields:
        notes.append("本次已通过澄清确认" + "、".join(_CLARIFICATIONS[key] for key in fields) + "。")
    return notes


def stopped_report(state, scope, body):
    """只投影已复核的不足原因与受控建议，不带候选数值或原始数据。"""
    if scope is None:
        summary = "尚未建立调查口径，未执行质量核验。"
        impact = "调查范围未冻结，无法发布任何业务结论。"
    else:
        region = _code(scope.region_ids[0]) if scope.region_ids else "全部授权地区"
        impact = (
            f"授权域 {_code(scope.domain_id)}、{region}、快照 {_code(scope.snapshot_id)} "
            "的两窗退款率比较与分组贡献均未发布。"
        )
        summary = "、".join(body["reasons"]) if state["chains"] else "没有可用于发布的完整质量证据。"
        if body.get("empty_windows"):
            windows = "、".join(("基期", "当前期")[i] for i in body["empty_windows"])
            summary += f"。无有效支付的窗口为{windows}。"

    knowledge_missing = state["reason_code"] in ("KNOWLEDGE_UNAVAILABLE", "KNOWLEDGE_INCOMPLETE")
    if knowledge_missing:
        summary = "缺少可核验的必要业务规则，未发布调查结论。"
    remedies = [_RECOVERY.get(item, "请核对登记的调查口径与数据完整性。") for item in body["reasons"]]
    if state["status"] == "insufficient_evidence" and not knowledge_missing:
        remedies.append(
            "如需修改数据，保留原快照并创建、审批修复快照。按新授权口径重新执行完整质量检查，"
            "全部准入条件满足后再比较。"
        )
    lines = [
        "# 调查终止",
        "",
        f"状态 {state['status']}，原因 {state['reason_code']}。",
        "",
        "## 影响范围",
        "",
        impact,
        "",
        summary,
        "",
        "## 恢复条件",
        "",
        *(f"- {text}" for text in remedies),
    ]
    if body["evidence_refs"]:
        lines.extend(["", "## 证据索引", ""])
        labels = ("质量检查", "分组查询") if body.get("reused_quality") else ("质量检查", "总体查询", "分组查询")
        for i, key in enumerate(body["evidence_refs"]):
            lines.append(f"- {labels[i]} {_code(key)}")
    return {
        "quality_summary": summary,
        "limitations": [impact, *remedies],
        "markdown": "\n".join(lines) + "\n",
    }


def render_report(
    claims,
    resolver: EvidenceResolver,
    *,
    task_id: str,
    analysis_id: str,
    scope: ScopeSpec,
    claim_limit: int | None = None,
    _legacy: bool = False,
) -> dict:
    """服务端提供任务及冻结 Scope。重新授权并复算后，JSON 与 Markdown 共用一组断言。"""
    verified = verify_claims(
        claims,
        resolver,
        task_id=task_id,
        analysis_id=analysis_id,
        scope=scope,
        claim_limit=claim_limit,
        _legacy=_legacy,
    )
    refs = list(dict.fromkeys(key for claim in verified for key in claim["evidence_ids"]))
    codes = dict(zip(refs, ("Q", "T", "G", "A")[: len(refs)], strict=True))
    region = _code(scope.region_ids[0]) if scope.region_ids else "全部授权地区"
    dimension = verified[-1]["dimension_id"]
    formula = verified[-1]["formula_version"]
    quality = "成熟期与支付、退款水位满足要求，质量检查通过，双窗可比。"
    limitations = [
        "贡献只解释本次样本的算术变化，不能据此推断因果关系。不同维度的贡献不能相加。",
        "各项按精确分数计算后独立舍入，展示值之和可能与总体变化略有差异。",
    ]
    if any(c["support_rule"] == "omitted_group_count" for c in verified):
        limitations.append(
            f"{dimension} 维度优先保留未知组，其他组按各分量绝对值之和降序展开，同分按组 ID 升序。"
            "其余组计入余项，正、负分量合计用于说明抵消情况。核算时只加一次余项净贡献。"
            "完整组窗及分量见本维度的分组查询与贡献分析证据。"
        )
    lines = [
        "# 退款率调查",
        "",
        f"两窗退款率如何变化？按 {_code(dimension)} 分组，各项对变化的贡献是多少？"
        if dimension
        else "两窗退款率如何变化？",
        "",
        "## 总体结果",
        "",
    ]
    for claim in verified:
        if claim["dimension_id"] is not None:
            continue
        lines.append(f"- {claim['statement']} 〔Q、T〕")
    if dimension:
        lines.extend(
            [
                "",
                "## 分组贡献",
                "",
                f"对称分解公式 {_code(formula)}。正值表示推高总体退款率，负值表示拉低。",
                "",
            ]
        )
        detail = [c for c in verified if c["kind"] == "fact" and c["dimension_id"] == dimension]
        if detail:
            lines.extend(f"- {item['statement']} 〔Q、T、G、A〕" for item in detail)
            lines.append("")
        elif not _legacy:
            # 兼容小样本接口。仅当全量分量、总变化与分析证据的零残差均精确匹配时可达。
            lines.extend(["- 全量贡献与总体变化相等，未解释残差为零。〔Q、T、G、A〕", ""])
    for claim in verified:
        if claim["kind"] == "contribution":
            group = _code(claim["group_id"])
            if claim["group_label"]:
                group = f"{_code(claim['group_label'])}（{group}）"
            lines.append(f"- {group} · {claim['statement']} 〔Q、T、G、A〕")
    lines.extend(
        [
            "",
            "## 调查范围与质量",
            "",
            f"- 授权域 {_code(scope.domain_id)}，地区 {region}",
            f"- 指标 {_code(scope.metric_id)}，版本 {_code(scope.metric_version)}",
            *(
                f"- {name}支付窗 [{window.start}, {window.end})"
                for name, window in zip(("基期", "当前期"), scope.windows, strict=True)
            ),
            f"- 时间以 UTC 表示，业务时区 {_code(scope.business_timezone)}，观察期 {scope.horizon_seconds} 秒",
            f"- 观察截止 {scope.as_of}，支付水位 {scope.payments_through}，退款水位 {scope.refunds_through}",
            f"- 快照 {_code(scope.snapshot_id)}，{quality}〔Q〕",
            "",
            "## 分析局限与下一步",
            "",
            *(f"- {item}" for item in limitations),
            "- 尚未检验订单构成变化的业务原因。可在相同口径下核对各组订单明细和退款原因。",
            "",
            "## 证据索引",
            "",
            f"任务 {_code(task_id)}，Scope {_code(scope.scope_hash)}。",
            "",
        ]
    )
    for key, name in zip(refs, ("质量", "总体查询", "分组查询", "贡献分析")[: len(refs)], strict=True):
        lines.append(f"- {codes[key]} · {name} {_code(key)}")
    markdown = "\n".join(lines) + "\n"
    if len(markdown) > 200000:
        raise ValueError("报告超出长度上限")
    return {
        "task_id": task_id,
        "scope_hash": scope.scope_hash,
        "claims": verified,
        "evidence_refs": refs,
        "quality_summary": quality,
        "limitations": limitations,
        "markdown": markdown,
    }
