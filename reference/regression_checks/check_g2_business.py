"""从仓库根目录核对 G2 开发矩阵的原始输入、Scope 和已归档业务数值。

只用标准库。未导入生产或参考计算逻辑，未使用 Fixture 的 expected。
默认读取 reference/g2/observations.jsonl，也可指定新一轮 JSONL 或逐例 JSON 目录。
本脚本只检查开发观测已保存的字段，报告和 SQL 的真伪由原始运行证据另行验证。
"""

import argparse
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

FIXTURES = Path("tests/fixtures/order_boundaries")
FILES = {
    3: "09_unknown_category_preserved.json",
    5: "03_duplicate_orders.json",
    6: "10_missing_product_join_blocks.json",
    7: "01_maturity_watermark.json",
}
CHANNEL = "11_single_region_channel_grouping.json"
COMPLETED = {1, 2, 3, 4, 13, 14, 18, 22}
WINDOWS = ("baseline", "current")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def utc(value):
    return instant(value).astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def channel_probe(data):
    """G208 探针对照。基期 500 个渠道，当前期 501 个，两个时间窗各一笔合格退款。"""
    data.update(orders=[], refunds=[])
    data["dimensions"]["channels"] = []
    for i in range(1001):
        paid = data["context"]["windows"][WINDOWS[int(i >= 500)]]["start"]
        order, channel = f"probe_order_{i:04}", f"probe_channel_{i:04}"
        data["dimensions"]["channels"].append({"channel_id": channel, "label": None})
        data["orders"].append(
            {
                "order_id": order,
                "source_row_id": f"order_source_{i}",
                "product_id": "product_book",
                "paid_at": paid,
                "is_payment_valid": True,
                "channel_id": channel,
                "region_id": "region_northwest",
            }
        )
        if i in (0, 500):
            data["refunds"].append(
                {
                    "refund_id": f"probe_refund_{i}",
                    "source_row_id": f"refund_source_{i}",
                    "order_id": order,
                    "refund_at": paid,
                    "status": "success",
                }
            )


def rederive_input(index, snapshot_id):
    """按矩阵及装载约定独立构造。仅快照 ID 是本次随机签发值。"""
    path = FIXTURES / FILES.get(index, CHANNEL)
    fixture = json.loads(path.read_bytes())
    data = fixture["input"]
    ctx = data["context"]
    if index == 1:
        ctx["filters"] = {"region_ids": []}
    elif index == 3:
        ctx["dimensions"] = ["category"]
    elif index in (4, 20):
        ctx["dimensions"] = ["category", "channel", "region"]
    elif index == 7:
        variant = next(v for v in fixture["variants"] if v["variant_id"] == "A3-01-IMMATURE")
        for field, value in variant["input_overrides"].items():
            parent = data
            *prefix, name = field.split(".")
            for key in prefix:
                parent = parent[key]
            parent[name] = value
        ctx["watermark"]["refunds_through"] = "2026-09-15T00:00:00Z"
    elif index not in (5, 6):
        ctx["dimensions"] = ["channel"]
    if index == 8:
        channel_probe(data)
    binding = {"domain_id": "domain_m02_b" if index == 2 else "domain_m02_a", "snapshot_id": snapshot_id}
    ctx.update(binding)
    for relation, rows in data["dimensions"].items():
        for pos, row in enumerate(rows, 1):
            row.setdefault("source_row_id", f"synthetic:{relation}:{pos}")
            row.update(binding)
    for row in data["orders"] + data["refunds"]:
        row.update(binding)
    return path, data


def check_scope(scope, data):
    ctx = data["context"]
    snapshot_hash = digest(data)
    require(snapshot_hash == scope["snapshot_hash"], "原始快照摘要不符")
    payload = {
        **ctx,
        "dimensions": ctx.get("dimensions", []),
        "schema_version": "1.2",
        "metric_version": "r0-test-metric",
        "windows": [{k: utc(v) for k, v in ctx["windows"][side].items()} for side in WINDOWS],
        "as_of": utc(ctx["as_of"]),
        "watermark": {k: utc(v) for k, v in ctx["watermark"].items()},
        "knowledge_snapshot_id": "r0_test_knowledge",
        "knowledge_snapshot_hash": "a" * 64,
        "snapshot_hash": snapshot_hash,
    }
    require(scope["scope_version"] == 1 and digest(payload) == scope["scope_hash"], "Scope 版本或摘要不符")
    for field in ("domain_id", "metric_id", "metric_version", "filters", "dimensions"):
        require(scope[field] == payload[field], f"Scope 字段不符 {field}")


def decomposition(rows, counts):
    terms = {}
    for key in {k for _, k in rows}:
        n0, u0 = rows.get((0, key), (0, 0))
        n1, u1 = rows.get((1, key), (0, 0))
        if n0 == 0:
            terms[key, "entry"] = Fraction(u1, counts[1][0])
        elif n1 == 0:
            terms[key, "exit"] = Fraction(-u0, counts[0][0])
        else:
            r0, r1 = Fraction(u0, n0), Fraction(u1, n1)
            w0, w1 = Fraction(n0, counts[0][0]), Fraction(n1, counts[1][0])
            terms[key, "within"] = (w0 + w1) * (r1 - r0) / 2
            terms[key, "structure"] = (w1 - w0) * (r0 + r1) / 2
    return terms


def check_completed(path, data, result):
    require(
        result["source"] == path.name and result["sha256"] == sha256(path.read_bytes()).hexdigest(),
        "输入文件版本不符",
    )
    ctx = data["context"]
    dimensions = ctx.get("dimensions", [])
    products = {p["product_id"]: p["category_id"] or "__unknown__" for p in data["dimensions"]["products"]}
    groups = {d: defaultdict(lambda: [0, 0]) for d in dimensions}
    regions = ctx["filters"]["region_ids"]
    cutoff = instant(ctx["as_of"])
    counts = []
    for i, side in enumerate(WINDOWS):
        window = ctx["windows"][side]
        start, end = instant(window["start"]), instant(window["end"])
        n = u = 0
        for order in data["orders"]:
            if not order["is_payment_valid"] or (regions and order["region_id"] not in regions):
                continue
            paid = instant(order["paid_at"])
            if not start <= paid < end:
                continue
            finish = paid + timedelta(seconds=604800)
            require(
                finish <= cutoff
                and finish <= instant(ctx["watermark"]["refunds_through"])
                and end <= instant(ctx["watermark"]["payments_through"]),
                "成熟度或水位不足",
            )
            refunded = any(
                r["order_id"] == order["order_id"]
                and r["status"] == "success"
                and paid <= instant(r["refund_at"]) <= finish
                for r in data["refunds"]
            )
            n += 1
            u += refunded
            for dim in dimensions:
                key = products[order["product_id"]] if dim == "category" else order[dim + "_id"]
                row = groups[dim][i, key]
                row[0] += 1
                row[1] += refunded
        counts.append([n, u])
    require(counts == result["counts"], "订单或退款订单计数不符")
    require(dimensions == sorted(result["dimensions"]), "分组维度与登记不符")
    delta = Fraction(counts[1][1], counts[1][0]) - Fraction(counts[0][1], counts[0][0])
    require(delta == Fraction(result["delta"]), "总体变化不符")
    row_count = term_count = 0
    for dim, rows in groups.items():
        actual = result["dimensions"][dim]
        require(sorted([w, k, *r] for (w, k), r in rows.items()) == sorted(actual["rows"]), f"{dim} 组窗不符")
        terms = decomposition(rows, counts)
        observed = {(k, t): Fraction(v) for k, t, v in actual["contributions"]}
        require(terms == observed and len(terms) == len(actual["contributions"]), f"{dim} 贡献不符")
        require(sum(terms.values()) == delta and Fraction(actual["residual"]) == 0, f"{dim} 残差不符")
        row_count += len(rows)
        term_count += len(terms)
    return row_count, term_count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, default=Path("reference/g2/observations.jsonl"))
    source = parser.parse_args().source
    if source.is_dir():
        records = [json.loads(p.read_bytes()) for p in sorted(source.glob("G2*.json"))]
    else:
        records = [json.loads(line) for line in source.read_bytes().splitlines()]
    require(len(records) == 24, "应有 24 条观测")
    scope_count = completed = groups = contributions = 0
    for index, record in enumerate(records, 1):
        key = f"G2{index:02}"
        try:
            require(record["case_id"] == key, "案例标识或顺序不符")
            require((record["status"] == "completed") == (index in COMPLETED), "完成状态不符")
            scope = record["scope"]
            if index == 21:
                require(scope is None and not record["calls"], "冻结前取消应为空 Scope 且零调用")
                continue
            path, data = rederive_input(index, scope["snapshot_id"])
            check_scope(scope, data)
            scope_count += 1
            if index in COMPLETED:
                row_count, term_count = check_completed(path, data, record["verified"])
                completed += 1
                groups += row_count
                contributions += term_count
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            raise SystemExit(f"{key} 核对失败，{exc}") from exc
    print(
        f"快照与 Scope {scope_count} 组匹配，G221 空口径。完成 {completed} 例，"
        f"{2 * completed} 窗，{groups} 条组窗、{contributions} 项贡献与残差均相符。"
    )


if __name__ == "__main__":
    main()
