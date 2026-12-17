"""同一受控调查的单维度退款率对称分解。只处理内部已授权结果。"""

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .cohort_investigation import CohortInvestigation, DimensionTotal, _check_counts, _checked_dimension_rows
from .postgres_query import CohortTotal
from .quality_query import QUALITY_PROFILE_VERSION
from .query_evidence import QueryEvidence
from .scope import DIMENSIONS, HASH_PATTERN, REFUND_RATE_METRIC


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


def _valid_digest(value: str) -> bool:
    return isinstance(value, str) and HASH_PATTERN.fullmatch(value) is not None


def _check_evidence(result: CohortInvestigation) -> str:
    q = result.quality
    ready = result.readiness
    if result.outcome != "ready" or result.reasons or result.comparison is None:
        raise ValueError("调查未通过比较准入")
    if (ready is None or ready.all_orders_mature is not True or ready.payments_watermark_covered is not True
            or ready.refunds_watermark_covered is not True or ready.empty_windows != ()):
        raise ValueError("成熟期、水位或空窗检查未通过")
    if (q is None or q.complete is not True or q.issues != () or not q.rule_version
            or q.profile_version != QUALITY_PROFILE_VERSION):
        raise ValueError("质量证据不完整或存在质量问题")
    if not _valid_digest(q.scope_hash) or q.scope_hash != result.scope_hash:
        raise ValueError("质量证据 scope_hash 无效或与调查不一致")
    if not q.domain_id or not q.snapshot_id or not _valid_digest(q.checked_snapshot_hash):
        raise ValueError("质量证据缺少有效域或快照指纹")
    if (not isinstance(result.query_evidence, tuple) or len(result.query_evidence) != 2
            or not all(isinstance(e, QueryEvidence) for e in result.query_evidence)):
        raise ValueError("需要总体和分组两份查询证据")
    total, grouped = result.query_evidence
    if (total.template_id != "cohort_totals" or total.dimension is not None
            or grouped.template_id != "cohort_by_dimension" or grouped.dimension not in DIMENSIONS
            or (result.category_rows and result._other_dimension_rows)):
        raise ValueError("需要单个登记维度的分组查询")
    for item, size in ((total, 2), (grouped, len(result.dimension_rows))):
        if item.scope_hash != q.scope_hash or type(item.scope_version) is not int or not (
            item.scope_version == total.scope_version >= 1
        ):
            raise ValueError(f"{item.template_id} 的 Scope 哈希或版本不一致")
        if (item.domain_id != q.domain_id or item.snapshot_id != q.snapshot_id
                or item.snapshot_hash != q.checked_snapshot_hash or item.snapshot_rule_version != q.rule_version
                or item.quality_checked_snapshot_hash != q.checked_snapshot_hash
                or item.quality_profile_version != q.profile_version):
            raise ValueError(f"{item.template_id} 的域、快照或质量证据不一致")
        if (item.metric_id != REFUND_RATE_METRIC or not item.metric_version or not item.template_version
                or item.metric_version != total.metric_version or not item.payments_through or not item.refunds_through
                or item.payments_through != total.payments_through or item.refunds_through != total.refunds_through):
            raise ValueError(f"{item.template_id} 的指标、模板版本或水位无效")
        if not _valid_digest(item.executed_sql_hash) or not _valid_digest(item.parameters_sha256):
            raise ValueError(f"{item.template_id} 的 SQL 或参数指纹无效")
        if (type(item.probed_row_count) is not int or type(item.row_count) is not int
                or item.truncated or item.probed_row_count != size or item.row_count != size):
            raise ValueError(f"{item.template_id} 已截断或行数不一致")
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
    for index, total in enumerate(totals):
        if type(total) is not CohortTotal:
            raise ValueError("总体行不能携带分组身份")
        if type(total.window_index) is not int or total.window_index != index:
            raise ValueError("总体 window_index 须依次为 0 和 1")
        _check_counts(total, "总体")
    if any(not isinstance(row, DimensionTotal) or row.dimension_id != dimension for row in rows):
        raise ValueError("分组行与查询证据的 dimension_id 不一致")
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
