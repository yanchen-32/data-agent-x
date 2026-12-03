"""从已授权的 QuerySpec 编译固定 PostgreSQL 模板。"""

from dataclasses import dataclass
import re

from .query_spec import QuerySpec
from .scope import BoundaryError, invalid


_TOTALS = """
WITH windows(window_index, start_at, end_at) AS (
    VALUES
        (0, %(baseline_start)s::timestamptz, %(baseline_end)s::timestamptz),
        (1, %(current_start)s::timestamptz, %(current_end)s::timestamptz)
)
SELECT w.window_index,
       count(o.order_id) AS paid_orders,
       count(*) FILTER (WHERE EXISTS (
           SELECT 1 FROM {schema}.refunds AS r
           WHERE (r.domain_id, r.snapshot_id, r.order_id) =
                 (o.domain_id, o.snapshot_id, o.order_id)
             AND r.status = 'success'
             AND r.refund_at >= o.paid_at
             AND r.refund_at <= %(as_of)s::timestamptz
             AND EXTRACT(EPOCH FROM (r.refund_at - o.paid_at)) <= %(horizon_seconds)s::numeric
       )) AS refunded_orders
FROM windows AS w
LEFT JOIN {schema}.orders AS o
       ON o.domain_id = %(domain_id)s
      AND o.snapshot_id = %(snapshot_id)s
      AND (%(region_id)s::text IS NULL OR o.region_id = %(region_id)s::text)
      AND o.is_payment_valid
      AND o.paid_at >= w.start_at AND o.paid_at < w.end_at
GROUP BY w.window_index
ORDER BY w.window_index
""".strip()


@dataclass(frozen=True, slots=True)
class CompiledTotals:
    statement: str
    snapshot_check: str
    parameters: dict[str, str | int | None]


def compile_query(spec: QuerySpec) -> CompiledTotals:
    """业务值单独交给驱动，SQL 标识符来自已授权规格的数据库配置。"""
    if type(spec) is not QuerySpec:
        raise invalid("需要可信 QuerySpec", "query_spec")
    if spec.template_id != "cohort_totals":
        raise BoundaryError(400, "UNSUPPORTED_TEMPLATE", "当前执行器仅实现总体队列模板", "template_id")
    schema = spec.database.view_schema
    if type(schema) is not str or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        raise ValueError("服务端授权视图模式无效")
    quoted_schema = f'"{schema}"'
    scope = spec.scope
    baseline, current = scope.windows
    return CompiledTotals(
        statement=_TOTALS.format(schema=quoted_schema),
        snapshot_check=(
            f"SELECT input_sha256 FROM {quoted_schema}.snapshots "
            "WHERE domain_id = %(domain_id)s AND snapshot_id = %(snapshot_id)s"
        ),
        parameters={
            "domain_id": scope.domain_id,
            "snapshot_id": scope.snapshot_id,
            "region_id": scope.region_ids[0] if scope.region_ids else None,
            "baseline_start": baseline.start,
            "baseline_end": baseline.end,
            "current_start": current.start,
            "current_end": current.end,
            "as_of": scope.as_of,
            "horizon_seconds": scope.horizon_seconds,
        },
    )
