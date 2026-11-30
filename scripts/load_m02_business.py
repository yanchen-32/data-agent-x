"""初始化业务表，装载并读回 G0 冻结的 M02 A/B 数据。"""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json


ROOT = Path(__file__).resolve().parents[1]
ORACLE = ROOT / "reference/manual_checks/G0_M02_cross_domain_expected.json"
ORACLE_SHA256 = "d6b831e08c943a259a56c4ed24db0dd153585c994c759685002dbc6be86ba8a6"
TABLE_COLUMNS = {
    "orders": ("order_id", "product_id", "region_id", "channel_id", "paid_at", "is_payment_valid"),
    "refunds": ("refund_id", "order_id", "refund_at", "status"),
    "products": ("product_id", "category_id"),
    "categories": ("category_id", "label"),
    "regions": ("region_id", "label"),
    "channels": ("channel_id", "label"),
}
IDENTITY_COLUMNS = ("domain_id", "snapshot_id", "source_row_id")
TIMESTAMPS = {"paid_at", "refund_at"}
RFC3339 = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def frozen_json(path, expected_hash):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected_hash:
        raise ValueError(f"冻结文件指纹不符 {path.name}")
    return json.loads(raw)


def utc_time(value, field):
    if not isinstance(value, str) or not RFC3339.fullmatch(value) or value.endswith("-00:00"):
        raise ValueError(f"{field} 缺失或不符合带偏移的 RFC3339 时间格式")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def normalized_rows(scope, relations):
    """在写入有约束的表前显式核查固定输入，按业务键报告问题。"""
    records = {}
    result = {}
    for relation, fields in TABLE_COLUMNS.items():
        by_key = {}
        rows = []
        id_field = fields[0]
        for position, source in enumerate(relations[relation], 1):
            location = f"{relation}[{position}]"
            if (source.get("domain_id"), source.get("snapshot_id")) != scope:
                raise ValueError(f"{location} 数据域或快照与装载批次不符")
            for field in ("source_row_id", id_field):
                if not isinstance(source.get(field), str) or not source[field].strip():
                    raise ValueError(f"{location} 缺少有效 {field}")
            key = (*scope, source[id_field])
            if key in by_key:
                raise ValueError(f"{location} 存在重复业务键 {key}")
            values = dict(source)
            for field in TIMESTAMPS.intersection(fields):
                values[field] = utc_time(source.get(field), f"{location}.{field}")
            by_key[key] = values
            rows.append(tuple(values[field] for field in (*IDENTITY_COLUMNS, *fields)))
        records[relation] = by_key
        result[relation] = rows

    orders = records["orders"]
    for row in orders.values():
        if (*scope, row["product_id"]) not in records["products"]:
            raise ValueError(f"订单 {row['source_row_id']} 的产品关联缺失")
        if type(row["is_payment_valid"]) is not bool:
            raise ValueError(f"订单 {row['source_row_id']} 的支付状态须为布尔值")
    for row in records["refunds"].values():
        order = orders.get((*scope, row["order_id"]))
        if order is None:
            raise ValueError(f"退款 {row['source_row_id']} 缺少关联订单")
        if row["refund_at"] < order["paid_at"]:
            raise ValueError(f"退款 {row['source_row_id']} 早于关联订单的支付")
    return result


def load_snapshot(cursor, binding, rule_version, verify_only):
    fixture = frozen_json(ROOT / binding["path"], binding["sha256"])
    source = fixture["input"]
    context = source["context"]
    input_hash = sha256(canonical_json(source)).hexdigest()
    if input_hash != binding["input_sha256"] or fixture["case_id"] != binding["case_id"]:
        raise ValueError(f"冻结输入绑定不符 {binding['case_id']}")
    scope = (context["domain_id"], context["snapshot_id"])
    relations = {"orders": source["orders"], "refunds": source["refunds"], **source["dimensions"]}
    status = "staged"
    provenance = (
        binding["case_id"], binding["path"], binding["sha256"], input_hash, ORACLE_SHA256,
        rule_version, status,
    )
    watermarks = (
        utc_time(context["as_of"], "as_of"),
        utc_time(context["watermark"]["payments_through"], "payments_through"),
        utc_time(context["watermark"]["refunds_through"], "refunds_through"),
    )
    snapshot = (*provenance, context, *watermarks)
    cursor.execute(
        """SELECT case_id, fixture_path, fixture_sha256, input_sha256, oracle_sha256,
                  rule_version, status, context, as_of, payments_through, refunds_through
           FROM dax_raw.snapshots WHERE (domain_id, snapshot_id) = (%s, %s)""",
        scope,
    )
    stored_snapshot = cursor.fetchone()
    raw_rows = [
        (relation, position, row)
        for relation in sorted(relations)
        for position, row in enumerate(relations[relation], 1)
    ]
    if stored_snapshot is None:
        if verify_only:
            raise ValueError(f"{binding['case_id']} 未装载")
        cursor.execute(
            """INSERT INTO dax_raw.snapshots (
                   domain_id, snapshot_id, case_id, fixture_path, fixture_sha256, input_sha256,
                   oracle_sha256, rule_version, status, context, as_of, payments_through, refunds_through
               ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (*scope, *provenance, Json(context), *watermarks),
        )
        cursor.executemany(
            """INSERT INTO dax_raw.rows (domain_id, snapshot_id, relation_name, source_position, payload)
               VALUES (%s, %s, %s, %s, %s)""",
            [(*scope, relation, position, Json(row)) for relation, position, row in raw_rows],
        )
    elif stored_snapshot != snapshot:
        raise ValueError(f"{binding['case_id']} 已存在，但快照状态或绑定不一致")

    cursor.execute(
        """SELECT relation_name, source_position, payload FROM dax_raw.rows
           WHERE (domain_id, snapshot_id) = (%s, %s)
           ORDER BY relation_name COLLATE "C", source_position""",
        scope,
    )
    stored_raw_rows = cursor.fetchall()
    if canonical_json(stored_raw_rows) != canonical_json(raw_rows):
        raise ValueError(f"{binding['case_id']} 原始层与冻结输入不一致")
    rows_from_database = {relation: [] for relation in TABLE_COLUMNS}
    for relation, _, row in stored_raw_rows:
        rows_from_database[relation].append(row)
    ready_rows = normalized_rows(scope, rows_from_database)
    for relation, fields in TABLE_COLUMNS.items():
        columns = sql.SQL(", ").join(map(sql.Identifier, (*IDENTITY_COLUMNS, *fields)))
        table = sql.Identifier("dax_normalized", relation)
        if stored_snapshot is None and ready_rows[relation]:
            placeholders = sql.SQL(", ").join([sql.Placeholder()] * (len(IDENTITY_COLUMNS) + len(fields)))
            cursor.executemany(
                sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(table, columns, placeholders),
                ready_rows[relation],
            )
        cursor.execute(
            sql.SQL("SELECT {} FROM {} WHERE (domain_id, snapshot_id) = (%s, %s)").format(columns, table),
            scope,
        )
        if Counter(cursor.fetchall()) != Counter(ready_rows[relation]):
            raise ValueError(f"{binding['case_id']} 规范化表 {relation} 与冻结输入不一致")
    return {
        "case_id": binding["case_id"], "domain_id": scope[0], "snapshot_id": scope[1],
        "result": "loaded" if stored_snapshot is None else "verified",
        "status": status, "raw_rows": len(raw_rows),
        **{relation: len(ready_rows[relation]) for relation in TABLE_COLUMNS},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true", help="只读验证两域已装载的记录")
    args = parser.parse_args()
    try:
        oracle = frozen_json(ORACLE, ORACLE_SHA256)
        with closing(psycopg2.connect(connect_timeout=5)) as connection:
            isolation_level = "REPEATABLE READ" if args.verify_only else "READ COMMITTED"
            connection.set_session(readonly=args.verify_only, isolation_level=isolation_level)
            with connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL TIME ZONE 'UTC'")
                if not args.verify_only:
                    # 串行化并发的首次初始化和双域装载。
                    cursor.execute("SELECT pg_advisory_xact_lock(760042601)")
                    cursor.execute((ROOT / "sql/g1_business.sql").read_text(encoding="utf-8"))
                results = [
                    load_snapshot(cursor, oracle["sources"][source], oracle["rule_binding_version"], args.verify_only)
                    for source in ("input_a", "input_b")
                ]
        for result in results:
            print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, psycopg2.Error) as error:
        # 连接失败时避免回显客户端连接配置。
        message = (
            f"PostgreSQL 操作失败（SQLSTATE {error.pgcode or '无'}）"
            if isinstance(error, psycopg2.Error)
            else str(error)
        )
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
