"""从已授权的 QuerySpec 编译固定 PostgreSQL 模板。"""

from dataclasses import dataclass
import re

from .query_spec import QuerySpec
from .scope import BoundaryError, invalid


_WINDOWS = """windows(window_index, start_at, end_at) AS (
    VALUES
        (0, %(baseline_start)s::timestamptz, %(baseline_end)s::timestamptz),
        (1, %(current_start)s::timestamptz, %(current_end)s::timestamptz)
)"""

_QUALIFYING_REFUND = """EXISTS (
           SELECT 1 FROM {schema}.refunds AS r
           WHERE (r.domain_id, r.snapshot_id, r.order_id) =
                 (o.domain_id, o.snapshot_id, o.order_id)
             AND r.status = 'success'
             AND r.refund_at >= o.paid_at
             AND r.refund_at <= %(as_of)s::timestamptz
             AND EXTRACT(EPOCH FROM (r.refund_at - o.paid_at)) <= %(horizon_seconds)s::numeric
       )"""

_PAYMENT_JOIN = """{schema}.orders AS o
       ON o.domain_id = %(domain_id)s
      AND o.snapshot_id = %(snapshot_id)s
      AND (%(region_id)s::text IS NULL OR o.region_id = %(region_id)s::text)
      AND o.is_payment_valid
      AND o.paid_at >= w.start_at AND o.paid_at < w.end_at"""

_TOTALS = """
WITH {windows}
SELECT w.window_index,
       count(o.order_id) AS paid_orders,
       count(*) FILTER (WHERE {refund}) AS refunded_orders{latest_payment}
FROM windows AS w
LEFT JOIN {payment}
GROUP BY w.window_index
ORDER BY w.window_index
""".strip()

_CATEGORY = """
WITH {windows}, counts AS (
    SELECT w.window_index, o.domain_id, o.snapshot_id,
           coalesce(p.category_id, '__unknown__') AS group_id,
           count(*) AS paid_orders, count(*) FILTER (WHERE {refund}) AS refunded_orders
    FROM windows AS w
    JOIN {payment}
    JOIN {schema}.products AS p ON (p.domain_id, p.snapshot_id, p.product_id) =
                                    (o.domain_id, o.snapshot_id, o.product_id)
    GROUP BY w.window_index, o.domain_id, o.snapshot_id, coalesce(p.category_id, '__unknown__')
)
SELECT c.window_index, c.paid_orders, c.refunded_orders, c.group_id, d.label
FROM counts AS c
LEFT JOIN {schema}.categories AS d
       ON (d.domain_id, d.snapshot_id, d.category_id) = (c.domain_id, c.snapshot_id, c.group_id)
      AND c.group_id <> '__unknown__'
ORDER BY c.window_index, c.group_id COLLATE "C"
""".strip()


@dataclass(frozen=True, slots=True)
class CompiledQuery:
    statement: str
    snapshot_check: str
    parameters: dict[str, str | int | None]


def _authorized_schema(spec: QuerySpec) -> str:
    if type(spec) is not QuerySpec:
        raise invalid("需要可信 QuerySpec", "query_spec")
    schema = spec.database.view_schema
    if type(schema) is not str or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        raise ValueError("服务端授权视图模式无效")
    return f'"{schema}"'


def _snapshot_check(schema: str) -> str:
    return (
        f"SELECT input_sha256, payments_through, refunds_through FROM {schema}.snapshots "
        "WHERE domain_id = %(domain_id)s AND snapshot_id = %(snapshot_id)s"
    )


def _compile_cohort(spec: QuerySpec, schema: str, template: str, *, with_latest_payment=False) -> CompiledQuery:
    scope = spec.scope
    baseline, current = scope.windows
    return CompiledQuery(
        statement=template.format(
            schema=schema, windows=_WINDOWS, refund=_QUALIFYING_REFUND.format(schema=schema),
            payment=_PAYMENT_JOIN.format(schema=schema),
            latest_payment=",\n       max(o.paid_at) AS latest_payment" if with_latest_payment else "",
        ),
        snapshot_check=_snapshot_check(schema),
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


def compile_query(spec: QuerySpec, *, with_latest_payment: bool = False) -> CompiledQuery:
    """业务值单独交给驱动，SQL 标识符来自已授权规格的数据库配置。"""
    schema = _authorized_schema(spec)
    if spec.template_id != "cohort_totals":
        raise BoundaryError(400, "UNSUPPORTED_TEMPLATE", "该入口仅执行总体队列模板", "template_id")
    return _compile_cohort(spec, schema, _TOTALS, with_latest_payment=with_latest_payment)


def compile_category_query(spec: QuerySpec) -> CompiledQuery:
    schema = _authorized_schema(spec)
    if (spec.template_id, spec.dimension) != ("cohort_by_dimension", "category"):
        raise BoundaryError(400, "UNSUPPORTED_TEMPLATE", "该入口仅执行类别分组模板", "dimension")
    return _compile_cohort(spec, schema, _CATEGORY)


def compile_quality_summary(spec: QuerySpec) -> CompiledQuery:
    schema = _authorized_schema(spec)
    if spec.template_id != "registered_quality_summary":
        raise BoundaryError(400, "UNSUPPORTED_TEMPLATE", "该入口仅执行已登记质量摘要", "template_id")
    return CompiledQuery(
        statement=(
            "SELECT domain_id, snapshot_id, input_sha256, rule_version, complete, issues, profile_version "
            f"FROM {schema}.registered_quality_summary "
            "WHERE domain_id = %(domain_id)s AND snapshot_id = %(snapshot_id)s"
        ),
        snapshot_check=_snapshot_check(schema),
        parameters={"domain_id": spec.scope.domain_id, "snapshot_id": spec.scope.snapshot_id},
    )
