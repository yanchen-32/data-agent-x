"""用独立只读 PostgreSQL 连接执行已授权的总体队列规格。"""

from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

from .query_spec import QuerySpec, dispatch_query
from .scope import AuthorizationContext, DatabaseTarget, ScopeSpec, forbidden
from .sql_templates import compile_query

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


def _connect(target: DatabaseTarget) -> "Connection":
    import psycopg2

    # 主机、库和凭据由服务端 libpq 配置提供，登录角色固定取自授权目标。
    return psycopg2.connect(user=target.role, connect_timeout=5)


def execute_postgres(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None,
    connect: Callable[[DatabaseTarget], "Connection"] = _connect,
) -> tuple[CohortTotal, CohortTotal]:
    """按当前授权分发。在连接前拒绝无效规格，查询完成后关闭独立连接。"""
    def execute(spec: QuerySpec) -> tuple[CohortTotal, CohortTotal]:
        compiled = compile_query(spec)
        with closing(connect(spec.database)) as connection:
            connection.set_session(isolation_level="REPEATABLE READ", readonly=True, autocommit=False)
            with connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL search_path TO pg_catalog")
                cursor.execute("SET LOCAL statement_timeout TO '10s'")
                cursor.execute(
                    "SELECT session_user, current_user, current_setting('transaction_read_only')"
                )
                if cursor.fetchone() != (spec.database.role, spec.database.role, "on"):
                    raise forbidden()
                cursor.execute(compiled.snapshot_check, compiled.parameters)
                if cursor.fetchall() != [(spec.scope.snapshot_hash,)]:
                    raise forbidden()
                cursor.execute(compiled.statement, compiled.parameters)
                rows = cursor.fetchall()
                if [row[0] for row in rows] != [0, 1] or any(
                    not 0 <= refunded <= paid for _, paid, refunded in rows
                ):
                    raise ValueError("总体队列结果的窗口或计数无效")
                baseline, current = rows
                return CohortTotal(*baseline), CohortTotal(*current)

    return dispatch_query(request, scope=scope, authorization=authorization, execute=execute)
