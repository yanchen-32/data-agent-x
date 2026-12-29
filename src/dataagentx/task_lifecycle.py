"""仅供服务端调用的已冻结 Scope 任务。版本、事件与终态正文共同追加。"""

from uuid import UUID, uuid4

from .business_admission import CohortReadiness, check_r0_scope
from .claims import MAX_CLAIMS, TOTAL_FACTS, build_claims
from .evidence_store import EvidenceError, EvidenceNotFound, EvidenceStore, canonical
from .investigation_report import render_report
from .scope import BoundaryError


def _conflict():
    return BoundaryError(409, "STATE_CONFLICT", "任务状态或版本已变化")


class _VerifiedChain:
    """只投影当前事务内已授权、校验且明确引用的证据。"""

    def __init__(self, documents):
        self.envelopes = {d["envelope"]["evidence_id"]: d["envelope"] for d in documents}

    def resolve(self, task_id, evidence_id):
        env = self.envelopes.get(evidence_id)
        if env is None or env["task_id"] != task_id:
            raise EvidenceError("缺少当前任务的上游证据")
        return 200, env


def _terminal(task_id, scope, documents, *, claim_limit=None):
    quality = documents[0]["envelope"]
    if quality["kind"] != "quality":
        raise EvidenceError("首项必须为质量证据")
    refs = [d["envelope"]["evidence_id"] for d in documents]
    if quality["payload"]["comparable"]:
        expected = (4, "analysis") if scope.dimensions else (2, "query")
        if (len(refs), documents[-1]["envelope"]["kind"]) != expected:
            raise EvidenceError("完成调查需要完整单维度分析链")
        # 未登记新版渲染策略的历史正文仍按原规则重验。过去无法形成正文的大组使用新摘要。
        legacy = claim_limit is None and (
            not scope.dimensions
            or TOTAL_FACTS + len(documents[-1]["envelope"]["payload"]["results"]) <= MAX_CLAIMS
        )
        args = {
            "task_id": str(task_id),
            "scope": scope,
            "analysis_id": refs[-1],
            "resolver": _VerifiedChain(documents),
            "claim_limit": claim_limit,
            "_legacy": legacy,
        }
        report = render_report(build_claims(**args), **args)
        if report["evidence_refs"] != refs:
            raise EvidenceError("报告与证据引用不一致")
        return "completed", None, report

    details = documents[0]["private"]["details"]
    reasons = details["reasons"]
    blocked = details["outcome"] == "blocked_by_quality"
    if not reasons or blocked != bool(quality["payload"]["issues"]):
        raise EvidenceError("缺少阻断依据")
    templates = []
    if details["readiness"] is not None:
        templates.append("cohort_totals")
        if not CohortReadiness(**details["readiness"]).reasons:
            templates.append("cohort_by_dimension")
    if len(refs) != 1 + len(templates):
        raise EvidenceError("阻断证据数量与执行阶段不一致")
    for doc, template in zip(documents[1:], templates, strict=True):
        env = doc["envelope"]
        if (
            env["kind"] != "query"
            or env["upstream_ids"] != refs[:1]
            or env["payload"]["template_id"] != template
            or env["complete"]
        ):
            raise EvidenceError("查询与阻断证据不匹配")
    body = {
        "task_id": str(task_id),
        "scope_hash": scope.scope_hash,
        "evidence_refs": refs,
        "claims": [],
        "outcome": details["outcome"],
        "reasons": reasons,
    }
    if claim_limit is not None and details["readiness"] and details["readiness"]["empty_windows"]:
        body["empty_windows"] = details["readiness"]["empty_windows"]
    return "insufficient_evidence", "DATA_NOT_COMPARABLE", body


class TaskLifecycle:
    def __init__(self, store: EvidenceStore):
        self.store = store

    def create(self, *, scope, authorization) -> UUID:
        task_id = uuid4()
        binding = self.store._binding(task_id, scope, authorization)
        check_r0_scope(scope)
        with self.store._transaction(readonly=False) as cur:
            cur.execute("""INSERT INTO dax_state.evidence_scopes
                           (task_id,domain_id,scope_id,scope_version,scope_hash,principal_id,auth_version)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""", binding)
            cur.execute("""INSERT INTO dax_state.task_events
                           (task_id,state_version,status,phase,frozen_scope,snapshot_rule_version)
                           VALUES (%s,0,'validating','queued',%s,%s)""",
                        (str(task_id), canonical(scope.as_payload()), scope.snapshot_rule_version))
        return task_id

    def _current(self, cur, binding):
        self.store._require_binding(cur, binding)
        cur.execute("""SELECT state_version,status,phase,reason_code,body,recorded_at,report_id,report_version
                       FROM dax_state.task_events
                       WHERE task_id=%s ORDER BY state_version DESC LIMIT 1""", binding[:1])
        row = cur.fetchone()
        if not row:
            raise EvidenceNotFound("未找到授权的调查任务")
        return dict(zip(("state_version", "status", "phase", "reason_code", "body",
                         "recorded_at", "report_id", "report_version"), row, strict=True))

    def read(self, *, task_id, scope, authorization):
        binding = self.store._binding(task_id, scope, authorization)
        with self.store._transaction(readonly=True) as cur:
            return self._current(cur, binding)

    def start(self, *, task_id, scope, authorization, expected_version):
        self._advance(task_id, scope, authorization, expected_version, None)

    def finish(self, evidence_ids, *, task_id, scope, authorization, expected_version):
        if (type(evidence_ids) is not tuple or not 1 <= len(evidence_ids) <= 4
                or any(type(key) is not UUID for key in evidence_ids) or len(set(evidence_ids)) != len(evidence_ids)):
            raise EvidenceError("需要有序且唯一的证据 UUID")
        self._advance(task_id, scope, authorization, expected_version, evidence_ids)

    def _advance(self, task_id, scope, authorization, expected_version, ids):
        import psycopg2

        binding = self.store._binding(task_id, scope, authorization)
        with self.store._transaction(readonly=False) as cur:
            current = self._current(cur, binding)
            if (type(expected_version) is not int or expected_version != current["state_version"]
                    or current["status"] != ("validating" if ids is None else "running")):
                raise _conflict()
            status, phase, reason, body = "running", "executing", None, None
            if ids is not None:
                docs = [self.store._read_bound(cur, binding, key, task_id, scope) for key in ids]
                status, reason, body = _terminal(task_id, scope, docs)
                phase = "terminal"
            try:
                cur.execute("""INSERT INTO dax_state.task_events
                               (task_id,state_version,status,phase,reason_code,body,report_id,report_version)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (str(task_id), expected_version + 1, status, phase, reason,
                             canonical(body) if body is not None else None,
                             str(uuid4()) if body is not None else None, 1 if body is not None else None))
            except psycopg2.errors.UniqueViolation:
                raise _conflict() from None
