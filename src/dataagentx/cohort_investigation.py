"""通过 R0 业务准入和已登记 DQ 后发布总体退款率比较。"""

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .business_admission import CohortReadiness, check_r0_scope, check_readiness
from .postgres_query import CohortTotal, authorized_cursor, checked_totals, connect_postgres
from .quality_query import QualitySummary, read_quality_summary
from .query_spec import QuerySpec, build_query_spec, dispatch_query
from .scope import AuthorizationContext, ScopeSpec
from .sql_templates import compile_quality_summary, compile_query


@dataclass(frozen=True, slots=True)
class CohortComparison:
    baseline: CohortTotal
    current: CohortTotal
    absolute_change_ratio: Fraction
    relative_change: Fraction | None


@dataclass(frozen=True, slots=True)
class CohortInvestigation:
    scope_hash: str
    outcome: Literal["ready", "blocked_by_quality", "insufficient_evidence"]
    reasons: tuple[str, ...]
    quality: QualitySummary | None
    readiness: CohortReadiness | None = None
    comparison: CohortComparison | None = None


def investigate_totals(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None, connect=connect_postgres,
) -> CohortInvestigation:
    """以同一只读快照依次检查质量、可比前提并生成正式比较。"""
    def execute(spec: QuerySpec) -> CohortInvestigation:
        check_r0_scope(scope)
        totals_query = compile_query(spec, with_latest_payment=True)
        scope_hash = spec.scope_hash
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

            cursor.execute(totals_query.statement, totals_query.parameters)
            rows = cursor.fetchall()
            baseline, current = checked_totals(rows)
            latest_payments = (rows[0][3], rows[1][3])
            if any((total.paid_orders == 0) != (paid_at is None)
                   for total, paid_at in zip((baseline, current), latest_payments)):
                raise ValueError("总体队列结果的支付时间与样本量不一致")
            readiness = check_readiness(scope, latest_payments)
            if readiness.reasons:
                return CohortInvestigation(scope_hash, "insufficient_evidence", readiness.reasons, quality, readiness)

            baseline_rate = baseline.candidate_rate
            current_rate = current.candidate_rate
            assert baseline_rate is not None and current_rate is not None
            change = current_rate - baseline_rate
            comparison = CohortComparison(baseline, current, change, change / baseline_rate if baseline_rate else None)
            return CohortInvestigation(scope_hash, "ready", (), quality, readiness, comparison)

    return dispatch_query(request, scope=scope, authorization=authorization, execute=execute)
