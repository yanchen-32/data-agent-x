"""用两条独立运行时连接核验 M02 业务数据的 PostgreSQL 域权限。"""

import argparse
from collections import Counter
from contextlib import ExitStack, closing
import sys

import psycopg2
from psycopg2 import errorcodes, sql
from psycopg2.extensions import TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INERROR

from load_m02_business import ORACLE, ORACLE_SHA256, ROOT, TABLE_COLUMNS, frozen_json


SIDES = ("a", "b")
OWNER = "dax_business_owner"
VIEWS = ("snapshots", *TABLE_COLUMNS)
BOTTOM_TABLES = (
    ("dax_raw", "snapshots"), ("dax_raw", "rows"),
    *(("dax_normalized", table) for table in TABLE_COLUMNS),
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_read(cursor, schema, source, snapshot_id, foreign_domain):
    context = source["context"]
    own_domain = context["domain_id"]
    relations = {"orders": source["orders"], "refunds": source["refunds"], **source["dimensions"]}
    order_sources = {}
    counts = {}
    foreign_counts = {}
    for view in VIEWS:
        columns = ("domain_id", "snapshot_id")
        expected = [(own_domain, snapshot_id)]
        if view != "snapshots":
            local_id = TABLE_COLUMNS[view][0]
            fields = (local_id, "source_row_id")
            if view == "refunds":
                fields += ("order_id",)
            columns += fields
            expected = [
                (own_domain, snapshot_id, *(record[field] for field in fields))
                for record in relations[view]
            ]
        query = sql.SQL("SELECT {} FROM {} WHERE snapshot_id = %s").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(schema, view)
        )
        cursor.execute(query, (snapshot_id,))
        rows = cursor.fetchall()
        require(Counter(rows) == Counter(expected), f"{schema}.{view} 的本域来源或记录不一致")
        counts[view] = len(rows)
        if view == "orders":
            order_sources = {row[2]: row[3] for row in rows}
        if view == "refunds":
            shared, = (row for row in rows if row[2] == "refund_shared_1")
            print(f"共享局部退款 ID {shared[2]} -> {shared[4]}，退款来源 {shared[3]}")

        filtered = query + sql.SQL(" AND domain_id = %s")
        cursor.execute(filtered, (snapshot_id, own_domain))
        require(Counter(cursor.fetchall()) == Counter(expected), f"{schema}.{view} 本域绑定参数失配")
        cursor.execute(filtered, (snapshot_id, foreign_domain))
        foreign_counts[view] = len(cursor.fetchall())
        require(foreign_counts[view] == 0, f"{schema}.{view} 对方域绑定参数返回了数据")
        cursor.execute(query, (context["snapshot_id"],))
        require(not cursor.fetchone(), f"{schema}.{view} 返回了原始 staged 快照")

    print(f"{schema} 合法读取并匹配冻结来源 {counts}，order_b_1 来源 {order_sources['order_b_1']}")
    print(f"{schema} 仅将绑定的 domain_id 改为 {foreign_domain} {foreign_counts}")
    print(f"{schema} 原始 staged 快照在全部视图不可见")


def expect_denied(connection, statement, target):
    state = None
    failed = False
    try:
        with connection.cursor() as cursor:
            cursor.execute(statement)
    except psycopg2.Error as error:
        state = error.pgcode
        failed = connection.get_transaction_status() == TRANSACTION_STATUS_INERROR
    finally:
        connection.rollback()
    require(state == errorcodes.INSUFFICIENT_PRIVILEGE, f"{target} 应返回 42501，实际 {state}")
    require(failed, f"{target} 被拒绝后事务未进入失败状态")
    require(connection.get_transaction_status() == TRANSACTION_STATUS_IDLE, f"{target} 回滚后事务未恢复")
    print(f"{target} SQLSTATE={state}，已回滚")


def verify_session(connection, side, other_side, data, snapshot_id):
    role, schema = f"dax_runtime_{side}", f"dax_domain_{side}"
    other_role, other_schema = f"dax_runtime_{other_side}", f"dax_domain_{other_side}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT session_user, current_user, current_setting('transaction_read_only'), pg_backend_pid()")
        session, current, read_only, pid = cursor.fetchone()
        require((session, current, read_only) == (role, role, "on"), f"{role} 未以独立只读会话登录")
        print(f"session_user={session} current_user={current} transaction_read_only={read_only} backend_pid={pid}")
        verify_read(cursor, schema, data[side], snapshot_id, data[other_side]["context"]["domain_id"])
    connection.rollback()

    targets = (*((other_schema, view) for view in VIEWS), *BOTTOM_TABLES)
    for target_schema, table in targets:
        query = sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(target_schema, table))
        expect_denied(connection, query, f"SELECT {target_schema}.{table}")
    for target in (other_role, OWNER):
        expect_denied(connection, sql.SQL("SET ROLE {}").format(sql.Identifier(target)), f"SET ROLE {target}")

    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT current_user, pg_backend_pid(), count(*) FROM {} WHERE snapshot_id = %s")
            .format(sql.Identifier(schema, "orders")), (snapshot_id,),
        )
        require(cursor.fetchone() == (role, pid, len(data[side]["orders"])), "角色或连接状态未恢复")
        print(f"{role} 完成 {len(targets) + 2} 项权限拒绝探针，原连接读回成功")
    connection.rollback()
    return pid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-id", required=True, help="已准备的双域合成 approved 对照快照 ID")
    args = parser.parse_args()
    try:
        bindings = frozen_json(ORACLE, ORACLE_SHA256)["sources"]
        data = {
            side: frozen_json(ROOT / bindings[f"input_{side}"]["path"], bindings[f"input_{side}"]["sha256"])["input"]
            for side in SIDES
        }
        with ExitStack() as stack:
            connections = {
                side: stack.enter_context(closing(psycopg2.connect(user=f"dax_runtime_{side}", connect_timeout=5)))
                for side in SIDES
            }
            pid_a = verify_session(connections["a"], "a", "b", data, args.snapshot_id)
            pid_b = verify_session(connections["b"], "b", "a", data, args.snapshot_id)
            require(pid_a != pid_b, "两域未使用独立数据库会话")
        print("双域独立连接、合法读取和权限拒绝通过")
    except (OSError, ValueError, psycopg2.Error) as error:
        message = (
            f"PostgreSQL 探针失败（SQLSTATE {error.pgcode or '无'}）"
            if isinstance(error, psycopg2.Error) else str(error)
        )
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
