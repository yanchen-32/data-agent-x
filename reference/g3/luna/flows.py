"""隔离库联调的执行和核验。所有数据库、授权、工具、证据和 HTTP 操作沿用原调查。"""

import json
from pathlib import Path

from test_g2_integration import _oracle
from test_g3_investigation import RULE, _register, _run, install_channel_probe

from dataagentx.evidence_store import fingerprint
from dataagentx.http_contract import validate
from dataagentx.runtime_accounting import Clock

from .receipts import DimensionRelay

HERE = Path(__file__).resolve().parent
# 顺序固定。C02 在首次派发注入损坏的响应，C03 使用 1001 组渠道。
FLOWS = {"C01": ["category", "channel"], "C02": [], "C03": ["channel"]}
PROTOCOL = "e7561eca085c413fdfe5fbd17e2548f7d780a3be57ddd0400af19bf9ca9096ba"


def run_flow(system, install, case, exchange, *, replay):
    client, runtime, _, _ = system
    auth = install_channel_probe(install, 1001)[0] if case == "C03" else None
    _register(system, auth=auth)
    runtime.clock = Clock()
    mode = "replay" if replay else "relay"
    runtime.provider = DimensionRelay(exchange, version=f"{mode}-groups-v1-{PROTOCOL}")
    path, state, report = _run(system, dimensions=FLOWS[case])
    # 先记录实际终态，失败时也保留回执。
    receipt = {
        "case": case,
        "provider": runtime.provider.configuration(),
        "task_id": state["task_id"],
        "scope_hash": report["scope_hash"],
        "config_hash": report["config_hash"],
        "status": state["status"],
        "reason": state["reason_code"],
        "budget": report["budget"],
        "claims": len(report["claims"]),
        "refs": report["evidence_refs"],
        "calls": [
            {
                k: c[k]
                for k in (
                    "call_id",
                    "name",
                    "request_hash",
                    "outcome",
                    "decision",
                    "usage",
                    "reason_code",
                    "duration_ms",
                    "estimate",
                    "cap",
                    "attempt",
                    "logical_operation_id",
                )
                if k in c
            }
            for c in state["calls"]
        ],
    }
    return receipt, (client, runtime, path, state, report)


def check_flow(receipt, objects):
    client, runtime, path, state, report = objects
    case = receipt["case"]
    truncated = case == "C03"
    expected = ("insufficient_evidence", "DATA_NOT_COMPARABLE") if truncated else ("completed", None)
    assert (receipt["status"], receipt["reason"]) == expected
    budget = report["budget"]
    calls = state["calls"]
    models = [c for c in calls if c["kind"] == "model"]
    tools = [c for c in calls if c["kind"] == "tool"]
    assert all(c["usage"] == "unknown" and c["outcome"] == "returned" for c in models)
    assert budget["model_calls_sent"] == len(models) <= 8
    assert budget["tool_calls_sent"] == len(tools) <= 12
    assert budget["usage_reconciliation_status"] == "unknown"
    assert budget["input_tokens_unknown_reserved"] == sum(c["estimate"] for c in models) <= 20000
    assert budget["output_tokens_unknown_reserved"] == 500 * len(models)
    assert not budget["input_tokens_pending"] and not budget["output_tokens_pending"]
    if case == "C02":
        assert models[0]["reason_code"] == "MODEL_INVALID_RESPONSE"
        assert models[1]["logical_operation_id"] != models[0]["logical_operation_id"]
    assert budget["semantic_repairs"] == sum(bool(c.get("reason_code")) for c in models)
    assert [c["name"] for c in tools] == ["quality.check", "sql.query"] + (
        ["sql.query"]
        if truncated
        else ["sql.query", "analysis.run"] * len(FLOWS[case]) + ["knowledge.search"]
    )
    assert [m["decision"] for m in models if "decision" in m] == [c["name"] for c in tools[2:]] + [
        "finish"
    ]
    refs = report["evidence_refs"]
    evidence = [
        validate("EvidenceEnvelope", client.get(path + "/evidence/" + key).json()) for key in refs
    ]
    assert [e["evidence_id"] for e in evidence] == refs
    assert all(
        e["scope_hash"] == receipt["scope_hash"] and e["task_id"] == state["task_id"] for e in evidence
    )
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute(
            "SELECT evidence_id,document FROM dax_state.evidences WHERE task_id=%s", (state["task_id"],)
        )
        docs = {str(key): json.loads(raw) for key, raw in cur.fetchall()}
        cur.execute("SELECT record FROM dax_state.call_records WHERE task_id=%s", (state["task_id"],))
        records = {r[0]["call_id"]: validate("CallRecord", r[0]) for r in cur.fetchall()}
    for model in models:
        usage = records[model["call_id"]]["usage"]
        assert usage["status"] == "unknown" and usage["estimated_cost"] is None
        assert usage["input_tokens"] is usage["output_tokens"] is None
    assert [docs[k]["envelope"] for k in refs] == evidence
    if truncated:
        # G208 首维超限时保留质量、总体、分组的空结果回执。没有已发布的总体可复用。
        assert not report["claims"] and len(refs) == 3
        assert refs == [t["result"]["evidence_ids"][0] for t in tools]
        assert [e["kind"] for e in evidence] == ["quality", "query", "query"]
        assert all(not e["complete"] and not e["payload"]["rows"] for e in evidence[1:])
        assert [e["payload"]["truncated"] for e in evidence[1:]] == [False, True]
        assert docs[refs[-1]]["private"]["details"]["probed_row_count"] == 1001
        return {
            "truncated": True,
            "probe_rows": docs[refs[-1]]["private"]["details"]["probed_row_count"],
        }
    assert [t["result"]["evidence_ids"] for t in tools] == [[k] for k in refs]
    assert len(refs) == len(set(refs)) == len(docs)
    ordered = [docs[k]["envelope"] for chain in state["chains"][:-1] for k in chain]
    oracle = _oracle("G3-A3-11", client.get(path).json()["scope"], ordered, docs)
    assert oracle["delta"] == "5/12" and set(oracle["dimensions"]) == set(FLOWS[case])
    assert evidence[-1]["kind"] == "knowledge" and evidence[-1]["payload"]["quote"] == RULE.text
    (claim,) = [c for c in report["claims"] if c["predicate"] == "knowledge_rule"]
    assert claim["evidence_ids"] == refs[-1:] and claim["statement"].endswith(RULE.text)
    return {
        "oracle": oracle,
        "quote_hash": fingerprint(RULE.text),
        "knowledge_hash": evidence[-1]["content_hash"],
    }
