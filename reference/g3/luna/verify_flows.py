"""离线核对本批 Luna 中转原始观测，不连接数据库或模型。"""

import json
from pathlib import Path

from dataagentx.agent_dispatch import KNOWLEDGE_POLICY
from dataagentx.evidence_store import canonical, fingerprint
from dataagentx.http_contract import validate
from reference.g3.check_observations import require

HERE = Path(__file__).resolve().parent
INVALID = "MODEL_INVALID_RESPONSE"
STEPS = {
    "C01": ["sql.query", "analysis.run"] * 2 + ["knowledge.search", "finish"],
    "C02": [INVALID, "knowledge.search", "finish"],
    "C03": ["sql.query", "finish"],
}
# 锚定原任务、原答、时间和配置等仅从日志无法独立推导的字段。新库回放另做业务比对。
ARCHIVE = {
    "C01": "1e81dc392d1ffe62d8d342a690fe43f4226205b75b1be27139257040c5166c0d",
    "C02": "3e3efe6c7809b90fbe14008d9bc8a8c702a96bbe8b743f0d57924c385479e40a",
    "C03": "50af671e7e6bead742e3fef39d4cc6ada500bd05b02b6f889a2f4b35883bc2da",
    "C03_initial": "678de991be7ec02caf41452493c4f2a4fedba8e4f2d8b98ee9676bff5f928bec",
}


def _turn(turn, call, scope, step, history):
    ctx, text = turn["context"], turn["text"]
    require(ctx["scope"] == scope and ctx["turn"] == len(history) + 1, "轮次或口径不符")
    require(ctx["history"] == history[-2:], "历史动作不符")
    done = scope["dimensions"][: history.count("analysis.run")]
    require(ctx["completed_dimensions"] == done, "维度进度不符")
    require(ctx["feedback"] == (INVALID if history == [INVALID] else None), "修正反馈不符")
    request = canonical({"context": dict(ctx, policy=KNOWLEDGE_POLICY), "output_cap": turn["cap"]})
    require(
        turn["call_id"] == call["call_id"]
        and turn["policy_hash"] == fingerprint(KNOWLEDGE_POLICY)
        and turn["request_hash"] == call["request_hash"] == fingerprint(request)
        and turn["reply_hash"] == fingerprint(text)
        and turn["cap"] == call["cap"] == 500
        and call["estimate"] == (len(request.encode()) + 2) // 3
        and call["usage"] == "unknown",
        "本轮调用、策略、内容或用量不符",
    )
    if step == INVALID:
        require(turn["source"] == "injected" and text == "{", "故障注入来源不符")
        require(call["reason_code"] == INVALID and "decision" not in call, "损坏响应未被拒绝")
        return
    require(turn["source"] == "gpt-6-luna" and call["reason_code"] is None, "原答来源或状态不符")
    action = validate("AgentAction", json.loads(text))
    require(action.get("tool_name", action["action_type"]) == call["decision"] == step, "动作不符")
    if step == "finish":
        require(not action["candidate_claims"] and not action["limitations"], "结束动作夹带建议")
        return
    args = action["arguments"]
    require(args["scope_hash"] == scope["scope_hash"], "动作跨口径")
    if step == "analysis.run":
        queries = [o for o in ctx["observations"] if o["name"] == "sql.query"]
        refs = [q["result"]["evidence_ids"][0] for q in queries]
        require(queries[-1]["dimension"] == scope["dimensions"][len(done)], "分组维度错误")
        require(
            len(refs) == 2 and refs == args["query_evidence_ids"] == action["input_evidence_ids"],
            "分析引用错误",
        )
    elif step == "sql.query":
        require(args["dimension"] == scope["dimensions"][len(done)], "查询维度错误")
    else:
        require(args == ctx["knowledge_search"], "检索参数错误")


def _check(record, initial):
    case, calls, turns = record["case"], record["calls"], record["turns"]
    steps, budget = STEPS[case], record["budget"]
    require(len(turns) == len(steps), "缺少轮次或存在额外回答")
    scope = turns[0]["context"]["scope"]
    payload = {k: v for k, v in scope.items() if k not in ("scope_id", "scope_version", "scope_hash")}
    require(fingerprint(payload) == scope["scope_hash"] == record["scope_hash"], "口径摘要不符")
    require(record["provider"]["mode"] == "mock", "中转不能登记为真实 API")
    names = ["quality.check", "sql.query"]
    for step in steps:
        names.append("planner")
        if step not in ("finish", INVALID):
            names.append(step)
    require([c["name"] for c in calls] == names, "调用顺序不符")
    require(all(c["outcome"] == "returned" for c in calls), "存在未完成调用")
    for field in ("call_id", "logical_operation_id"):
        require(len({c[field] for c in calls}) == len(calls), "调用或逻辑操作重复")
    models = [c for c in calls if c["name"] == "planner"]
    tools = [c for c in calls if c["name"] != "planner"]
    for i, (turn, model, step) in enumerate(zip(turns, models, steps, strict=True)):
        _turn(turn, model, scope, step, steps[:i])
    results = [o["result"] for o in turns[-1]["context"]["observations"]]
    require([r["call_id"] for r in results] == [c["call_id"] for c in tools], "工具回执不符")
    require([r["evidence_ids"] for r in results] == [[key] for key in record["refs"]], "公开引用不符")
    require(
        budget["model_calls_sent"] == len(models)
        and budget["tool_calls_sent"] == len(tools)
        and budget["semantic_repairs"] == steps.count(INVALID)
        and budget["usage_reconciliation_status"] == "unknown"
        and budget["input_tokens_unknown_reserved"]
        == budget["input_tokens_estimated"]
        == sum(m["estimate"] for m in models)
        <= 20000
        and budget["output_tokens_unknown_reserved"]
        == budget["output_tokens_requested_cap"]
        == len(models) * 500
        <= 4000
        and all(
            budget[f"{side}_tokens_{key}"] == 0
            for side in ("input", "output")
            for key in ("known", "pending")
        ),
        "用量或修正账本不符",
    )
    require(
        ("verification" not in record) == initial and (not initial or case == "C03"), "初验与复验混淆"
    )
    if case == "C03":
        require(
            record["status"] == "insufficient_evidence"
            and record["reason"] == "DATA_NOT_COMPARABLE"
            and not record["claims"]
            and results[-1]["truncated"],
            "截断仍发布指标",
        )
        if not initial:
            require(record["verification"] == {"truncated": True, "probe_rows": 1001}, "探针结果不符")
    else:
        require(record["status"] == "completed" and record["claims"] > 0, "完整调查缺少报告")
        # 复用前一轮 A3-11 的独立对照，仅取本次调查要求的维度。
        prior = json.loads((HERE.parent / "observations.json").read_bytes())["FLOW"]
        base = next(row for row in prior if len(row["dimensions"]) == 3)
        oracle = base["oracle"]
        dims = {d: oracle["dimensions"][d] for d in scope["dimensions"]}
        require(
            record["verification"]["oracle"] == dict(oracle, dimensions=dims)
            and record["verification"]["quote_hash"] == base["quote_hash"],
            "业务对照或引文不符",
        )
    require(fingerprint(record) == ARCHIVE[case + ("_initial" if initial else "")], "原始观测指纹不符")


def verify(record: dict, *, initial=False):
    try:
        _check(record, initial)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError("观测结构不完整") from exc


def load(case: str):
    require(case in ARCHIVE, "未登记观测")
    record = json.loads((HERE / "observations" / f"{case}.json").read_bytes())
    require(type(record) is dict and record.get("case") == case[:3], "案例与文件错配")
    verify(record, initial=case.endswith("_initial"))
    return record


if __name__ == "__main__":
    for key in ARCHIVE:
        data = load(key)
        count = sum(t["source"] == "gpt-6-luna" for t in data["turns"])
        result = "初验失败留档，不计通过" if key.endswith("_initial") else "复核一致"
        print(f"{key} {result}，子代理 {count} 轮，注入 {len(data['turns']) - count} 轮")
