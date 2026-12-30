"""只读复核 G2 开发观测。仅用标准库，不调用生产逻辑或更新预期。"""

import argparse
import csv
import json
import re
from collections import Counter
from datetime import datetime
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from uuid import UUID

HERE = Path(__file__).resolve().parent
MATRIX = HERE / "matrix.csv"
DIGEST = "0bd4ea5fc4b15c090ff275ce5548110325345927c46e8d06c69ccaebec7a1802"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def check_hash(value):
    require(re.fullmatch("[0-9a-f]{64}", value), "摘要格式错误")


def check_result(row, label):
    result = row["verified"]
    require(
        0 <= row["claim_count"] <= 100 and (row["claim_count"] > 0) == (row["status"] == "completed"),
        "断言发布与终态不符",
    )
    if row["status"] == "insufficient_evidence":
        require(label["核验要点"] in result["reasons"], "阻断原因不符")
        require(all(c["name"] != "analysis.run" for c in row["calls"]), "阻断后运行了分析")
    if row["status"] != "completed":
        return
    fixtures = HERE.parents[1] / "tests/fixtures/order_boundaries"
    source = fixtures / Path(result["source"]).name
    require(sha256(source.read_bytes()).hexdigest() == result["sha256"], "参考输入已变化")
    (n0, u0), (n1, u1) = result["counts"]
    delta = Fraction(u1, n1) - Fraction(u0, n0)
    require(delta == Fraction(result["delta"]), "总体变化不符")
    require(sorted(result["dimensions"]) == row["scope"]["dimensions"], "分组维度缺失")
    for group in result["dimensions"].values():
        for i, totals in enumerate(result["counts"]):
            rows = [r for r in group["rows"] if r[0] == i]
            require(len({r[1] for r in rows}) == len(rows), "组键重复")
            require([sum(r[j] for r in rows) for j in (2, 3)] == totals, "分组计数不守恒")
        net = sum(Fraction(t[2]) for t in group["contributions"])
        require(delta - net == Fraction(group["residual"]) == 0, "贡献不守恒")


def check_budget(row, label):
    b = row["budget"]
    models = [c for c in row["calls"] if c["name"] == "planner"]
    require(len(models) == b["model_calls_sent"] == int(label["模型次数"]) <= 8, "模型次数不符")
    require(
        len(row["calls"]) - len(models) == b["tool_calls_sent"] == int(label["工具次数"]) <= 12,
        "工具次数不符",
    )
    require(b["semantic_repairs"] == int(label["语义修正"]) <= 2, "语义修正次数不符")
    require(b["active_elapsed_ms"] == row["timing"]["active_execution_ms"], "活动时间不符")
    require(all(c["usage"] in ("unknown", "known") for c in models), "存在未结算调用")
    for side, field, total, limit in (
        ("input", "estimate", "input_tokens_estimated", 20000),
        ("output", "cap", "output_tokens_requested_cap", 4000),
    ):
        require(sum(c[field] for c in models) == b[total] <= limit, "累计预留不符")
        known = sum(c[side] for c in models if c["usage"] == "known")
        unknown = sum(c[field] for c in models if c["usage"] == "unknown")
        require(known == b[f"{side}_tokens_known"] and not b[f"{side}_tokens_pending"], "已知用量不符")
        require(unknown == b[f"{side}_tokens_unknown_reserved"], "未知用量占额不符")
    excess = any(c.get("input", 0) > c["estimate"] or c.get("output", 0) > c["cap"] for c in models)
    status = "known"
    if not models:
        status = "not_applicable"
    elif excess:
        status = "estimate_exceeded"
    elif any(c["usage"] == "unknown" for c in models):
        status = "unknown"
    require(status == b["usage_reconciliation_status"], "用量状态不符")
    if row["case_id"] == "G222":
        timing = row["timing"]
        require((timing["queue_wait_ms"], timing["clarification_wait_ms"]) == (5000, 4000), "重入时钟不符")
    if row["case_id"] == "G223":
        require(
            row["aborts"] == 1
            and row["late_call_id"] == models[-1]["call_id"]
            and 0 <= row["gate_ms"] <= 2000
            and row["gate_ms"] <= row["local_ms"] <= 5000
            and models[-1]["usage"] == "unknown"
            and min(row["observed_usage"]) > 0,
            "取消或迟到记录不符",
        )
    if row["case_id"] == "G224":
        require(
            row["interrupted_worker_exit"] == 23
            and row["pending_before_restart"] == b["output_tokens_unknown_reserved"] == 500,
            "重启前后占额不符",
        )


def check_chain(row, seen):
    def unique(value):
        require(str(UUID(value)) == value and value not in seen, "身份格式错误或重复")
        seen.add(value)

    unique(row["task_id"])
    unique(row["report_id"])
    check_hash(row["report_sha256"])
    check_hash(row["config_hash"])
    scope = row["scope"]
    if scope:
        check_hash(scope["scope_hash"])
        check_hash(scope["snapshot_hash"])
    else:
        require(not row["calls"] and not row["public_refs"], "无口径任务携带调用或引用")
    attempts, evidence, queries = Counter(), [], []
    quality = action = None
    for call in row["calls"]:
        unique(call["call_id"])
        logical = call["logical_operation_id"]
        attempts[logical] += 1
        require(attempts[logical] == call["attempt"] <= 3, "尝试编号不连续或超限")
        start, end = (
            datetime.fromisoformat(call[k].replace("Z", "+00:00")) for k in ("dispatch_at", "deadline")
        )
        require(start < end and call["duration_ms"] >= 0, "派发时间不符")
        if call["name"] == "planner":
            check_hash(call["request_hash"])
            action = call
            continue
        key = call.get("evidence_id")
        if key:
            unique(key)
            check_hash(call["content_hash"])
            evidence.append(key)
        if call["name"] == "quality.check":
            quality, queries = call, []
            require(call["checked_snapshot_hash"] == scope["snapshot_hash"], "质量快照不符")
            require(not call.get("parents"), "质量证据存在上游")
        elif call["name"] == "sql.query":
            unique(call["query_id"])
            check_hash(call["executed_sql_hash"])
            check_hash(call["parameters_sha256"])
            require(quality and (end - start).total_seconds() <= 10, "查询缺少质量检查或超时限额有误")
            require(
                0 <= call["probed_row_count"] <= 1001
                and call["row_count"] == min(1000, call["probed_row_count"])
                and call["truncated"] == (call["probed_row_count"] == 1001),
                "行数探针不符",
            )
            if call["template_id"] == "cohort_totals":
                require(
                    not queries and call.get("quality_call_id", quality["call_id"]) == quality["call_id"],
                    "总体调用来源不符",
                )
            else:
                require(
                    call["template_id"] == "cohort_by_dimension"
                    and len(queries) == 1
                    and action["decision"] == "sql.query"
                    and action["dimension"] == call["dimension"],
                    "分组调用与决策不符",
                )
            if key:
                require(call["parents"] == [quality["evidence_id"]], "查询上游不符")
                queries.append(key)
        else:
            unique(call["analysis_id"])
            require(
                call["name"] == action["decision"] == "analysis.run"
                and len(queries) == 2
                and call["parents"] == action["input_evidence_ids"] == queries,
                "分析引用不符",
            )
    public = evidence if row["status"] in ("completed", "insufficient_evidence") else []
    require(public == row["public_refs"], "公开引用和终态不符")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, help="本次运行生成的独立 JSON 目录")
    parser.add_argument("--output", type=Path, help="全部通过后另存为新 JSONL 文件，不覆盖已有文件")
    args = parser.parse_args()
    require(sha256(MATRIX.read_bytes()).hexdigest() == DIGEST, "登记矩阵已变化")
    with MATRIX.open(encoding="utf-8") as stream:
        labels = list(csv.DictReader(stream))
    if args.directory:
        files = sorted(args.directory.glob("*.json"))
        require([p.stem for p in files] == [r["id"] for r in labels], "观测文件不全或多余")
        rows = [json.loads(p.read_bytes()) for p in files]
    else:
        rows = [json.loads(line) for line in (HERE / "observations.jsonl").read_bytes().splitlines()]
    require(len(rows) == len(labels) == 24, "观测数不符")
    seen = set()
    for row, label in zip(rows, labels, strict=True):
        try:
            require(row["case_id"] == label["id"], "案例标识或顺序错误")
            require(
                row["status"] == label["预期终态"] and (row["reason_code"] or "") == label["原因"],
                "终态或原因不符",
            )
            require(len(row["public_refs"]) == int(label["公开引用数"]), "公开引用数不符")
            check_budget(row, label)
            check_chain(row, seen)
            check_result(row, label)
        except (ValueError, KeyError, IndexError, TypeError, ZeroDivisionError) as exc:
            raise SystemExit(f"{label['id']} 核验失败，{exc}") from exc
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            for row in rows:
                stream.write(
                    json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n"
                )
    print("24/24 与登记矩阵一致", dict(Counter(r["status"] for r in rows)))


if __name__ == "__main__":
    main()
