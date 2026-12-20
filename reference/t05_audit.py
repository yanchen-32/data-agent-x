"""离线核对 T05 开发输入的来源及数值等价关系，不调用生产查询。"""

import csv
from fractions import Fraction
from io import StringIO
import json
from math import gcd

from reference.t05_cases import DIRECTORY, LABELS, ROOT, WINDOWS, cases, counts, digest, make_input

REVIEW = DIRECTORY / "independence.csv"


def shape(windows, scale):
    """保留同组跨窗配对及缺席，忽略维度名、展示名和 ID。"""
    before, after = windows
    factors = [sum(n for n, _ in w.values()) for w in windows]
    if scale == "global":
        factors = [gcd(*factors)] * 2
    elif scale == "exact":
        factors = [1, 1]
    elif scale != "window":
        raise ValueError(scale)
    return tuple(sorted(tuple(Fraction(value, factor)
                              for w, factor in zip(windows, factors, strict=True)
                              for value in w.get(gid, (0, 0)))
                        for gid in before.keys() | after.keys()))


def relation(left, right):
    for mode, label in (("exact", "同计数"), ("global", "整体等比"), ("window", "逐窗等比")):
        key = shape(left, mode)
        for candidate, direction in ((right, "同向"), (right[::-1], "反转")):
            if key == shape(candidate, mode):
                return direction + label
    return None


def historical():
    # B05、B06 及全换组控制的计数来自已归档的用例定义，未重新执行。
    controls = {
        "B04": ({"a": (1, 0)}, {"a": (1, 0)}),
        "B05": ({"a": (2, 0), "b": (2, 2)}, {"a": (1, 0), "c": (3, 2)}),
        "B06": ({"a": (2, 0), "b": (2, 0)}, {"a": (1, 1), "c": (3, 0)}),
        "SRS-4.3": ({"a": (80, 8), "b": (20, 8)}, {"a": (60, 6), "b": (40, 16)}),
        "全量换组": ({"a": (2, 0), "b": (2, 0)}, {"c": (1, 1), "d": (3, 3)}),
    }
    for key, name in (("B01", "07_same_label_distinct_category_ids"),
                      ("B02", "09_unknown_category_preserved"),
                      ("B03", "11_single_region_channel_grouping"),
                      ("A3-08v2", "08_category_entry_exit")):
        path = ROOT / f"tests/fixtures/order_boundaries/{name}.json"
        rows = json.loads(path.read_bytes())["expected"]["aggregate_rows"]
        controls[key] = tuple({r["group_id"]: (r["paid_orders"], r["refunded_orders"])
                               for r in rows if r["dimension_id"] and r["window_index"] == i} for i in (0, 1))
    return controls


def review():
    registered = cases()
    labels = json.loads(LABELS.read_bytes())
    runs = json.loads((DIRECTORY / "observations.json").read_bytes())
    for packet in (labels, runs):
        if packet["split"] != "development" or packet["formal"] is not False:
            raise ValueError("只审查开发候选")
    inputs = {c["case_id"]: tuple(counts(c, w) for w in WINDOWS) for c in registered}
    if len(inputs) != len(registered):
        raise ValueError("案例 ID 重复")
    comparisons = inputs | historical()
    out = StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(("case_id", "来源", "生成函数", "机制", "维度", "情景", "同机制案例", "数值派生筛查",
                     "来源关系", "正式资格", "判定依据", "input_sha256"))
    for i, (case, label, run) in enumerate(zip(registered, labels["cases"], runs["observations"], strict=True), 2):
        key = case["case_id"]
        fingerprint = digest(make_input(case))
        if any(p["case_id"] != key or p["input_sha256"] != fingerprint for p in (label, run)):
            raise ValueError(f"{key} 输入绑定不一致")
        peers = [c["case_id"] for c in registered if c["mechanism"] == case["mechanism"] and c != case]
        hits = [f"{other}({kind})" for other, windows in comparisons.items()
                if other != key and (kind := relation(inputs[key], windows))]
        writer.writerow((key, f"matrix.csv#L{i}", "t05_cases.make_input", case["mechanism"], case["dimension"],
                         case["scenario"], "|".join(peers), "|".join(hits) or "未命中",
                         "登记计数展开，未登记上游业务事件", "仅开发，正式不计",
                         "开发标签已公开，未封存为正式样本", fingerprint))
    return out.getvalue()


if __name__ == "__main__":
    content = review()
    if REVIEW.exists():
        if REVIEW.read_text(encoding="utf-8") != content:
            raise SystemExit("审查结果发生变化，请核查原始输入与归档")
    else:
        with REVIEW.open("x", encoding="utf-8", newline="") as output:
            output.write(content)
    print(f"核对 {len(cases())} 例开发候选，历史对照 {len(historical())} 例")
