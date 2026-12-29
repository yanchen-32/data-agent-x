"""已授权总体或单维度调查的确定性报告正文，不签发任务终态。"""

from .claims import verify_claims
from .evidence_resolver import EvidenceResolver
from .scope import ScopeSpec


def _code(value):
    if not value.isprintable() or "`" in value:
        raise ValueError("标识包含不安全的展示字符")
    return f"`{value}`"


def render_report(claims, resolver: EvidenceResolver, *, task_id: str, analysis_id: str, scope: ScopeSpec) -> dict:
    """服务端提供任务及冻结 Scope。重新授权并复算后，JSON 与 Markdown 共用一组断言。"""
    verified = verify_claims(claims, resolver, task_id=task_id, analysis_id=analysis_id, scope=scope)
    refs = list(dict.fromkeys(key for claim in verified for key in claim["evidence_ids"]))
    codes = dict(zip(refs, ("Q", "T", "G", "A")[:len(refs)], strict=True))
    region = _code(scope.region_ids[0]) if scope.region_ids else "全部授权地区"
    dimension = verified[-1]["dimension_id"]
    formula = verified[-1]["formula_version"]
    quality = "成熟期与支付、退款水位满足要求，质量检查通过，双窗可比。"
    limitations = [
        "贡献只解释本次样本的算术变化，不能据此推断因果关系。不同维度的贡献不能相加。",
        "各项按精确分数计算后独立舍入，展示值之和可能与总体变化略有差异。",
    ]
    lines = [
        "# 退款率调查", "",
        f"两窗退款率如何变化？按 {_code(dimension)} 分组，各项对变化的贡献是多少？" if dimension else "两窗退款率如何变化？", "",
        "## 总体结果", "",
    ]
    for claim in verified:
        if claim["kind"] == "contribution":
            continue
        lines.append(f'- {claim["statement"]} 〔Q、T〕')
    if dimension:
        lines.extend(["", "## 分组贡献", "", f"对称分解公式 {_code(formula)}。正值表示推高总体退款率，负值表示拉低。", ""])
    for claim in verified:
        if claim["kind"] == "contribution":
            group = _code(claim["group_id"])
            if claim["group_label"]:
                group = f'{_code(claim["group_label"])}（{group}）'
            lines.append(f'- {group} · {claim["statement"]} 〔Q、T、G、A〕')
    lines.extend([
        "", "## 调查范围与质量", "",
        f"- 授权域 {_code(scope.domain_id)}，地区 {region}",
        f"- 指标 {_code(scope.metric_id)}，版本 {_code(scope.metric_version)}",
        *(f"- {name}支付窗 [{window.start}, {window.end})" for name, window in
          zip(("基期", "当前期"), scope.windows, strict=True)),
        f"- 时间以 UTC 表示，业务时区 {_code(scope.business_timezone)}，观察期 {scope.horizon_seconds} 秒",
        f"- 观察截止 {scope.as_of}，支付水位 {scope.payments_through}，退款水位 {scope.refunds_through}",
        f"- 快照 {_code(scope.snapshot_id)}，{quality}〔Q〕",
        "", "## 分析局限与下一步", "", *(f"- {item}" for item in limitations),
        "- 尚未检验订单构成变化的业务原因。可在相同口径下核对各组订单明细和退款原因。",
        "", "## 证据索引", "", f"任务 {_code(task_id)}，Scope {_code(scope.scope_hash)}。", "",
    ])
    for key, name in zip(refs, ("质量", "总体查询", "分组查询", "贡献分析")[:len(refs)], strict=True):
        lines.append(f"- {codes[key]} · {name} {_code(key)}")
    markdown = "\n".join(lines) + "\n"
    if len(markdown) > 200000:
        raise ValueError("报告超出长度上限")
    return dict(task_id=task_id, scope_hash=scope.scope_hash, claims=verified, evidence_refs=refs,
                quality_summary=quality, limitations=limitations, markdown=markdown)
