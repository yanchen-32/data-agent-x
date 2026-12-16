"""同一受控调查的单维度退款率对称分解。只处理内部已授权结果。"""

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .cohort_investigation import CohortInvestigation, DimensionTotal, _checked_dimension_rows
from .quality_query import QUALITY_PROFILE_VERSION
from .query_evidence import QueryEvidence
from .scope import DIMENSIONS, REFUND_RATE_METRIC


@dataclass(frozen=True, slots=True)
class GroupWindow:
    row: DimensionTotal
    weight: Fraction

    @property
    def rate(self) -> Fraction:
        return Fraction(self.row.refunded_orders, self.row.paid_orders)


@dataclass(frozen=True, slots=True)
class GroupContribution:
    group_id: str
    lifecycle: Literal["shared", "entry", "exit"]
    baseline: GroupWindow | None
    current: GroupWindow | None
    within: Fraction | None = None
    structure: Fraction | None = None
    entry: Fraction | None = None
    exit: Fraction | None = None

    @property
    def net_contribution(self) -> Fraction:
        return sum((x for x in (self.within, self.structure, self.entry, self.exit) if x is not None), Fraction())


@dataclass(frozen=True, slots=True)
class RateDecomposition:
    dimension_id: str
    groups: tuple[GroupContribution, ...]
    absolute_change_ratio: Fraction
    query_evidence: tuple[QueryEvidence, QueryEvidence]
    method: str = "symmetric-dd02-v1.2"
    unit: Literal["ratio"] = "ratio"

    @property
    def contribution_sum(self) -> Fraction:
        return sum((group.net_contribution for group in self.groups), Fraction())

    @property
    def residual(self) -> Fraction:
        return self.absolute_change_ratio - self.contribution_sum


def _check_evidence(result: CohortInvestigation) -> str:
    q = result.quality
    if (result.outcome != "ready" or result.reasons or result.comparison is None
            or result.readiness is None or result.readiness.reasons
            or q is None or q.complete is not True or q.issues or q.scope_hash != result.scope_hash
            or not q.rule_version or not q.checked_snapshot_hash or not q.scope_hash
            or q.profile_version != QUALITY_PROFILE_VERSION):
        raise ValueError("调查不可比或质量证据不完整")
    if len(result.query_evidence) != 2 or result.truncated:
        raise ValueError("需要完整且未截断的总体和分组查询证据")
    total, grouped = result.query_evidence
    if (total.template_id != "cohort_totals" or total.dimension is not None
            or grouped.template_id != "cohort_by_dimension" or grouped.dimension not in DIMENSIONS
            or (result.category_rows and result._other_dimension_rows)):
        raise ValueError("需要单个登记维度的分组查询")
    for item, size in ((total, 2), (grouped, len(result.dimension_rows))):
        if (item.scope_hash != q.scope_hash or item.scope_version != total.scope_version
                or item.domain_id != q.domain_id or item.snapshot_id != q.snapshot_id
                or item.snapshot_hash != q.checked_snapshot_hash or item.snapshot_rule_version != q.rule_version
                or item.quality_checked_snapshot_hash != q.checked_snapshot_hash
                or item.quality_profile_version != q.profile_version or item.metric_id != REFUND_RATE_METRIC
                or not item.metric_version or not item.template_version or item.metric_version != total.metric_version
                or item.payments_through != total.payments_through
                or item.refunds_through != total.refunds_through or not item.executed_sql_hash
                or item.probed_row_count != size or item.row_count != size):
            raise ValueError("查询证据与调查范围、质量或行数不一致")
    return grouped.dimension


def _group(gid: str, before: GroupWindow | None, after: GroupWindow | None) -> GroupContribution:
    if before is None and after is None:
        raise ValueError("分组缺少两个窗口的数据")
    if before is None:
        return GroupContribution(gid, "entry", None, after, entry=after.weight * after.rate)
    if after is None:
        return GroupContribution(gid, "exit", before, None, exit=-before.weight * before.rate)
    return GroupContribution(
        gid, "shared", before, after,
        within=(after.weight + before.weight) * (after.rate - before.rate) / 2,
        structure=(after.rate + before.rate) * (after.weight - before.weight) / 2,
    )


def decompose_rate_change(result: CohortInvestigation) -> RateDecomposition:
    """从完整的单维度调查计算比例差。不可比、证据不匹配或不守恒时拒绝。"""
    if not isinstance(result, CohortInvestigation):
        raise ValueError("需要受控调查结果")
    dimension = _check_evidence(result)
    comparison = result.comparison
    totals = comparison.baseline, comparison.current
    rows = result.dimension_rows
    for row in (*totals, *rows):
        if (type(row.window_index) is not int or type(row.paid_orders) is not int
                or type(row.refunded_orders) is not int or row.paid_orders <= 0
                or not 0 <= row.refunded_orders <= row.paid_orders):
            raise ValueError("窗口或订单计数无效")
    if (tuple(t.window_index for t in totals) != (0, 1)
            or any(row.dimension_id != dimension or not isinstance(row.group_id, str)
                   or not row.group_id.strip() for row in rows)):
        raise ValueError("总体窗口或分组身份不一致")
    _checked_dimension_rows(rows, totals)
    delta = totals[1].candidate_rate - totals[0].candidate_rate
    if type(comparison.absolute_change_ratio) is not Fraction or comparison.absolute_change_ratio != delta:
        raise ValueError("总体变化与双窗退款率不一致")

    baseline_rate = totals[0].candidate_rate
    relative = delta / baseline_rate if baseline_rate else None
    if (comparison.relative_change != relative
            or (relative is not None and type(comparison.relative_change) is not Fraction)):
        raise ValueError("相对变化与基期退款率不一致")

    windows: tuple[dict[str, GroupWindow], dict[str, GroupWindow]] = ({}, {})
    for row in rows:
        size = totals[row.window_index].paid_orders
        windows[row.window_index][row.group_id] = GroupWindow(row, Fraction(row.paid_orders, size))
    baseline, current = windows
    groups = tuple(_group(gid, baseline.get(gid), current.get(gid)) for gid in sorted(baseline.keys() | current.keys()))
    decomposition = RateDecomposition(dimension, groups, delta, result.query_evidence)
    if decomposition.residual:
        raise ValueError("贡献之和与总体变化不守恒")
    return decomposition
