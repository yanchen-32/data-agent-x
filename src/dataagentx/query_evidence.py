"""绑定一次聚合执行的内存证据，持久化层另行建立调查与调用关系。"""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from time import perf_counter_ns

from .query_spec import QuerySpec
from .sql_templates import MAX_RESULT_ROWS, RESULT_PROBE_ROWS, CompiledQuery


@dataclass(frozen=True, slots=True)
class QueryColumn:
    name: str
    postgres_type_oid: int


@dataclass(frozen=True, slots=True)
class QueryEvidence:
    domain_id: str
    scope_hash: str
    scope_version: int
    snapshot_id: str
    snapshot_hash: str
    snapshot_rule_version: str | None
    payments_through: str
    refunds_through: str
    metric_id: str
    metric_version: str
    template_id: str
    template_version: str
    dimension: str | None
    quality_profile_version: str | None
    quality_checked_snapshot_hash: str | None
    executed_sql_hash: str
    parameter_names: tuple[str, ...]
    parameters_sha256: str
    columns: tuple[QueryColumn, ...]
    probed_row_count: int
    row_count: int
    elapsed_ms: float

    @property
    def truncated(self) -> bool:
        return self.probed_row_count > MAX_RESULT_ROWS

    @property
    def complete(self) -> bool:
        return not self.truncated

    def as_record(self) -> dict:
        return {**asdict(self), "truncated": self.truncated, "complete": self.complete}


def execute_aggregate(
    cursor, spec: QuerySpec, compiled: CompiledQuery, *, quality_profile_version: str | None = None,
) -> tuple[tuple, QueryEvidence]:
    """获取带上限的聚合行，立即采集驱动报告的执行信息。"""
    started = perf_counter_ns()
    cursor.execute(compiled.statement, compiled.parameters)
    probed = cursor.fetchmany(RESULT_PROBE_ROWS)
    elapsed_ms = (perf_counter_ns() - started) / 1_000_000
    rows = tuple(probed[:MAX_RESULT_ROWS])
    scope = spec.scope
    canonical_params = json.dumps(
        compiled.parameters, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    evidence = QueryEvidence(
        domain_id=scope.domain_id, scope_hash=scope.scope_hash, scope_version=scope.scope_version,
        snapshot_id=scope.snapshot_id, snapshot_hash=scope.snapshot_hash,
        snapshot_rule_version=scope.snapshot_rule_version,
        payments_through=scope.payments_through, refunds_through=scope.refunds_through,
        metric_id=scope.metric_id, metric_version=scope.metric_version,
        template_id=spec.template_id, template_version=compiled.template_version, dimension=spec.dimension,
        quality_profile_version=quality_profile_version,
        quality_checked_snapshot_hash=scope.snapshot_hash if quality_profile_version is not None else None,
        executed_sql_hash=sha256(cursor.query).hexdigest(),
        parameter_names=tuple(sorted(compiled.parameters)),
        parameters_sha256=sha256(canonical_params).hexdigest(),
        columns=tuple(QueryColumn(column.name, column.type_code) for column in cursor.description),
        probed_row_count=len(probed), row_count=len(rows), elapsed_ms=elapsed_ms,
    )
    return rows, evidence
