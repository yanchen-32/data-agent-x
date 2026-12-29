"""总体或单维调查的固定数值断言。校验时重新解析授权证据。"""

from fractions import Fraction
from uuid import UUID, uuid5

from .cohort_investigation import DimensionTotal, _check_counts, _checked_dimension_rows
from .contribution import GroupWindow, _group
from .evidence_resolver import EvidenceResolver
from .evidence_store import canonical, decimal_text
from .postgres_query import CohortTotal
from .quality_query import QUALITY_PROFILE_VERSION
from .scope import ScopeSpec


def _require(condition):
    if not condition:
        raise ValueError("证据不完整或与调查口径不一致")


def _chain(resolver: EvidenceResolver, task_id: str, analysis_id: str, scope: ScopeSpec):
    def read(key, kind):
        status, env = resolver.resolve(task_id, key)
        if status != 200:
            raise ValueError("无法取得授权证据")
        _require(env["kind"] == kind and env["complete"] is True and env["evidence_id"] == key
                 and env["task_id"] == task_id and env["domain_id"] == scope.domain_id
                 and env["scope_hash"] == scope.scope_hash and env["scope_version"] == scope.scope_version)
        return env

    if scope.dimensions:
        analysis = read(analysis_id, "analysis")
        total_id, group_id = analysis["upstream_ids"]
        total, groups = read(total_id, "query"), read(group_id, "query")
    else:
        analysis = groups = None
        total = read(analysis_id, "query")
    quality_id, = total["upstream_ids"]
    quality = read(quality_id, "quality")
    _require((not groups or groups["upstream_ids"] == [quality_id]) and quality["source"]["source_id"] == scope.snapshot_id
             and quality["source"]["version"] == QUALITY_PROFILE_VERSION
             and quality["payload"] == dict(issues=[], comparable=True, checked_snapshot_hash=scope.snapshot_hash))
    for env, template in ((total, "cohort_totals"), (groups, "cohort_by_dimension")):
        if env is None:
            continue
        _require(env["payload"]["template_id"] == template and env["payload"]["truncated"] is False)
    return quality_id, total, groups, analysis


def _counts(row):
    return row["window_index"], row["paid_orders"], row["refunded_orders"]


def _verified_terms(totals, grouped, analysis, delta, scope):
    """从授权组窗整数复算，不从十进制展示值恢复分数。"""
    rows = tuple(DimensionTotal(*_counts(r), r["group_id"], r["group_label"], r["dimension_id"])
                 for r in grouped)
    _checked_dimension_rows(rows, totals)
    dimension = rows[0].dimension_id
    _require(dimension in scope.dimensions and analysis["formula_version"] == "symmetric-dd02-v1.2"
             and analysis["decomposition_residual"] == "0")
    windows = {}, {}
    for row, raw in zip(rows, grouped, strict=True):
        _require(row.dimension_id == dimension and raw["rate"] == decimal_text(row.candidate_rate))
        weight = Fraction(row.paid_orders, totals[row.window_index].paid_orders)
        windows[row.window_index][row.group_id] = GroupWindow(row, weight)
    before, after = windows
    expected = []
    for key in sorted(before.keys() | after.keys()):
        group = _group(key, before.get(key), after.get(key))
        label = (group.current or group.baseline).row.group_label
        for term in ("within", "structure", "entry", "exit"):
            value = getattr(group, term)
            if value is not None:
                expected.append((key, label, term, value))
    _require(sum(item[-1] for item in expected) == delta)
    for (key, label, term, value), result in zip(expected, analysis["results"], strict=True):
        _require(result == dict(name="decomposition_contribution", value=decimal_text(value), unit="ratio",
                               reason_code=None, dimension_id=dimension, group_id=key, group_label=label,
                               contribution_type=term, window_index=None))
        yield result, value


def display_percent(value: Fraction) -> str:
    """精确乘百后保留两位，半值远离零，避免浮点、二次舍入与负零。"""
    scaled = abs(value) * 10000
    cents = int(scaled + Fraction(1, 2))
    return ("-" if value < 0 and cents else "") + f"{cents // 100}.{cents % 100:02}"


def build_claims(resolver: EvidenceResolver, *, task_id: str, analysis_id: str, scope: ScopeSpec) -> list[dict]:
    quality, total, grouped, analysis = _chain(resolver, task_id, analysis_id, scope)
    facts = [quality, total["evidence_id"]]
    refs = [*facts, grouped["evidence_id"], analysis_id] if grouped else facts
    claims = []

    def add(rule, statement, value, unit, *, window=None, term=None):
        item = term or {}
        key = canonical([scope.scope_hash, rule, window, item.get("group_id"), item.get("contribution_type")])
        claims.append(dict(
            claim_id=str(uuid5(UUID(analysis_id), key)), kind="contribution" if term else "fact",
            predicate="decomposition_contribution" if term else "delta" if window is None else "metric_value",
            metric_id=scope.metric_id, window_index=window, unit=unit, statement=statement,
            typed_value=decimal_text(value) if isinstance(value, Fraction) else value,
            evidence_ids=list(refs if term else facts), support_rule=rule,
            dimension_id=item.get("dimension_id"), group_id=item.get("group_id"),
            group_label=item.get("group_label"), contribution_type=item.get("contribution_type"),
            formula_version=analysis["payload"]["formula_version"] if term else scope.metric_version,
        ))

    rows = total["payload"]["rows"]
    _require(len(rows) == 2)
    totals = tuple(CohortTotal(*_counts(row)) for row in rows)
    for i, row in enumerate(totals):
        _check_counts(row, "总体")
        _require(type(row.window_index) is int and row.window_index == i
                 and rows[i]["rate"] == decimal_text(row.candidate_rate)
                 and all(rows[i][k] is None for k in ("dimension_id", "group_id", "group_label")))
        period = ("基期", "当前期")[i]
        add("paid_orders", f"{period}支付订单 {row.paid_orders} 笔", row.paid_orders, "count", window=i)
        add("refunded_orders", f"{period}退款订单 {row.refunded_orders} 笔", row.refunded_orders, "count", window=i)
        add("refund_rate", f"{period}退款率 {display_percent(row.candidate_rate)}%",
            row.candidate_rate, "ratio", window=i)
    base, current = (row.candidate_rate for row in totals)
    delta = current - base
    add("absolute_change", f"绝对变化 {display_percent(delta)} 个百分点", delta * 100, "percentage_point")
    relative = delta / base if base else None
    text = "基期退款率为零，相对变化未定义" if relative is None else f"相对变化 {display_percent(relative)}%"
    add("relative_change", text, relative, "relative_change")
    if not grouped:
        return claims
    names = {"within": "组内", "structure": "结构", "entry": "新增", "exit": "退出"}
    for item, value in _verified_terms(totals, grouped["payload"]["rows"], analysis["payload"], delta, scope):
        name = names[item["contribution_type"]]
        add("symmetric_decomposition", f"{name}贡献 {display_percent(value)} 个百分点", value, "ratio", term=item)
    _require(len(claims) <= 100)
    return claims


def verify_claims(claims, resolver: EvidenceResolver, *, task_id: str, analysis_id: str, scope: ScopeSpec):
    """固定模板全量匹配，拒绝缺项、自由断言和替换引用。只返回重新授权构建的副本。"""
    verified = build_claims(resolver, task_id=task_id, analysis_id=analysis_id, scope=scope)
    if canonical(claims) != canonical(verified):
        raise ValueError("断言与授权证据不一致")
    return verified
