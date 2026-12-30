"""仅用标准库复核 G3 开发观测，不启动数据库、应用或模型。"""

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from uuid import UUID

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MARKERS = ("IMPORT", "CHECK", "FLOW", "CANCEL", "RUN")


def digest(value):
    body = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return sha256(body.encode()).hexdigest()


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def check_import(receipts):
    base = ROOT / "examples/knowledge"
    manifest = json.loads((base / "manifest.json").read_bytes())
    (doc,) = manifest["documents"]
    raw = (base / doc.pop("path")).read_bytes()
    require(sha256(raw).hexdigest() == doc.pop("sha256"), "样例原文指纹不符")
    instant = datetime.fromisoformat(doc["valid_from"].replace("Z", "+00:00")).astimezone(timezone.utc)
    doc.update(
        text=raw.decode(),
        valid_from=instant.isoformat(timespec="microseconds").replace("+00:00", "Z"),
    )
    key = manifest["snapshot_id"]
    for row, status in zip(receipts, ("staged", "approved"), strict=True):
        expected = digest([key, [digest(dict(doc, status=status))]])
        require(
            row
            == {
                "status": status,
                "domain_id": manifest["domain_id"],
                "snapshot_id": key,
                "snapshot_hash": expected,
            },
            "导入或审批回执不符",
        )
    return doc


def check_tasks(rows):
    tasks = {r["task_id"]: r for r in rows}
    require(
        len(tasks) == len(rows) == len({r["case"] for r in rows}) == 32,
        "调查缺例或重复",
    )
    expected = {
        "completed": 13,
        "insufficient_evidence": 8,
        "failed": 5,
        "budget_exceeded": 3,
        "cancelled": 3,
    }
    require(Counter(r["status"] for r in rows) == expected, "终态分布不符")
    calls = set()
    for r in rows:
        UUID(r["task_id"])
        b = r["budget"]
        for name in ("scope_hash", "knowledge_snapshot_hash", "config_hash"):
            require(re.fullmatch("[0-9a-f]{64}", r[name]), "缺少范围或配置绑定")
        for key, name, outcome in r["calls"]:
            UUID(key)
            require(
                name
                in {
                    "quality.check",
                    "sql.query",
                    "analysis.run",
                    "knowledge.search",
                    "planner",
                },
                "未登记的调用",
            )
            require(
                key not in calls and outcome in ("returned", "error", "abandoned"),
                "调用重复或未结算",
            )
            calls.add(key)
        models = sum(name == "planner" for _, name, _ in r["calls"])
        require(
            models == b["model_calls_sent"] <= 8
            and len(r["calls"]) - models == b["tool_calls_sent"] <= 12,
            "实际调用与账本不一致",
        )
        require(
            0 <= b["input_tokens_estimated"] <= 20000
            and b["output_tokens_requested_cap"] == 500 * models,
            "模型预留不符",
        )
        require(
            not (b["input_tokens_pending"] or b["output_tokens_pending"]),
            "终态存在未决用量",
        )
        require(
            len(set(r["refs"])) == len(r["refs"]) and 0 <= r["claims"] <= 100,
            "重复引用或报告超限",
        )
        if r["status"] == "completed":
            require(not r["reason"] and r["claims"] and r["refs"], "成功报告缺少依据")
        else:
            require(r["reason"] and not r["claims"], "阻断结果含正式声明")
            if r["reason"] != "DATA_NOT_COMPARABLE":
                require(not r["refs"], "公开了未提交的引用")
    return tasks


def expected_terms(counts):
    """从归档的原始组窗 N/U 复算两个窗口间的对称分解。"""
    terms = {}
    for group in {key for _, key in counts}:
        if (0, group) not in counts:
            terms[group, "entry"] = Fraction(counts[1, group][1], 4)
        elif (1, group) not in counts:
            terms[group, "exit"] = Fraction(-counts[0, group][1], 3)
        else:
            n0, u0 = counts[0, group]
            n1, u1 = counts[1, group]
            w0, w1 = Fraction(n0, 3), Fraction(n1, 4)
            p0, p1 = Fraction(u0, n0), Fraction(u1, n1)
            terms[group, "within"] = (w0 + w1) * (p1 - p0) / 2
            terms[group, "structure"] = (p0 + p1) * (w1 - w0) / 2
    return terms


def knowledge_hash(flow, task, doc):
    """以样例原文、任务和归档来源摘要重建公开对象，不读取数据库私有字段。"""
    return digest(
        {
            "schema_version": "1.2",
            "kind": "knowledge",
            "complete": True,
            "evidence_id": flow["evidence_id"],
            "task_id": task["task_id"],
            "domain_id": doc["domain_id"],
            "scope_hash": task["scope_hash"],
            "scope_version": 1,
            "source": flow["source"],
            "upstream_ids": [],
            "payload": {
                "document_id": doc["document_id"],
                "document_version": doc["document_version"],
                "valid_from": doc["valid_from"],
                "valid_to": doc["valid_to"],
                "position": f"0:{len(doc['text'])}",
                "quote": doc["text"],
            },
        }
    )


def check_flows(rows, tasks, doc):
    variants = set()
    fixture = ROOT / "tests/fixtures/order_boundaries/11_single_region_channel_grouping.json"
    for flow in rows:
        t = tasks[flow["task_id"]]
        dims = sorted(flow["dimensions"])
        variants.add((tuple(dims), flow["planner"]))
        tools = [c for c in t["calls"] if c[1] != "planner"]
        require(
            t["clock"] == "system"
            and t["status"] == flow["status"] == "completed"
            and t["dimensions"] == dims,
            "主链口径或状态不符",
        )
        require(
            len(tools) == flow["tools"] == flow["refs"] == len(t["refs"]) == 3 + 2 * len(dims)
            and t["budget"]["model_calls_sent"]
            == flow["models"]
            == (2 + 2 * len(dims) if flow["planner"] else 0),
            "主链次数不符",
        )
        require(
            tools[-1] == [flow["call_id"], "knowledge.search", "returned"]
            and flow["evidence_id"] == t["refs"][-1]
            and flow["claims"] == t["claims"],
            "引文关联不符",
        )
        require(
            flow["request_hash"]
            == digest({"scope_hash": t["scope_hash"], "top_k": 5, "query": "西北渠道退款规则"})
            and t["knowledge_snapshot_hash"]
            == digest([t["knowledge_snapshot_id"], [digest(dict(doc, status="approved"))]])
            and flow["source"]["source_id"] == doc["source"]
            and flow["document_id"] == doc["document_id"]
            and flow["source"]["version"] == doc["document_version"]
            and flow["position"] == f"0:{len(doc['text'])}"
            and flow["quote_hash"] == digest(doc["text"]),
            "规则来源、位置或原文不符",
        )
        require(
            t["domain_id"] == doc["domain_id"]
            and re.fullmatch("[0-9a-f]{64}", flow["source"]["content_hash"])
            and flow["content_hash"] == knowledge_hash(flow, t, doc),
            "公开引文与任务或来源摘要不符",
        )
        data = flow["oracle"]
        require(
            sha256(fixture.read_bytes()).hexdigest() == data["sha256"]
            and data["source"] == fixture.name,
            "输入来源不符",
        )
        require(
            data["counts"] == flow["counts"] == [[3, 1], [4, 3]]
            and data["delta"] == "5/12"
            and sorted(data["dimensions"]) == dims,
            "双窗或维度不符",
        )
        for d in data["dimensions"].values():
            counts = {(w, g): (n, u) for w, g, n, u in d["rows"]}
            require(
                len(counts) == len(d["rows"])
                and all(w in (0, 1) and n > 0 and 0 <= u <= n for (w, _), (n, u) in counts.items()),
                "组窗重复或计数非法",
            )
            for window, (n, u) in enumerate(data["counts"]):
                pairs = [pair for (w, _), pair in counts.items() if w == window]
                require(
                    [sum(col) for col in zip(*pairs, strict=True)] == [n, u],
                    "组窗计数不守恒",
                )
            contributions = {(g, kind): Fraction(v) for g, kind, v in d["contributions"]}
            require(
                len(contributions) == len(d["contributions"])
                and contributions == expected_terms(counts)
                and sum(contributions.values()) == Fraction(5, 12)
                and Fraction(d["residual"]) == 0,
                "贡献不守恒",
            )
    require(
        len(rows) == 6
        and variants
        == {
            (d, m) for d in ((), ("channel",), ("category", "channel", "region")) for m in (True, False)
        },
        "主链不全",
    )


def check_runs(rows):
    runs = defaultdict(list)
    ids = set()
    for r in rows:
        UUID(r["run_id"])
        UUID(r["task_id"])
        runs[r["run_id"]].append(r)
        for model in r["models"]:
            key, usage = model["call_id"], model["usage"]
            UUID(key)
            require(
                key not in ids
                and model["estimate"] > 0
                and model["cap"] == 500
                and usage["currency"] == "USD"
                and usage["price_config_id"] == "synthetic-rates",
                "模拟价目不符或重复计量",
            )
            ids.add(key)
            if usage["status"] == "known":
                inputs, outputs = usage["input_tokens"], usage["output_tokens"]
                require(
                    all(type(v) is int and v >= 0 for v in (inputs, outputs)),
                    "已知用量错误",
                )
            else:
                require(
                    usage["status"] == "unknown"
                    and usage["input_tokens"] is usage["output_tokens"] is None,
                    "未知用量错误",
                )
                inputs, outputs = model["estimate"], model["cap"]
            require(
                Fraction(usage["estimated_cost"]) == Fraction(inputs + 2 * outputs, 400000),
                "估算金额不一致",
            )
    require(
        len(rows) == len({r["task_id"] for r in rows}) == 15 and len(runs) == 8,
        "计费测试缺例或重复",
    )
    require(len({r["case"] for r in rows}) == 8, "模拟计量用例不全")
    stops = Counter(r["reason"] for r in rows if r["status"] == "budget_exceeded")
    require(
        stops == {"RUN_CALL_LIMIT": 2, "RUN_COST_LIMIT": 3, "ESTIMATE_EXCEEDED": 2},
        "停发原因不符",
    )
    for group in runs.values():
        require(
            sum(len(r["models"]) for r in group) == 1
            and all(r["limits"] == group[0]["limits"] and r["case"] == group[0]["case"] for r in group),
            "同轮重发或计量配置变化",
        )
        if group[0]["case"].startswith("test_stopped_across_tasks_and_restart["):
            first, second = group
            require(
                first["status"] == "completed"
                and first["models"]
                and second["status"] == "budget_exceeded"
                and not second["models"]
                and first["case"].endswith(f"-{second['reason']}]"),
                "重启后的停发请求或原因不符",
            )


def check(observations):
    require(set(observations) == set(MARKERS), "观测类别不全")
    (receipts,) = observations["IMPORT"]
    doc = check_import(receipts)
    tasks = check_tasks(observations["CHECK"])
    check_flows(observations["FLOW"], tasks, doc)
    check_runs(observations["RUN"])
    cancels = observations["CANCEL"]
    require(sorted(c["phase"] for c in cancels) == ["search", "verify"], "取消阶段不全")
    for c in cancels:
        require(
            tasks[c["task_id"]]["reason"] == "USER_CANCELLED"
            and tasks[c["task_id"]]["case"]
            == f"test_cancel_waiting_catalog_read_without_releasing_table_lock[{c['phase']}]"
            and 0 <= c["closed_ms"] <= 2000
            and c["closed_ms"] <= c["exited_ms"] <= 5000,
            "取消回执不符",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, help="隔离回归的 pytest -s 输出")
    parser.add_argument("--output", type=Path, help="仅在复核通过时独占创建观测文件")
    args = parser.parse_args()
    if args.log:
        observations = {name: [] for name in MARKERS}
        for line in args.log.read_text(encoding="utf-8").splitlines():
            if match := re.search(r"G3_(IMPORT|CHECK|FLOW|CANCEL|RUN) (.+)$", line):
                observations[match[1]].append(json.loads(match[2]))
    else:
        observations = json.loads((HERE / "observations.json").read_bytes())
    check(observations)
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(observations, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
    print("导入与审批回执、32 项调查、6 条主链、2 处锁等待取消和 8 轮模拟计量复核通过。")


if __name__ == "__main__":
    main()
