"""规则引文只来自本次授权检索。读回按原文位置核验，不将命中视为计算依据。"""

from uuid import UUID, uuid5

from .agent_evidence import tool_result
from .evidence_store import EvidenceError, _document, fingerprint
from .http_contract import validate
from .knowledge_catalog import load_approved
from .knowledge_policy import POLICY_VERSION, RETRIEVAL, STEP, arguments, identifies


def verify_origin(cur, scope, doc):
    """按冻结清单核对精确原文和适用时间。无需再发起计量检索。"""
    env = validate("EvidenceEnvelope", doc["envelope"])
    data = env["payload"]
    catalog = load_approved(cur, scope)
    source = next((d for d in catalog.documents if d.document_id == data["document_id"]), None)
    if (
        source is None
        or source.source != env["source"]["source_id"]
        or source.document_version != data["document_version"]
        or (source.valid_from, source.valid_to) != (data["valid_from"], data["valid_to"])
        or scope.as_of < source.valid_from
        or (source.valid_to and scope.as_of >= source.valid_to)
    ):
        raise EvidenceError("引文来源或适用时间不符")
    position = data["position"]
    start = int(position.split(":", 1)[0])
    end = min(start + RETRIEVAL["chunk_max_characters"], len(source.text))
    chunk_id = fingerprint([scope.domain_id, source.document_id, source.document_version, position])
    if (
        start < 0
        or start % STEP
        or position != f"{start}:{end}"
        or (start and start + RETRIEVAL["overlap_characters"] >= len(source.text))
        or data["quote"] != source.text[start:end]
        or doc["private"]["details"]["chunk_id"] != chunk_id
    ):
        raise EvidenceError("引文位置或原文不符")


def archive_hits(store, cur, state, scope, auth, call_id, request, hits):
    task = UUID(state["task_id"])
    binding = store._binding(task, scope, auth)
    plan = state["knowledge"]
    call = state["calls"][-1]
    if (
        call["name"] != "knowledge.search"
        or call["call_id"] != call_id
        or call["outcome"] != "returned"
        or "result" in call
        or len(hits) > plan["top_k"]
        or request != arguments(scope, plan)
        or call["scope_hash"] != scope.scope_hash
        or call["scope_version"] != scope.scope_version
    ):
        raise EvidenceError("无法将检索结果关联至本次调用")
    docs = []
    for rank, hit in enumerate(hits, 1):
        details = {
            "knowledge_snapshot_id": scope.knowledge_snapshot_id,
            "knowledge_snapshot_hash": scope.knowledge_snapshot_hash,
            "policy_version": POLICY_VERSION,
            "policy_hash": fingerprint(plan),
            "rank": rank,
            "chunk_id": hit.chunk_id,
        }
        docs.append(
            _document(
                task,
                scope,
                "knowledge",
                hit.source,
                hit.document_version,
                validate("KnowledgePayload", hit.payload()),
                details,
                call_id=call_id,
            )
        )
    if docs:
        store._append_bound(cur, binding, task, scope, docs)
    result = tool_result(state, call, complete=True)
    result["evidence_ids"] = [d["envelope"]["evidence_id"] for d in docs]
    call.update(
        result=validate("ToolResult", result),
        request_hash=fingerprint(request),
        evidence_hashes=[d["envelope"]["content_hash"] for d in docs],
    )
    # 其他命中留作内部追溯，不能替代缺少的必要片段。
    selected = []
    for target in plan["required"]:
        matching = [
            d["envelope"]["evidence_id"] for d in docs if identifies(d["envelope"]["payload"], target)
        ]
        if len(matching) != 1:
            return []
        selected.extend(matching)
    return selected


def _claim(env):
    key = env["evidence_id"]
    payload = env["payload"]
    return validate(
        "Claim",
        {
            "claim_id": str(uuid5(UUID(key), "knowledge_rule")),
            "kind": "fact",
            "predicate": "knowledge_rule",
            "metric_id": None,
            "window_index": None,
            "typed_value": None,
            "unit": "none",
            "statement": "审核规则原文摘录\n" + payload["quote"],
            "evidence_ids": [key],
            "support_rule": "approved_verbatim_excerpt",
            "dimension_id": None,
            "group_id": None,
            "group_label": None,
            "contribution_type": None,
            "formula_version": None,
        },
    )


def verify_reference(state, scope, doc, index):
    """报告复核与单条证据读取必须命中同一回执、同一必要片段。"""
    plan = state["knowledge"]
    calls = [c for c in state["calls"] if c["name"] == "knowledge.search" and c["outcome"] != "released"]
    if len(calls) != 1 or not 0 <= index < len(plan["required"]):
        raise EvidenceError("缺少完整的规则检索与引用")
    call = calls[0]
    result = validate("ToolResult", call["result"])
    ids = result["evidence_ids"]
    if (
        call["kind"] != "tool"
        or call["outcome"] != "returned"
        or call["scope_hash"] != scope.scope_hash
        or call["scope_version"] != scope.scope_version
        or call["request_hash"] != fingerprint(arguments(scope, plan))
        or call["call_id"] != result["call_id"]
        or result["duration_ms"] != call["duration_ms"]
        or result["status"] != "ok"
        or not result["complete"]
        or result["truncated"]
        or len(set(ids)) != len(ids)
        or len(ids) > plan["top_k"]
        or len(ids) != len(call["evidence_hashes"])
    ):
        raise EvidenceError("检索回执无效")
    target = plan["required"][index]
    env, private = doc["envelope"], doc["private"]
    details = private["details"]
    key = env["evidence_id"]
    if (
        env["kind"] != "knowledge"
        or key not in ids
        or private["call_id"] != call["call_id"]
        or details["policy_version"] != POLICY_VERSION
        or details["policy_hash"] != fingerprint(plan)
        or details["rank"] != ids.index(key) + 1
        or call["evidence_hashes"][ids.index(key)] != env["content_hash"]
        or not identifies(env["payload"], target)
    ):
        raise EvidenceError("引用不在本次授权检索的必要结果中")


def include_knowledge(body, state, scope, docs):
    """以实际回执和指定片段共同校验报告引用，正文只作逐字引述。"""
    if len(docs) != len(state["knowledge"]["required"]):
        raise EvidenceError("缺少完整的规则引用")
    lines = ["", "## 审核规则摘录", "", "下列引文仅为业务背景，不能改变指标公式、调查口径或工具权限。"]
    for index, doc in enumerate(docs):
        verify_reference(state, scope, doc, index)
        env = doc["envelope"]
        key = env["evidence_id"]
        claim = _claim(env)
        body["claims"].append(claim)
        body["evidence_refs"].append(key)
        p = env["payload"]
        header = f"{env['source']['source_id']} · {p['document_id']} · {p['document_version']} · {p['position']} · {key}"
        # 缩进代码块保持 Markdown、链接和文档中的指令都为普通引文。
        lines.extend(["", *("    " + line for line in (header + "\n" + claim["statement"]).splitlines())])
    body["markdown"] += "\n".join(lines) + "\n"
    body["limitations"].append("规则片段经来源和生效时间核验，检索结果不能证明因果关系。")
