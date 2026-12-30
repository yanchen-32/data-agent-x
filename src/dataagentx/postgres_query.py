"""用独立只读 PostgreSQL 连接执行已授权的总体队列规格。"""

from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

from .business_admission import scope_instant
from .query_evidence import execute_aggregate
from .query_spec import QuerySpec, dispatch_query
from .runtime_postgres import RuntimeSession
from .scope import AuthorizationContext, DatabaseTarget, ScopeSpec, forbidden
from .sql_templates import CompiledQuery, compile_query

if TYPE_CHECKING:
    from psycopg2.extensions import connection as Connection


@dataclass(frozen=True, slots=True)
class CohortTotal:
    window_index: int
    paid_orders: int
    refunded_orders: int

    @property
    def candidate_rate(self) -> Fraction | None:
        return Fraction(self.refunded_orders, self.paid_orders) if self.paid_orders else None


def connect_postgres(target: DatabaseTarget) -> "Connection":
    import psycopg2

    # 主机、库和凭据由服务端 libpq 配置提供，登录角色固定取自授权目标。
    return psycopg2.connect(user=target.role, connect_timeout=5)


@contextmanager
def _readonly_cursor(connection):
    if isinstance(connection, RuntimeSession):
        with connection.readonly_cursor() as cursor:
            yield cursor
        return
    connection.set_session(isolation_level="REPEATABLE READ", readonly=True, autocommit=False)
    with connection, connection.cursor() as cursor:
        yield cursor


@contextmanager
def authorized_cursor(spec: QuerySpec, compiled: CompiledQuery, connect, *, verify_rule=False):
    """同步查询和受管调查共用实际角色、事务和冻结快照校验。"""
    with closing(connect(spec.database)) as connection, _readonly_cursor(connection) as cursor:
        cursor.execute("SET LOCAL search_path TO pg_catalog")
        cursor.execute("SET LOCAL statement_timeout TO '10s'")
        cursor.execute("SELECT session_user, current_user, current_setting('transaction_read_only')")
        if cursor.fetchone() != (spec.database.role, spec.database.role, "on"):
            raise forbidden()
        if verify_rule:
            cursor.execute(compiled.snapshot_check + " AND rule_version = %(rule)s",
                           dict(compiled.parameters, rule=spec.scope.snapshot_rule_version))
        else:
            cursor.execute(compiled.snapshot_check, compiled.parameters)
        scope = spec.scope
        if cursor.fetchall() != [(
            scope.snapshot_hash, scope_instant(scope.payments_through), scope_instant(scope.refunds_through),
        )]:
            raise forbidden()
        yield cursor


def checked_totals(rows) -> tuple[CohortTotal, CohortTotal]:
    if [row[0] for row in rows] != [0, 1] or any(not 0 <= row[2] <= row[1] for row in rows):
        raise ValueError("总体队列结果的窗口或计数无效")
    baseline, current = rows
    return CohortTotal(*baseline[:3]), CohortTotal(*current[:3])


def execute_postgres(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None,
    connect: Callable[[DatabaseTarget], "Connection"] = connect_postgres,
) -> tuple[CohortTotal, CohortTotal]:
    """执行已授权的候选聚合。受控发布由调查入口处理。"""
    def execute(spec: QuerySpec) -> tuple[CohortTotal, CohortTotal]:
        compiled = compile_query(spec)
        with authorized_cursor(spec, compiled, connect) as cursor:
            rows, _ = execute_aggregate(cursor, spec, compiled)
            return checked_totals(rows)

    return dispatch_query(request, scope=scope, authorization=authorization, execute=execute)
