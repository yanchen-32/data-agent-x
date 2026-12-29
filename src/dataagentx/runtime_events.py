"""HTTP 任务的追加事件、冻结口径及可复核终态。内部事件永不原样返回。"""

from uuid import UUID, uuid4

from .claims import MAX_CLAIMS, TOTAL_FACTS
from .evidence_store import EvidenceError, EvidenceNotFound, canonical, fingerprint
from .http_contract import validate
from .investigation_report import REPORT_POLICY, scope_notes, stopped_report
from .runtime_accounting import budget, call_record, close_calls, elapsed, timing, utc
from .scope import SCHEMA_VERSION, BoundaryError
from .task_directory import load_task_scope
from .task_lifecycle import _terminal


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
    if (
        s["task_id"] != str(task)
        or fingerprint(config) != digest
        or digest != s["config_hash"]
        or s.get("report_policy") != config.get("report_policy")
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


def _claim_limits(sources):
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

    left = MAX_CLAIMS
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


def verified_body(cur, store, reader, scope, task, chains, *, _legacy=False):
    binding = store._binding(task, scope, reader.auth)
    store._require_binding(cur, binding)
    if not 1 <= len(chains) <= 3 or any(not 1 <= len(keys) <= 4 for keys in chains):
        raise EvidenceError("调查证据链数量不匹配")
    sources = [
        [store._read_bound(cur, binding, UUID(key), task, scope) for key in keys] for keys in chains
    ]
    limits = [None] * len(sources) if _legacy else _claim_limits(sources)
    results = []
    for docs, limit in zip(sources, limits, strict=True):
        status, reason, body = _terminal(task, scope, docs, claim_limit=limit)
        if status != "completed":
            if len(chains) != 1:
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
    combined["evidence_refs"] = [key for result in results for key in result["evidence_refs"]]
    combined["markdown"] = "\n---\n\n".join(result["markdown"] for result in results)
    if not _legacy:
        combined["limitations"] = list(dict.fromkeys(note for r in results for note in r["limitations"]))
        for dimension in scope.dimensions:
            summary = "，".join(
                c["statement"] for c in combined["claims"]
                if c["dimension_id"] == dimension and c["kind"] == "fact"
            )
            combined["quality_summary"] += f"{dimension} 维度{summary}。"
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
            cur, store, reader, scope, UUID(s["task_id"]), s["chains"], _legacy=policy is None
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
    return validate("ReportView", data)
