"""通过 R0 业务准入和已登记 DQ 后发布总体比较及单维度分组。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Literal

from .business_admission import CohortReadiness, check_r0_scope, check_readiness
from .postgres_query import CohortTotal, authorized_cursor, checked_totals, connect_postgres
from .quality_query import QualitySummary, read_quality_summary
from .query_evidence import QueryEvidence, execute_aggregate
from .query_spec import QuerySpec, build_query_spec, dispatch_query
from .scope import AuthorizationContext, ScopeSpec
from .sql_templates import CompiledQuery, compile_category_query, compile_dimension_query, compile_quality_summary, compile_query


@dataclass(frozen=True, slots=True)
class CohortComparison:
    baseline: CohortTotal
    current: CohortTotal
    absolute_change_ratio: Fraction
    relative_change: Fraction | None


@dataclass(frozen=True, slots=True)
class DimensionTotal(CohortTotal):
    group_id: str
    group_label: str | None
    dimension_id: str


@dataclass(frozen=True, slots=True)
class CategoryTotal(DimensionTotal):
    dimension_id: Literal["category"] = field(init=False, default="category")


@dataclass(frozen=True, slots=True)
class CohortInvestigation:
    scope_hash: str
    outcome: Literal["ready", "blocked_by_quality", "insufficient_evidence"]
    reasons: tuple[str, ...]
    quality: QualitySummary | None
    readiness: CohortReadiness | None = None
    comparison: CohortComparison | None = None
    category_rows: tuple[CategoryTotal, ...] = ()
    _other_dimension_rows: tuple[DimensionTotal, ...] = field(default=(), repr=False)
    query_evidence: tuple[QueryEvidence, ...] = field(default=(), compare=False)

    @property
    def dimension_rows(self) -> tuple[DimensionTotal, ...]:
        return self.category_rows or self._other_dimension_rows

    @property
    def truncated(self) -> bool:
        return any(evidence.truncated for evidence in self.query_evidence)


def _checked_dimension_rows(
    groups: tuple[DimensionTotal, ...], totals: tuple[CohortTotal, CohortTotal],
) -> None:
    keys = {(row.window_index, row.group_id) for row in groups}
    if len(keys) != len(groups) or any(
        row.window_index not in (0, 1) or not row.group_id
        or row.paid_orders <= 0 or not 0 <= row.refunded_orders <= row.paid_orders for row in groups
    ):
        raise ValueError("维度结果的窗口、分组身份或计数无效")
    for total in totals:
        window_groups = [row for row in groups if row.window_index == total.window_index]
        if (sum(row.paid_orders for row in window_groups), sum(row.refunded_orders for row in window_groups)) != (
            total.paid_orders, total.refunded_orders,
        ):
            raise ValueError("分组计数与同口径总体计数不守恒")


def investigate_totals(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None, connect=connect_postgres,
) -> CohortInvestigation:
    """以同一只读快照检查质量与可比前提，生成总体比较。"""
    return _investigate(request, scope=scope, authorization=authorization, connect=connect)


def investigate_category(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None, connect=connect_postgres,
) -> CohortInvestigation:
    """使用已授权的类别 QuerySpec 发布类别行及同口径总体比较。"""
    return _investigate(request, scope=scope, authorization=authorization, connect=connect,
                        compile_grouping=compile_category_query)


def investigate_dimension(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None, connect=connect_postgres,
) -> CohortInvestigation:
    """发布受信 QuerySpec 选定的单维度分组及同口径总体比较。"""
    return _investigate(request, scope=scope, authorization=authorization, connect=connect,
                        compile_grouping=compile_dimension_query)


def _investigate(
    request, *, scope, authorization, connect, compile_grouping: Callable[[QuerySpec], CompiledQuery] | None = None,
) -> CohortInvestigation:
    def execute(spec: QuerySpec) -> CohortInvestigation:
        check_r0_scope(scope)
        scope_hash = spec.scope_hash
        grouping_query = compile_grouping(spec) if compile_grouping is not None else None
        totals_spec = build_query_spec(
            {"template_id": "cohort_totals", "scope_hash": scope_hash},
            scope=scope, authorization=authorization,
        ) if grouping_query is not None else spec
        totals_query = compile_query(totals_spec, with_latest_payment=True)
        quality_spec = build_query_spec(
            {"template_id": "registered_quality_summary", "scope_hash": scope_hash},
            scope=scope, authorization=authorization,
        )
        quality_query = compile_quality_summary(quality_spec)
        with authorized_cursor(spec, totals_query, connect) as cursor:
            quality = read_quality_summary(cursor, quality_query, scope)
            if quality is not None and quality.issues:
                reasons = tuple(dict.fromkeys(issue.reason for issue in quality.issues))
                return CohortInvestigation(scope_hash, "blocked_by_quality", reasons, quality)
            if quality is None or not quality.complete:
                return CohortInvestigation(scope_hash, "insufficient_evidence", ("缺少完整质量证据",), quality)

            rows, totals_evidence = execute_aggregate(
                cursor, totals_spec, totals_query, quality_profile_version=quality.profile_version,
            )
            evidence = (totals_evidence,)
            baseline, current = checked_totals(rows)
            latest_payments = (rows[0][3], rows[1][3])
            if any((total.paid_orders == 0) != (paid_at is None)
                   for total, paid_at in zip((baseline, current), latest_payments)):
                raise ValueError("总体队列结果的支付时间与样本量不一致")
            readiness = check_readiness(scope, latest_payments)
            if readiness.reasons:
                return CohortInvestigation(
                    scope_hash, "insufficient_evidence", readiness.reasons, quality, readiness, query_evidence=evidence,
                )

            baseline_rate = baseline.candidate_rate
            current_rate = current.candidate_rate
            assert baseline_rate is not None and current_rate is not None
            change = current_rate - baseline_rate
            comparison = CohortComparison(baseline, current, change, change / baseline_rate if baseline_rate else None)
            category_rows = ()
            other_rows = ()
            if grouping_query is not None:
                group_rows, grouping_evidence = execute_aggregate(
                    cursor, spec, grouping_query, quality_profile_version=quality.profile_version,
                )
                evidence += (grouping_evidence,)
                if grouping_evidence.truncated:
                    return CohortInvestigation(
                        scope_hash, "insufficient_evidence", ("分组结果超出查询行数上限",), quality, readiness,
                        query_evidence=evidence,
                    )
                if spec.dimension == "category":
                    category_rows = tuple(CategoryTotal(*row) for row in group_rows)
                else:
                    other_rows = tuple(DimensionTotal(*row, dimension_id=spec.dimension) for row in group_rows)
                _checked_dimension_rows(category_rows or other_rows, (baseline, current))
            return CohortInvestigation(
                scope_hash, "ready", (), quality, readiness, comparison, category_rows, other_rows,
                query_evidence=evidence,
            )

    return dispatch_query(request, scope=scope, authorization=authorization, execute=execute)
