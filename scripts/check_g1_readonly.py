"""用运行时角色验证 PostgreSQL 对读写权限的实际判定。"""

from contextlib import closing
import sys

import psycopg2
from psycopg2 import errorcodes
from psycopg2.extensions import TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INERROR


ROLE = "dax_g1_reader"
# 此订单没有关联退款，所有者可以执行同一 DELETE 并回滚。
ORDER_KEY = ("domain_m02_a", "snapshot_m02_pair_v1", "order_b_2")
READ_ORDER = """
    SELECT source_row_id, is_payment_valid FROM dax_g1_probe.orders
    WHERE (domain_id, snapshot_id, order_id) = (%s, %s, %s)
"""
WRITE_PROBES = (
    ("INSERT", """
        INSERT INTO dax_g1_probe.orders (
            domain_id, snapshot_id, order_id, source_row_id, product_id, region_id,
            channel_id, paid_at, is_payment_valid
        )
        SELECT domain_id, snapshot_id, 'g1-02-probe-order', 'g1-02-probe-source',
               product_id, region_id, channel_id, paid_at, is_payment_valid
        FROM dax_g1_probe.orders WHERE (domain_id, snapshot_id, order_id) = (%s, %s, %s)
    """),
    ("UPDATE", """
        UPDATE dax_g1_probe.orders SET is_payment_valid = NOT is_payment_valid
        WHERE (domain_id, snapshot_id, order_id) = (%s, %s, %s)
    """),
    ("DELETE", """
        DELETE FROM dax_g1_probe.orders
        WHERE (domain_id, snapshot_id, order_id) = (%s, %s, %s)
    """),
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify(connection):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT session_user, current_user, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls,
                   pg_has_role(current_user, c.relowner, 'MEMBER'),
                   pg_has_role(current_user, b.relowner, 'MEMBER'),
                   current_setting('transaction_read_only'),
                   pg_backend_pid()
            FROM pg_roles
            CROSS JOIN pg_class AS c
            CROSS JOIN pg_class AS b
            JOIN pg_namespace AS n ON n.oid = b.relnamespace
            WHERE rolname = current_user
              AND c.oid = 'dax_g1_probe.orders'::regclass
              AND n.nspname = 'dax_normalized' AND b.relname = 'orders'
        """)
        row = cursor.fetchone()
        require(row is not None, "找不到运行时角色或业务关系")
        (
            session, role, superuser, create_role, create_db, bypass_rls,
            view_owner, table_owner, read_only, pid,
        ) = row
        require(session == role == ROLE, "探针必须使用运行时角色独立登录")
        require(
            not any((superuser, create_role, create_db, bypass_rls, view_owner, table_owner)),
            "运行时角色具有管理权限或所有者角色成员资格",
        )
        require(read_only == "on", "默认事务须为只读")
        print(
            f"session_user={session} current_user={role} superuser={superuser} "
            f"view_owner_member={view_owner} table_owner_member={table_owner} transaction_read_only={read_only}"
        )
        cursor.execute(READ_ORDER, ORDER_KEY)
        expected = [("m02-a-order-b-2", True)]
        actual = cursor.fetchall()
        require(actual == expected, "合法读取与 G1-01 冻结订单不符")
        print(f"SELECT source_row_id={actual[0][0]} is_payment_valid={actual[0][1]}")
        connection.rollback()

        for operation, statement in WRITE_PROBES:
            state = None
            failed_transaction = False
            try:
                # 显式允许读写事务，检验拒绝来源为角色授权。
                cursor.execute("SET TRANSACTION READ WRITE")
                cursor.execute("SHOW transaction_read_only")
                require(cursor.fetchone() == ("off",), "写入探针未进入读写事务")
                try:
                    cursor.execute(statement, ORDER_KEY)
                except psycopg2.Error as error:
                    state = error.pgcode
                    failed_transaction = connection.get_transaction_status() == TRANSACTION_STATUS_INERROR
            finally:
                connection.rollback()
            require(state == errorcodes.INSUFFICIENT_PRIVILEGE, f"{operation} 预期 SQLSTATE 42501，实际 {state}")
            require(failed_transaction, f"{operation} 拒绝后事务未进入失败状态")
            require(connection.get_transaction_status() == TRANSACTION_STATUS_IDLE, "回滚后连接未恢复空闲")
            cursor.execute("SELECT pg_backend_pid()")
            require(cursor.fetchone() == (pid,), "回滚后连接的后台进程发生变化")
            cursor.execute(READ_ORDER, ORDER_KEY)
            require(cursor.fetchall() == expected, "回滚后合法读取失败")
            print(f"{operation} transaction_read_only=off SQLSTATE={state} "
                  "INERROR -> ROLLBACK -> IDLE，原连接 SELECT 成功")
            connection.rollback()


def main():
    try:
        with closing(psycopg2.connect(connect_timeout=5)) as connection:
            verify(connection)
    except (ValueError, psycopg2.Error) as error:
        message = (
            f"PostgreSQL 探针失败（SQLSTATE {error.pgcode or '无'}）"
            if isinstance(error, psycopg2.Error)
            else str(error)
        )
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
