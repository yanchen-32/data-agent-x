"""HTTP 任务的追加事件、冻结口径及可复核终态。内部事件永不原样返回。"""

from uuid import UUID, uuid4

from .agent_evidence import tool_result
from .claims import MAX_CLAIMS, TOTAL_FACTS
from .evidence_store import EvidenceError, EvidenceNotFound, canonical, fingerprint
from .http_contract import validate
from .investigation_report import REPORT_POLICY, scope_notes, stopped_report
from .knowledge_evidence import include_knowledge
from .knowledge_policy import registered_plans
from .runtime_accounting import budget, call_record, close_calls, elapsed, timing, utc
from .scope import SCHEMA_VERSION, BoundaryError
from .task_directory import load_task_scope
from .task_lifecycle import _terminal

MOCK_NOTE = "本次采用离线 Mock 规划，模型请求和用量为模拟记录，未调用外部模型。"


def current(cur, task):
    cur.execute(
        """SELECT e.runtime,e.body,e.report_id,e.report_version,i.config,i.config_hash,
                          i.principal_id,i.domain_id,i.auth_version,e.status,e.phase,e.state_version
                   FROM dax_state.task_events e JOIN dax_state.investigations i ON i.task_id=e.managed_task
                   WHERE e.managed_task=%s ORDER BY e.state_version DESC LIMIT 1""",
        (str(task),),
    )
    row = cur.fetchone()
    if not row:
        raise EvidenceNotFound()
    s, body, report_id, version, config, digest, *identity = row
    plan = config.get("knowledge_plans", {}).get(s["request"].get("requested_scope_id"))
    if (
        s["task_id"] != str(task)
        or fingerprint(config) != digest
        or digest != s["config_hash"]
        or s.get("report_policy") != config.get("report_policy")
        or s.get("planner_mode") != config.get("provider", {}).get("mode")
        or s.get("knowledge") != (plan if s["scope_hash"] is not None else None)
        or identity
        != [s[k] for k in ("principal_id", "domain_id", "auth_version", "status", "phase", "state_version")]
    ):
        raise EvidenceError("任务与登记记录不一致")
    return s, body, report_id, version


def permitted(cur, s, reader):
    auth = reader.auth
    if any(s[k] != getattr(auth, k) for k in ("principal_id", "domain_id", "auth_version")):
        raise EvidenceNotFound()
    key = s["request"].get("requested_scope_id")
    if key and key not in reader.scopes:
        raise EvidenceNotFound()
    if s["scope_hash"] is None:
        return None
    if s.get("knowledge") != registered_plans(reader).get(key):
        raise EvidenceNotFound()
    scope = load_task_scope(cur, UUID(s["task_id"]), auth)
    if scope.scope_hash != s["scope_hash"] or reader.scopes[key]["snapshot_id"] != scope.snapshot_id:
        raise EvidenceNotFound()
    return scope


def bind(cur, store, s, reader, scope):
    binding = store._binding(UUID(s["task_id"]), scope, reader.auth)
    cur.execute(
        """INSERT INTO dax_state.evidence_scopes
                   (task_id,domain_id,scope_id,scope_version,scope_hash,principal_id,auth_version)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        binding,
    )
    s.update(scope_hash=scope.scope_hash, scope_version=scope.scope_version)
    plan = registered_plans(reader).get(s["request"]["requested_scope_id"])
    if plan is not None:
        s["knowledge"] = plan


def append(cur, s, now, *, status=None, phase=None, scope=None, reason=None, body=None, report_id=None):
    if s["phase"] == "terminal":
        raise BoundaryError(409, "STATE_CONFLICT", "任务已结束")
    stamp = utc(now[1])
    s.update(
        elapsed_ns=elapsed(s, now),
        tick=now[0],
        updated_at=stamp,
        state_version=s["state_version"] + 1,
        status=status or s["status"],
        phase=phase or s["phase"],
        reason_code=reason,
    )
    if s["phase"] != "awaiting_user":
        s["clarification"] = None
    if phase == "terminal":
        close_calls(s, now)
        for call in s["calls"]:
            if call["outcome"] != "released":
                if s.get("planner_mode") and call["kind"] == "tool" and "result" not in call:
                    call["result"] = call.get("observation") or tool_result(s, call, reason=reason)
                record = call_record(s["task_id"], call)
                cur.execute(
                    """INSERT INTO dax_state.call_records
                               (task_id,call_id,logical_operation_id,attempt,scope_version,record)
                               VALUES (%s,%s,%s,%s,%s,%s)""",
                    (
                        s["task_id"],
                        call["call_id"],
                        call["logical_operation_id"],
                        call["attempt"],
                        call["scope_version"],
                        canonical(record),
                    ),
                )
        s["terminal_at"] = stamp
        if body is None:
            body = {"claims": [], "evidence_refs": [], "reasons": [reason]}
    cur.execute(
        """INSERT INTO dax_state.task_events
                   (task_id,state_version,status,phase,reason_code,recorded_at,frozen_scope,snapshot_rule_version,
                    runtime,body,report_id,report_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            s["task_id"],
            s["state_version"],
            s["status"],
            s["phase"],
            reason,
            stamp,
            canonical(scope.as_payload()) if scope else None,
            scope.snapshot_rule_version if scope else None,
            canonical(s),
            canonical(body) if body else None,
            str(report_id or uuid4()) if body else None,
            1 if body else None,
        ),
    )


def meters(s, now):
    clocks = timing(s, now)
    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": s["task_id"],
        "config_hash": s["config_hash"],
        "timing": clocks,
        "budget": budget(s, clocks["active_execution_ms"]),
    }


def task_view(s, scope, now):
    limitations = ["问题文本仅核对明确地区意图，其余字段按登记的结构化口径执行。"]
    if "region_source" not in s:
        limitations = ["旧版任务仅按结构化口径执行，未核对问题文本中的地区意图。"]
    elif s["region_source"] == "default":
        regions = s["request"]["filters"]["region_ids"]
        limitations.append("已采用服务端登记的默认范围，" + (f"地区 ID 为 {regions[0]}。" if regions else "覆盖全域。"))
    if s.get("planner_mode") == "mock":
        limitations.append(MOCK_NOTE)
    fields = {
        k: s[k]
        for k in (
            "status",
            "phase",
            "reason_code",
            "state_version",
            "cancel_requested",
            "updated_at",
            "terminal_at",
            "clarification",
        )
    }
    return validate(
        "TaskView",
        dict(
            **fields,
            **meters(s, now),
            scope=scope.as_payload() if scope else None,
            limitations=limitations,
        ),
    )


def _claim_limits(sources, *, reserved=0):
    """按维度均分报告空间。小维度用不完的容量留给其他维度。"""
    needs = []
    for docs in sources:
        env = docs[-1]["envelope"]
        extra = 0
        if env["kind"] == "analysis":
            terms = env["payload"]["results"]
            extra = 1 + len(terms)  # 每个维度独立核算残差。
            if any(term["group_id"] == "__unknown__" for term in terms):
                extra += 4  # 两窗未知组 N、U。
        needs.append(TOTAL_FACTS + extra)

    left = MAX_CLAIMS - reserved
    limits = [0] * len(needs)
    for i, index in enumerate(sorted(range(len(needs)), key=needs.__getitem__)):
        limits[index] = min(needs[index], left // (len(needs) - i))
        left -= limits[index]
    return limits


def _totals(body):
    return [
        (c["support_rule"], c["window_index"], c["unit"], c["formula_version"], c["typed_value"])
        for c in body["claims"] if c["dimension_id"] is None
    ]


def verified_body(cur, store, reader, scope, task, chains, *, state=None, _legacy=False):
    binding = store._binding(task, scope, reader.auth)
    store._require_binding(cur, binding)
    plan = state.get("knowledge") if state else None
    knowledge = []
    if plan and len(chains) == max(1, len(scope.dimensions)) + 1:
        chains, ids = chains[:-1], chains[-1]
        if not 1 <= len(ids) == len(plan["required"]) <= 5 or len(set(ids)) != len(ids):
            raise EvidenceError("规则片段引用缺失或重复")
        knowledge = [store._read_bound(cur, binding, UUID(k), task, scope) for k in ids]
    if not 1 <= len(chains) <= 3 or any(not 1 <= len(keys) <= 4 for keys in chains):
        raise EvidenceError("调查证据链数量不匹配")
    keys = [key for chain in chains for key in chain]
    if plan and len(chains) > 1:
        if any(chain[:2] != chains[0][:2] for chain in chains[1:]):
            raise EvidenceError("各维度必须引用首个质量与总体")
        keys = list(chains[0]) + [k for chain in chains[1:] for k in chain[2:]]
    if len(set(keys)) != len(keys):
        raise EvidenceError("证据引用重复")
    sources = [
        [store._read_bound(cur, binding, UUID(key), task, scope) for key in keys] for keys in chains
    ]
    if plan and len(chains) == 1 and len(sources[0]) == 2:
        quality, group = (d["envelope"] for d in sources[0])
        if (quality["kind"] == "quality" and quality["payload"]["comparable"]
                and group["kind"] == "query" and group["payload"]["truncated"]
                and group["upstream_ids"] == [quality["evidence_id"]] and not knowledge):
            return "insufficient_evidence", "DATA_NOT_COMPARABLE", {
                "evidence_refs": chains[0], "claims": [], "reasons": ["分组结果超出查询行数上限"],
                "reused_quality": True,
            }
    limits = [None] * len(sources) if _legacy else _claim_limits(sources, reserved=len(knowledge))
    results = []
    for docs, limit in zip(sources, limits, strict=True):
        status, reason, body = _terminal(task, scope, docs, claim_limit=limit)
        if status != "completed":
            if len(chains) != 1 or knowledge:
                raise EvidenceError("不能混合阻断与已发布结果")
            return status, reason, body
        results.append(body)
    if len(results) != max(1, len(scope.dimensions)):
        raise EvidenceError("必需的查询未完成")
    if scope.dimensions:
        for dim, result in zip(scope.dimensions, results, strict=True):
            if {c["dimension_id"] for c in result["claims"] if c["kind"] == "contribution"} != {dim}:
                raise EvidenceError("维度与口径不一致")
            if _totals(result) != _totals(results[0]):
                raise EvidenceError("各维度的总体事实不一致")
    combined = dict(results[0])
    combined["claims"] = [c for result in results for c in result["claims"]]
    combined["evidence_refs"] = list(dict.fromkeys(key for result in results for key in result["evidence_refs"]))
    combined["markdown"] = "\n---\n\n".join(result["markdown"] for result in results)
    if not _legacy:
        combined["limitations"] = list(dict.fromkeys(note for r in results for note in r["limitations"]))
        for dimension in scope.dimensions:
            summary = "，".join(
                c["statement"] for c in combined["claims"]
                if c["dimension_id"] == dimension and c["kind"] == "fact"
            )
            combined["quality_summary"] += f"{dimension} 维度{summary}。"
    if plan:
        include_knowledge(combined, state, scope, knowledge)
    # 为执行时钟、口径来源与配置摘要预留空间。
    if (len(combined["claims"]) > MAX_CLAIMS or len(combined["quality_summary"]) > 4096
            or len(combined["markdown"]) > 200000 - (0 if _legacy else 4096)):
        raise EvidenceError("不能发布不完整报告")
    return "completed", None, combined


def report_view(cur, store, reader, scope, row, now):
    s, body, report_id, version = row
    if s["phase"] != "terminal":
        raise BoundaryError(409, "REPORT_NOT_READY", "调查报告尚未就绪")
    policy = s.get("report_policy")
    if policy not in (None, REPORT_POLICY):
        raise EvidenceError("未知的报告策略")
    if s["chains"]:
        status, reason, verified = verified_body(
            cur, store, reader, scope, UUID(s["task_id"]), s["chains"], state=s, _legacy=policy is None
        )
        if (status, reason, canonical(verified)) != (s["status"], s["reason_code"], canonical(body)):
            raise EvidenceError("终态与证据不一致")
    elif s["status"] == "completed" or body != {
        "claims": [],
        "evidence_refs": [],
        "reasons": [s["reason_code"]],
    }:
        raise EvidenceError("无证据摘要含有业务结论")
    data = dict(
        **meters(s, now),
        report_id=str(report_id),
        report_version=version,
        scope_hash=s["scope_hash"],
        terminal_status=s["status"],
        claims=body["claims"],
        evidence_refs=body["evidence_refs"],
    )
    if s["status"] == "completed":
        data.update({k: body[k] for k in ("markdown", "quality_summary", "limitations")})
    elif policy == REPORT_POLICY:
        data.update(stopped_report(s, scope, body))
    else:
        summary = (
            "尚未建立调查口径，未执行质量核验。"
            if scope is None
            else "、".join(body["reasons"])
            if s["chains"]
            else "没有可用于发布的完整质量证据。"
        )
        data.update(
            quality_summary=summary,
            limitations=["未发布退款率比较和贡献。"],
            markdown=f"# 调查终止\n\n状态 {s['status']}，原因 {s['reason_code']}。\n\n"
            f"{summary}\n\n请核实口径、数据及可用额度后重新发起调查。\n",
        )
    if policy == REPORT_POLICY and scope is not None:
        notes = scope_notes(s, scope)
        if notes:
            data["limitations"] = [*data["limitations"], *notes]
            data["markdown"] += "\n## 口径确认\n\n" + "\n".join(notes) + "\n"
    t, b = data["timing"], data["budget"]
    data["markdown"] += (
        f"\n## 执行记录\n\n排队 {t['queue_wait_ms']} ms，执行 {t['active_execution_ms']} ms，"
        f"澄清 {t['clarification_wait_ms']} ms，全程 {t['end_to_end_ms']} ms。"
        f"工具 {b['tool_calls_sent']} 次，模型 {b['model_calls_sent']} 次。\n"
        f"\n配置摘要 `{s['config_hash']}`。\n"
    )
    if s.get("planner_mode") == "mock":
        data["limitations"] = [*data["limitations"], MOCK_NOTE]
        data["markdown"] += (
            f"\n{MOCK_NOTE}用量核对状态为 `{b['usage_reconciliation_status']}`。"
            f"输入估算 {b['input_tokens_estimated']}，请求输出上限合计 {b['output_tokens_requested_cap']}。"
            f"未知用量保留输入 {b['input_tokens_unknown_reserved']}、输出 {b['output_tokens_unknown_reserved']}。\n"
        )
    return validate("ReportView", data)
