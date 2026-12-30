"""通过 R0 业务准入和已登记 DQ 后发布总体比较及单维度分组。"""

from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Literal
from uuid import UUID

from .business_admission import CohortReadiness, check_r0_scope, check_readiness
from .postgres_query import (
    CohortTotal,
    authorized_cursor,
    checked_totals,
    connect_postgres,
)
from .quality_query import QualitySummary, read_quality_summary
from .query_evidence import QueryEvidence, execute_aggregate
from .query_spec import QuerySpec, build_query_spec, dispatch_query
from .runtime_postgres import RuntimeCursor, SqlReservation
from .scope import AuthorizationContext, ScopeSpec
from .sql_templates import (
    CompiledQuery,
    compile_category_query,
    compile_dimension_query,
    compile_quality_summary,
    compile_query,
)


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

    # 仅在受控执行返回后绑定。构造或 replace 的结果不能冒充已执行的调查。
    _execution_scope_id: UUID | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def dimension_rows(self) -> tuple[DimensionTotal, ...]:
        return self.category_rows or self._other_dimension_rows

    @property
    def truncated(self) -> bool:
        return any(evidence.truncated for evidence in self.query_evidence)


def _checked_dimension_rows(
    groups: tuple[DimensionTotal, ...], totals: tuple[CohortTotal, CohortTotal],
) -> None:
    keys = set()
    for row in groups:
        if type(row.window_index) is not int or row.window_index not in (0, 1):
            raise ValueError("分组 window_index 必须为 0 或 1")
        if not isinstance(row.group_id, str) or not row.group_id.strip() or len(row.group_id) > 256:
            raise ValueError("分组 group_id 必须为 1 到 256 字符的非空标识")
        if row.group_label is not None and (not isinstance(row.group_label, str) or not 1 <= len(row.group_label) <= 256):
            raise ValueError("分组 group_label 必须为空值或 1 到 256 字符的字符串")
        key = (row.window_index, row.group_id)
        if key in keys:
            raise ValueError(f"窗口 {row.window_index} 重复分组键 group_id")
        keys.add(key)
        _check_counts(row, "分组")
    for total in totals:
        window_groups = [row for row in groups if row.window_index == total.window_index]
        if sum(row.paid_orders for row in window_groups) != total.paid_orders:
            raise ValueError(f"窗口 {total.window_index} 分组 N 与总体不守恒")
        if sum(row.refunded_orders for row in window_groups) != total.refunded_orders:
            raise ValueError(f"窗口 {total.window_index} 分组 U 与总体不守恒")


def _check_counts(row: CohortTotal, kind: str) -> None:
    if type(row.paid_orders) is not int or row.paid_orders <= 0:
        raise ValueError(f"窗口 {row.window_index} {kind} N 必须为正整数")
    if type(row.refunded_orders) is not int or not 0 <= row.refunded_orders <= row.paid_orders:
        raise ValueError(f"窗口 {row.window_index} {kind} U 必须为 0 到 N 的整数")


def _unmetered(name):
    return nullcontext()


def investigate_totals(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None, connect=connect_postgres,
    tool=_unmetered,
) -> CohortInvestigation:
    """以同一只读快照检查质量与可比前提，生成总体比较。"""
    return _investigate(request, scope=scope, authorization=authorization, connect=connect, tool=tool)


def investigate_category(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None, connect=connect_postgres,
) -> CohortInvestigation:
    """使用已授权的类别 QuerySpec 发布类别行及同口径总体比较。"""
    return _investigate(request, scope=scope, authorization=authorization, connect=connect,
                        compile_grouping=compile_category_query)


def investigate_dimension(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None, connect=connect_postgres,
    tool=_unmetered,
) -> CohortInvestigation:
    """发布受信 QuerySpec 选定的单维度分组及同口径总体比较。"""
    return _investigate(request, scope=scope, authorization=authorization, connect=connect, tool=tool,
                        compile_grouping=compile_dimension_query)


def _query_cursor(cursor, reservation):
    if isinstance(cursor, RuntimeCursor):
        if not isinstance(reservation, SqlReservation):
            raise TypeError("受管 SQL 缺少调用预留")
        return cursor.for_call(reservation)
    if reservation is not None:
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", (str(min(10000, reservation)),))
    return cursor


def _grouped(cursor, spec, compiled, base, tool):
    with tool("sql.query") as reservation:
        rows, grouping = execute_aggregate(
            _query_cursor(cursor, reservation), spec, compiled,
            quality_profile_version=base.quality.profile_version,
        )
    evidence = (*base.query_evidence, grouping)
    if grouping.truncated:
        return CohortInvestigation(
            base.scope_hash, "insufficient_evidence", ("分组结果超出查询行数上限",),
            base.quality, base.readiness, query_evidence=evidence,
        )
    category_rows = other_rows = ()
    if spec.dimension == "category":
        category_rows = tuple(CategoryTotal(*row) for row in rows)
    else:
        other_rows = tuple(DimensionTotal(*row, dimension_id=spec.dimension) for row in rows)
    _checked_dimension_rows(category_rows or other_rows, (base.comparison.baseline, base.comparison.current))
    return CohortInvestigation(
        base.scope_hash, "ready", (), base.quality, base.readiness, base.comparison, category_rows, other_rows,
        query_evidence=evidence,
    )


def continue_dimension(request, base: CohortInvestigation, *, scope, authorization, connect, tool):
    """规划等待期间已关闭首个事务。只在重验同一获批快照后补查一个分组。"""
    check_r0_scope(scope)
    spec = build_query_spec(request, scope=scope, authorization=authorization)
    compiled = compile_dimension_query(spec)
    if (base._execution_scope_id != scope.scope_id or base.scope_hash != scope.scope_hash
            or base.outcome != "ready" or not base.comparison or len(base.query_evidence) != 1
            or base.query_evidence[0].scope_version != scope.scope_version
            or base.quality.rule_version != scope.snapshot_rule_version):
        raise ValueError("分组需要同一冻结口径下已通过准入的总体调查")
    with authorized_cursor(spec, compiled, connect, verify_rule=True) as cursor:
        result = _grouped(cursor, spec, compiled, base, tool)
    object.__setattr__(result, "_execution_scope_id", scope.scope_id)
    return result


def _investigate(
    request, *, scope, authorization, connect, tool=_unmetered, compile_grouping: Callable[[QuerySpec], CompiledQuery] | None = None,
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
            with tool("quality.check") as reservation:
                quality = read_quality_summary(_query_cursor(cursor, reservation), quality_query, scope)
            if quality is not None and quality.issues:
                reasons = tuple(dict.fromkeys(issue.reason for issue in quality.issues))
                return CohortInvestigation(scope_hash, "blocked_by_quality", reasons, quality)
            if quality is None or not quality.complete:
                return CohortInvestigation(scope_hash, "insufficient_evidence", ("缺少完整质量证据",), quality)

            with tool("sql.query") as reservation:
                rows, totals_evidence = execute_aggregate(
                    _query_cursor(cursor, reservation), totals_spec, totals_query,
                    quality_profile_version=quality.profile_version,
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
            base = CohortInvestigation(scope_hash, "ready", (), quality, readiness, comparison, query_evidence=evidence)
            return base if grouping_query is None else _grouped(cursor, spec, grouping_query, base, tool)

    result = dispatch_query(request, scope=scope, authorization=authorization, execute=execute)
    object.__setattr__(result, "_execution_scope_id", scope.scope_id)
    return result
