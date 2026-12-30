"""运行中按实际调用追加证据。模型只引用 ID，算子从授权的持久化上游取数。"""

from uuid import UUID, uuid4

from .business_admission import CohortReadiness
from .cohort_investigation import CohortComparison, CohortInvestigation, DimensionTotal
from .evidence_store import (
    EvidenceError,
    _check_query_source,
    _query_documents,
    fingerprint,
)
from .http_contract import validate
from .postgres_query import CohortTotal
from .quality_query import QualitySummary
from .query_evidence import QueryColumn, QueryEvidence
from .runtime_accounting import call_record


def tool_result(state, call, *, document=None, complete=False, reason=None):
    """按已结算的真实调用投影。证据尚未签发时不提前填写 ID。"""
    record = call_record(state["task_id"], call)
    env = document["envelope"] if document else None
    return validate(
        "ToolResult",
        {
            "call_id": record["call_id"],
            "status": "ok"
            if record["outcome"] == "returned"
            else "cancelled"
            if state.get("cancel_requested")
            else "error",
            "reason_code": reason,
            "evidence_ids": [env["evidence_id"]] if env else [],
            "complete": env["complete"] if env else complete,
            "truncated": bool(env and env["payload"].get("truncated")),
            "duration_ms": record["duration_ms"],
            "usage": record["usage"],
        },
    )


def record_totals(state, scope, result):
    """规划前保留执行来源。此时尚不知分组是否截断，不能提前发布比较值。"""
    check, total = state["calls"][-2:]
    if (
        result._execution_scope_id != scope.scope_id
        or result.outcome != "ready"
        or [check["name"], total["name"]] != ["quality.check", "sql.query"]
        or any(
            call["outcome"] != "returned" or call["scope_hash"] != scope.scope_hash for call in (check, total)
        )
    ):
        raise EvidenceError("缺少已通过准入的实际调用")
    (query,) = result.query_evidence
    check.update(
        checked_snapshot_hash=result.quality.checked_snapshot_hash,
        quality_version=result.quality.profile_version,
    )
    total.update(
        query_id=str(uuid4()),
        template_id=query.template_id,
        quality_call_id=check["call_id"],
        execution=query.as_record(),
    )
    for call in (check, total):
        call["observation"] = tool_result(state, call, complete=True)


def _link(state, call, document, reason=None):
    env = document["envelope"]
    if (
        call["outcome"] != "returned"
        or "result" in call
        or document["private"]["call_id"] != call["call_id"]
        or (call["scope_hash"], call["scope_version"]) != (env["scope_hash"], env["scope_version"])
    ):
        raise EvidenceError("执行结果与调用不一致")
    call.update(
        result=tool_result(state, call, document=document, reason=reason),
        evidence_hash=env["content_hash"],
    )
    if env["kind"] == "query":
        if "execution" in call and (
            call["query_id"] != env["payload"]["query_id"]
            or fingerprint(call["execution"]) != fingerprint(document["private"]["details"])
        ):
            raise EvidenceError("规划前后的查询来源不一致")
        call.update(
            query_id=env["payload"]["query_id"],
            template_id=env["payload"]["template_id"],
        )
    elif env["kind"] == "analysis":
        call["analysis_id"] = env["payload"]["analysis_id"]
    return env["evidence_id"]


def _linked_doc(store, cur, binding, task, scope, c):
    if c["outcome"] != "returned" or not c["result"]["complete"]:
        raise EvidenceError("调用未完整返回")
    (key,) = c["result"]["evidence_ids"]
    doc = store._read_bound(cur, binding, UUID(key), task, scope)
    env = doc["envelope"]
    if (
        env["content_hash"] != c["evidence_hash"]
        or doc["private"]["call_id"] != c["call_id"]
        or not env["complete"]
    ):
        raise EvidenceError("上游内容与实际调用不匹配")
    return doc


def archive_queries(store, cur, state, scope, auth, result, *, reuse=()):
    """同一事务内保存上游及调用关联，终态前只供受控执行器读取。"""
    task = UUID(state["task_id"])
    binding = store._binding(task, scope, auth)
    calls = [c for c in state["calls"] if c["kind"] == "tool" and "result" not in c]
    prior = []
    if reuse:
        store._require_binding(cur, binding)
        original = [c for c in state["calls"] if c["kind"] == "tool"][:2]
        if (not state.get("knowledge") or len(calls) != 1 or len(reuse) != 2
                or any(c["result"]["evidence_ids"] != [k] for c, k in zip(original, reuse, strict=True))):
            raise EvidenceError("复用必须引用当前任务最初的质量与总体")
        prior = [_linked_doc(store, cur, binding, task, scope, c) for c in original]
        calls = original + calls
        calls[-1]["reused_evidence_ids"] = list(reuse)
    if result._execution_scope_id != scope.scope_id or [c["name"] for c in calls] != ["quality.check"] + [
        "sql.query"
    ] * len(result.query_evidence):
        raise EvidenceError("缺少实际质量或查询调用")
    docs = _query_documents(
        task,
        scope,
        result,
        auth,
        call_ids=[c["call_id"] for c in calls],
        total_query_id=calls[1].get("query_id") if len(calls) > 1 else None,
        prior=prior,
    )
    new = docs[len(prior):]
    store._append_bound(cur, binding, task, scope, new, prior=prior)
    reason = "DATA_NOT_COMPARABLE" if result.outcome != "ready" else None
    added = [_link(state, c, doc, reason) for c, doc in zip(calls[len(prior):], new, strict=True)]
    # 后续维度截断时不公开此前完整总体的正式数值。
    return [*(reuse[:1] if result.truncated else reuse), *added]


def _query(doc, scope, auth):
    data = dict(doc["private"]["details"])
    if data.pop("complete") is not True or data.pop("truncated") is not False:
        raise EvidenceError("不能使用截断或不完整的查询")
    data["columns"] = tuple(QueryColumn(**c) for c in data["columns"])
    data["parameter_names"] = tuple(data["parameter_names"])
    query = QueryEvidence(**data)
    _check_query_source(query, scope, auth)
    return query


def analysis_inputs(store, cur, state, scope, auth, ids, dimension):
    """单维分解只能使用当前步骤签发的完整二元组，不能混用不同批次。"""
    task = UUID(state["task_id"])
    binding = store._binding(task, scope, auth)
    store._require_binding(cur, binding)
    tools = [c for c in state["calls"] if c["kind"] == "tool"]
    calls = tools[-3:]
    if state.get("knowledge") and len(tools) > 3:
        calls = tools[:2] + tools[-1:]
        if calls[-1].get("reused_evidence_ids") != [c["result"]["evidence_ids"][0] for c in calls[:2]]:
            raise EvidenceError("分组未登记复用来源")
    if (
        [c["name"] for c in calls] != ["quality.check", "sql.query", "sql.query"]
        or any(not c.get("result", {}).get("complete") for c in calls)
        or [c["result"]["evidence_ids"] for c in calls[1:]] != [[key] for key in ids]
    ):
        raise EvidenceError("查询证据并非本次调查的完整分析输入")
    docs = [_linked_doc(store, cur, binding, task, scope, c) for c in calls]
    quality, total, grouped = docs
    if (
        not quality["envelope"]["payload"]["comparable"]
        or any(d["envelope"]["upstream_ids"] != calls[0]["result"]["evidence_ids"] for d in docs[1:])
        or grouped["private"]["details"]["dimension"] != dimension
    ):
        raise EvidenceError("分组与已核验的质量或维度不一致")
    details = quality["private"]["details"]
    q = QualitySummary(**dict(details["summary"], issues=tuple(details["summary"]["issues"])))
    readiness = details["readiness"]
    ready = CohortReadiness(**dict(readiness, empty_windows=tuple(readiness["empty_windows"])))
    before, after = (
        CohortTotal(row["window_index"], row["paid_orders"], row["refunded_orders"])
        for row in total["envelope"]["payload"]["rows"]
    )
    delta = after.candidate_rate - before.candidate_rate
    comparison = CohortComparison(
        before,
        after,
        delta,
        delta / before.candidate_rate if before.candidate_rate else None,
    )
    rows = tuple(
        DimensionTotal(
            row["window_index"],
            row["paid_orders"],
            row["refunded_orders"],
            row["group_id"],
            row["group_label"],
            row["dimension_id"],
        )
        for row in grouped["envelope"]["payload"]["rows"]
    )
    result = CohortInvestigation(
        scope.scope_hash,
        "ready",
        (),
        q,
        ready,
        comparison,
        _other_dimension_rows=rows,
        query_evidence=tuple(_query(d, scope, auth) for d in docs[1:]),
    )
    return result, docs


def archive_analysis(store, cur, state, scope, auth, docs, analysis):
    task = UUID(state["task_id"])
    binding = store._binding(task, scope, auth)
    store._require_binding(cur, binding)
    # 算术不占用数据库事务。重新读取父边，校验计算期间上游没有改变。
    for doc in docs:
        key = UUID(doc["envelope"]["evidence_id"])
        if store._read_bound(cur, binding, key, task, scope) != doc:
            raise EvidenceError("分析期间上游证据已变更")
    store._append_bound(cur, binding, task, scope, [analysis], prior=docs)
    return _link(state, state["calls"][-1], analysis)
