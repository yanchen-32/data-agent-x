"""T05 开发候选。只用登记计数生成合成订单和两条替换路径的独立标签。"""

import csv
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "reference/t05"
MATRIX = DIRECTORY / "matrix.csv"
LABELS = DIRECTORY / "labels.json"
WINDOWS = ("baseline", "current")


def cases():
    return list(csv.DictReader(MATRIX.read_text(encoding="utf-8").splitlines()))


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def counts(case, window):
    result = {}
    for token in case[window].split():
        gid, pair = token.split("=")
        n, u = map(int, pair.split("/"))
        if gid in result or not 0 <= u <= n or not n:
            raise ValueError(f"{case['case_id']} {window} 组键或计数无效")
        result[gid] = n, u
    return result


def make_input(case):
    dimension = case["dimension"]
    scope = dict(domain_id="domain_m02_a", snapshot_id=case["case_id"])
    context = dict(**scope, metric_id="refund_rate_order_horizon", horizon_seconds=604800,
                   business_timezone="UTC", as_of="2026-09-23T00:00:00Z",
                   windows=dict(baseline=dict(start="2026-09-01T00:00:00Z", end="2026-09-08T00:00:00Z"),
                                current=dict(start="2026-09-08T00:00:00Z", end="2026-09-15T00:00:00Z")),
                   watermark=dict(payments_through="2026-09-15T00:00:00Z", refunds_through="2026-09-23T00:00:00Z"),
                   dimensions=[dimension], filters=dict(region_ids=[]))
    ids = sorted(counts(case, "baseline").keys() | counts(case, "current").keys())

    def catalog(name):
        return [{**scope, name + "_id": gid, "label": gid} for gid in (ids if dimension == name else ["fixed"])
                if gid != "__unknown__"]

    categories = ids if dimension == "category" else ["fixed"]
    products = [dict(**scope, product_id="p_" + gid, category_id=None if gid == "__unknown__" else gid)
                for gid in categories]
    dimensions = dict(products=products, categories=catalog("category"), regions=catalog("region"),
                      channels=catalog("channel"))
    orders, refunds = [], []
    for window, day in zip(WINDOWS, (2, 9), strict=True):
        for gid, (n, u) in counts(case, window).items():
            for pos in range(n):
                oid = f"{case['case_id']}-{window}-{gid}-{pos}"
                orders.append(dict(**scope, source_row_id="o-" + oid, order_id=oid,
                                   product_id="p_" + (gid if dimension == "category" else "fixed"),
                                   region_id=gid if dimension == "region" else "fixed",
                                   channel_id=gid if dimension == "channel" else "fixed",
                                   paid_at=f"2026-09-{day:02}T00:00:00Z", is_payment_valid=True))
                if pos < u:
                    refunds.append(dict(**scope, source_row_id="r-" + oid, order_id=oid, refund_id="refund-" + oid,
                                        refund_at=f"2026-09-{day+1:02}T00:00:00Z", status="success"))
    return dict(context=context, dimensions=dimensions, orders=orders, refunds=refunds)


def independent_label(case):
    """从登记计数直接算加权率，分别经两种中间状态归因。"""
    totals, groups = {}, {}
    for window in WINDOWS:
        rows = counts(case, window)
        n, u = map(sum, zip(*rows.values()))
        totals[window] = dict(N=n, U=u, rate=Fraction(u, n))
        for gid, (paid, refunded) in rows.items():
            groups.setdefault(gid, {})[window] = dict(N=paid, U=refunded, weight=Fraction(paid, n),
                                                      rate=Fraction(refunded, paid), weighted_rate=Fraction(refunded, n))
    for gid, windows in groups.items():
        b, c = windows.get("baseline"), windows.get("current")
        net = (c["weighted_rate"] if c else Fraction()) - (b["weighted_rate"] if b else Fraction())
        if b and c:
            kind = "shared"
            first = b["weight"] * c["rate"] - b["weighted_rate"]
            last = c["weighted_rate"] - c["weight"] * b["rate"]
            within = (first + last) / 2
            terms = dict(within=within, structure=net - within)
        else:
            kind = "entry" if c else "exit"
            terms = {kind: net}
        groups[gid] = dict(lifecycle=kind, windows=windows, contributions=terms, net_contribution=net)
    baseline = totals["baseline"]["rate"]
    delta = totals["current"]["rate"] - baseline
    total = sum((g["net_contribution"] for g in groups.values()), Fraction())
    return dict(dimension=case["dimension"], unit="ratio", totals=totals, groups=groups,
                absolute_change_ratio=delta, relative_change=delta / baseline if baseline else None,
                contribution_sum=total, residual=delta-total)


def packet():
    return dict(split="development", formal=False, matrix_sha256=sha256(MATRIX.read_bytes()).hexdigest(),
                cases=[dict(case_id=c["case_id"], input_sha256=digest(make_input(c)),
                            expected=independent_label(c)) for c in cases()])


if __name__ == "__main__":
    with LABELS.open("x", encoding="utf-8") as stream:
        json.dump(packet(), stream, ensure_ascii=False, default=str, indent=2)
        stream.write("\n")
