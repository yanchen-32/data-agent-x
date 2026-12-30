"""仅供受信服务端调用。支持整链归档及受管任务的分步追加。"""

import json
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
from uuid import UUID, uuid4

from .business_admission import check_r0_scope
from .cohort_investigation import CohortInvestigation, _check_counts
from .contribution import decompose_rate_change
from .quality_query import QUALITY_PROFILE_VERSION
from .query_spec import build_query_spec
from .scope import (
    HASH_PATTERN,
    SCHEMA_VERSION,
    AuthorizationContext,
    ScopeSpec,
    authorize_scope,
)
from .sql_templates import (
    MAX_RESULT_ROWS,
    RESULT_PROBE_ROWS,
    compile_dimension_query,
    compile_query,
)


class EvidenceError(ValueError):
    """证据不可用，不向调用方暴露其他任务的内容。"""


class EvidenceNotFound(EvidenceError):
    """当前任务范围内找不到目标，禁止向外区分具体原因。"""


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value) -> str:
    return sha256(canonical(value).encode("utf-8")).hexdigest()


def decimal_text(value: Fraction) -> str:
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        amount = Decimal(value.numerator) / Decimal(value.denominator)
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _document(task, scope, kind, source_id, version, payload, details, parents=(), *, complete=True, call_id=None):
    private = {
        "scope_id": str(scope.scope_id),
        "details": details,
        "upstream_hashes": [p["envelope"]["content_hash"] for p in parents],
    }
    if call_id is not None:
        private["call_id"] = str(UUID(call_id))
    envelope = {
        "schema_version": SCHEMA_VERSION,
        "evidence_id": str(uuid4()),
        "task_id": str(task),
        "domain_id": scope.domain_id,
        "scope_version": scope.scope_version,
        "scope_hash": scope.scope_hash,
        "source": {"source_id": source_id, "version": version, "content_hash": fingerprint(private)},
        "upstream_ids": [p["envelope"]["evidence_id"] for p in parents],
        "complete": complete,
        "kind": kind,
        "payload": payload,
    }
    envelope["content_hash"] = fingerprint(envelope)
    return {"envelope": envelope, "private": private}


def _analysis(output):
    rows, exact = [], []
    for group in output.groups:
        for term in ("within", "structure", "entry", "exit"):
            value = getattr(group, term)
            if value is None:
                continue
            label = (group.current or group.baseline).row.group_label
            rows.append(
                {
                    "name": "decomposition_contribution",
                    "value": decimal_text(value),
                    "unit": output.unit,
                    "reason_code": None,
                    "dimension_id": output.dimension_id,
                    "group_id": group.group_id,
                    "group_label": label,
                    "contribution_type": term,
                    "window_index": None,
                }
            )
            exact.append([value.numerator, value.denominator])
    if not 1 <= len(rows) <= 1000:
        raise EvidenceError("分解结果超过 AnalysisPayload 边界")
    return {
        "analysis_id": str(uuid4()),
        "formula_version": output.method,
        "results": rows,
        "decomposition_residual": decimal_text(output.residual),
    }, {"fractions": exact}


def _check_query_source(item, scope, authorization):
    """只重建受信模板和参数，不连接业务库或重跑查询。"""
    request = {"template_id": item.template_id, "scope_hash": scope.scope_hash}
    if item.dimension is not None:
        request["dimension"] = item.dimension
    spec = build_query_spec(request, scope=scope, authorization=authorization)
    compiled = (compile_query(spec, with_latest_payment=True) if spec.dimension is None
                else compile_dimension_query(spec))
    if (item.template_version != compiled.template_version
            or item.parameter_names != tuple(sorted(compiled.parameters))
            or item.parameters_sha256 != fingerprint(compiled.parameters)):
        raise EvidenceError("查询来源与受信模板版本或参数不一致")


def _stopped_shape(result, scope):
    """按真实执行顺序核对阻断原因、准入结果及已执行查询数量。"""
    q, ready = result.quality, result.readiness
    if result.comparison is not None or result.category_rows or result._other_dimension_rows:
        raise EvidenceError("阻断调查不得携带比较或分组结果")
    if q.issues:
        outcome = "blocked_by_quality"
        reasons = tuple(dict.fromkeys(issue.reason for issue in q.issues))
        count = 0
    else:
        outcome = "insufficient_evidence"
        if not q.complete:
            reasons, count = ("缺少完整质量证据",), 0
        elif ready and ready.reasons:
            reasons, count = ready.reasons, 1
        else:
            reasons, count = ("分组结果超出查询行数上限",), 2
    if (result.outcome != outcome or result.reasons != reasons
            or (ready is None) != (count == 0) or len(result.query_evidence) != count):
        raise EvidenceError("调查状态、原因与执行阶段不一致")
    if result._execution_scope_id != scope.scope_id:
        raise EvidenceError("缺少当前 Scope 的受控执行来源")


def _query_documents(task, scope, result, authorization, *, call_ids=(), total_query_id=None, prior=()):
    check_r0_scope(scope)
    if call_ids and (len(call_ids) != 1 + len(result.query_evidence) or len(set(call_ids)) != len(call_ids)):
        raise EvidenceError("每份质量与查询证据需要各自的调用 ID")
    q, ready, comparison = result.quality, result.readiness, result.comparison
    if (result.scope_hash != scope.scope_hash or not q or type(q.complete) is not bool
            or q.scope_hash != scope.scope_hash or q.domain_id != scope.domain_id or q.snapshot_id != scope.snapshot_id
            or q.checked_snapshot_hash != scope.snapshot_hash or not q.rule_version
            or q.rule_version != scope.snapshot_rule_version or q.profile_version != QUALITY_PROFILE_VERSION):
        raise EvidenceError("缺少当前 Scope 的真实质量摘要")
    publish = result.outcome == "ready"
    totals = ()
    if publish:
        if (result.reasons or not comparison or not ready or ready.empty_windows != ()
                or ready.all_orders_mature is not True or ready.payments_watermark_covered is not True
                or ready.refunds_watermark_covered is not True or not q.complete or q.issues != ()):
            raise EvidenceError("调查未通过质量与可比性检查")
        totals = comparison.baseline, comparison.current
        for i, row in enumerate(totals):
            _check_counts(row, "总体")
            if type(row.window_index) is not int or row.window_index != i or hasattr(row, "group_id"):
                raise EvidenceError("总体行身份错误")
        if len(result.query_evidence) != (2 if result.dimension_rows else 1):
            raise EvidenceError("缺少匹配的查询执行证据")
    else:
        _stopped_shape(result, scope)

    details = {"summary": asdict(q), "readiness": asdict(ready) if ready else None, "scope": scope.as_payload()}
    if not publish:
        details.update(outcome=result.outcome, reasons=result.reasons)
    issues = [{"code": code, "severity": "critical", "count": count, "disposition": "block"}
              for code, count in sorted(Counter(issue.code for issue in q.issues).items())]
    if prior:
        # 第二个维度起只签发新分组。旧质量与总体必须属于同次执行，不能重造调用和证据。
        quality, previous = prior
        if (len(result.query_evidence) != 2 or not (publish or result.truncated)
                or not quality["envelope"]["payload"]["comparable"] or not previous["envelope"]["complete"]
                or previous["envelope"]["upstream_ids"] != [quality["envelope"]["evidence_id"]]
                or canonical(quality["private"]["details"]["summary"]) != canonical(asdict(q))
                or canonical(quality["private"]["details"]["readiness"]) != canonical(asdict(ready))
                or canonical(previous["private"]["details"]) != canonical(result.query_evidence[0].as_record())
                or tuple(d["private"]["call_id"] for d in prior) != tuple(call_ids[:2])):
            raise EvidenceError("不能复用不同口径或未通过核验的质量与总体")
    else:
        quality = _document(task, scope, "quality", q.snapshot_id, q.profile_version,
                            {"issues": issues, "comparable": publish, "checked_snapshot_hash": q.checked_snapshot_hash},
                            details, complete=q.complete, call_id=call_ids[0] if call_ids else None)
    queries = []
    for i, item in enumerate(result.query_evidence):
        rows = result.dimension_rows if i else totals
        truncated = not publish and i == 1
        expected_count = len(rows) if publish else MAX_RESULT_ROWS if truncated else 2
        expected_probe = RESULT_PROBE_ROWS if truncated else expected_count
        if (item.template_id != ("cohort_by_dimension" if i else "cohort_totals")
                or (item.dimension not in scope.dimensions if i else item.dimension is not None)
                or item.truncated != truncated or not item.template_version or item.row_count != expected_count
                or item.probed_row_count != expected_probe or item.snapshot_rule_version != q.rule_version
                or item.quality_checked_snapshot_hash != scope.snapshot_hash or item.quality_profile_version != q.profile_version
                or not HASH_PATTERN.fullmatch(item.executed_sql_hash) or not HASH_PATTERN.fullmatch(item.parameters_sha256)
                or any(getattr(item, key) != getattr(scope, key) for key in (
                    "scope_hash", "scope_version", "snapshot_id", "snapshot_hash", "domain_id",
                    "metric_id", "metric_version", "payments_through", "refunds_through"))):
            raise EvidenceError("查询证据与 Scope、质量或行数不一致")
        _check_query_source(item, scope, authorization)
        aggregate = [
            {
                "window_index": r.window_index,
                "paid_orders": r.paid_orders,
                "refunded_orders": r.refunded_orders,
                "rate": decimal_text(r.candidate_rate),
                "dimension_id": item.dimension,
                "group_id": r.group_id if i else None,
                "group_label": r.group_label if i else None,
            }
            for r in rows
        ]
        if prior and i == 0:
            if publish and previous["envelope"]["payload"]["rows"] != aggregate:
                raise EvidenceError("复用总体与调查计数不一致")
            queries.append(previous)
            continue
        query_id = UUID(total_query_id) if i == 0 and total_query_id else uuid4()
        payload = {
            "query_id": str(query_id),
            "template_id": item.template_id,
            "executed_sql_hash": item.executed_sql_hash,
            "rows": aggregate,
            "truncated": item.truncated,
            "reused_from": None,
        }
        queries.append(
            _document(
                task,
                scope,
                "query",
                item.template_id,
                item.template_version,
                payload,
                item.as_record(),
                [quality],
                complete=publish,
                call_id=call_ids[i + 1] if call_ids else None,
            )
        )
    return [quality, *queries]


def _analysis_document(task, scope, result, queries, *, call_id=None):
    output = decompose_rate_change(result)
    payload, details = _analysis(output)
    return _document(
        task, scope, "analysis", "decompose_rate_change", output.method, payload, details, queries, call_id=call_id
    )


def _verified(root, load, task, scope):
    """从请求的 ID 沿父边读取，验证身份、拓扑及两层摘要。"""
    active, done = set(), {}

    def visit(key):
        if key in active:
            raise EvidenceError("循环依赖")
        if key in done:
            return done[key]
        if len(active) >= 3:
            raise EvidenceError("依赖层级无效")
        active.add(key)
        document = load(key)
        if document is None:
            if len(active) == 1:
                raise EvidenceNotFound("证据或上游缺失")
            raise EvidenceError("证据或上游缺失")
        env, private = document["envelope"], document["private"]
        if (env["evidence_id"] != key or env["task_id"] != str(task) or env["domain_id"] != scope.domain_id
                or env["scope_hash"] != scope.scope_hash or env["scope_version"] != scope.scope_version
                or private["scope_id"] != str(scope.scope_id) or type(env["complete"]) is not bool):
            raise EvidenceError("证据身份或 Scope 不匹配")
        ids = env["upstream_ids"]
        if len(ids) > 2 or len(set(ids)) != len(ids):
            raise EvidenceError("上游关系无效")
        parents = [visit(parent)["envelope"] for parent in ids]
        kinds = {"quality": [], "query": ["quality"], "analysis": ["query", "query"], "knowledge": []}
        if [p["kind"] for p in parents] != kinds.get(env["kind"]):
            raise EvidenceError("上游证据类型不匹配")
        if env["kind"] == "quality":
            summary = private["details"]["summary"]
            if (env["complete"] is not summary["complete"]
                    or env["payload"]["checked_snapshot_hash"] != scope.snapshot_hash
                    or (env["payload"]["comparable"] and (not env["complete"] or summary["issues"]))):
                raise EvidenceError("质量完整性与证据不符")
        if env["kind"] == "query":
            parent = parents[0]
            # 有效总体可被多个维度复用。某个分组触发限额时保留原质量与总体的结论，
            # 仅该查询不完整，并由调查入口阻断本次报告。
            comparable = parent["payload"]["comparable"]
            truncated = env["payload"]["truncated"]
            if (not parent["complete"] or parent["payload"]["issues"]
                    or env["complete"] is not (comparable and not truncated)
                    or (truncated and (env["payload"]["template_id"] != "cohort_by_dimension"
                                       or private["details"]["truncated"] is not True
                                       or private["details"]["probed_row_count"] != RESULT_PROBE_ROWS))
                    or (not env["complete"] and env["payload"]["rows"])
                    or (env["complete"] and env["payload"]["truncated"])):
                raise EvidenceError("查询证据与质量处置不一致")
        if env["kind"] == "knowledge":
            details = private["details"]
            if (not env["complete"] or details["knowledge_snapshot_id"] != scope.knowledge_snapshot_id
                    or details["knowledge_snapshot_hash"] != scope.knowledge_snapshot_hash
                    or env["source"]["version"] != env["payload"]["document_version"]):
                raise EvidenceError("规则片段与冻结知识版本不符")
        if env["kind"] == "analysis" and (
            not env["complete"] or not all(p["complete"] for p in parents)
            or [p["payload"]["template_id"] for p in parents] != ["cohort_totals", "cohort_by_dimension"]
            or parents[0]["upstream_ids"] != parents[1]["upstream_ids"]
        ):
            raise EvidenceError("分析输入须来自同次质量检查")
        if (private["upstream_hashes"] != [p["content_hash"] for p in parents]
                or env["source"]["content_hash"] != fingerprint(private)
                or env["content_hash"] != fingerprint({k: v for k, v in env.items() if k != "content_hash"})):
            raise EvidenceError("证据内容哈希不一致")
        active.remove(key)
        done[key] = document
        return document

    try:
        return visit(str(root))
    except (KeyError, TypeError, IndexError) as exc:
        raise EvidenceError("证据结构无效") from exc


def _connect():
    import psycopg2

    return psycopg2.connect(dbname="app_state", user="dax_evidence", connect_timeout=5)


class EvidenceStore:
    """连接工厂由部署端注入。任务 ID 和授权对象由受信服务端提供。"""

    def __init__(self, connect=_connect):
        self._connect = connect

    @contextmanager
    def _transaction(self, *, readonly):
        import psycopg2

        try:
            with closing(self._connect()) as conn:
                conn.set_session(isolation_level="REPEATABLE READ", readonly=readonly, autocommit=False)
                with conn, conn.cursor() as cur:
                    cur.execute("SELECT current_database(), session_user, current_user")
                    if cur.fetchone() != ("app_state", "dax_evidence", "dax_evidence"):
                        raise EvidenceError("证据存储目标错误")
                    yield cur
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            raise ConnectionError("证据数据库暂不可用") from exc

    @staticmethod
    def _binding(task_id, scope, authorization):
        authorize_scope(scope, authorization)
        if type(task_id) is not UUID:
            raise EvidenceError("需要服务端任务 UUID")
        return (str(task_id), scope.domain_id, str(scope.scope_id), scope.scope_version, scope.scope_hash,
                authorization.principal_id, authorization.auth_version)

    @staticmethod
    def _require_binding(cur, binding):
        cur.execute("""SELECT 1 FROM dax_state.evidence_scopes
                       WHERE (task_id,domain_id,scope_id,scope_version,scope_hash,principal_id,auth_version)
                       = (%s,%s,%s,%s,%s,%s,%s)""", binding)
        if not cur.fetchone():
            raise EvidenceNotFound("未找到授权的任务范围")

    def save(self, result: CohortInvestigation, *, task_id: UUID, scope: ScopeSpec,
             authorization: AuthorizationContext, tool=nullcontext) -> tuple[UUID, ...]:
        binding = self._binding(task_id, scope, authorization)
        chain = _query_documents(task_id, scope, result, authorization)
        if result.dimension_rows:
            with tool("analysis.run"):
                chain.append(_analysis_document(task_id, scope, result, chain[1:]))
        with self._transaction(readonly=False) as cur:
            cur.execute("""INSERT INTO dax_state.evidence_scopes
                           (task_id,domain_id,scope_id,scope_version,scope_hash,principal_id,auth_version)
                           VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (task_id) DO NOTHING""", binding)
            self._append_bound(cur, binding, task_id, scope, chain)
        return tuple(UUID(doc["envelope"]["evidence_id"]) for doc in chain)

    def _append_bound(self, cur, binding, task_id, scope, chain, *, prior=()):
        """分步追加时，prior 是本事务内按绑定读回的原始上游，不能重发 ID。"""
        self._require_binding(cur, binding)
        documents = {d["envelope"]["evidence_id"]: d for d in (*prior, *chain)}
        if len(documents) != len(prior) + len(chain):
            raise EvidenceError("证据 ID 重复")
        for doc in chain:
            _verified(doc["envelope"]["evidence_id"], documents.get, task_id, scope)
        cur.executemany("""INSERT INTO dax_state.evidences
                           (evidence_id,task_id,domain_id,scope_id,scope_version,scope_hash,document)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        [(doc["envelope"]["evidence_id"], *binding[:5], canonical(doc)) for doc in chain])

    def read(self, evidence_id: UUID, *, task_id: UUID, scope: ScopeSpec, authorization: AuthorizationContext) -> dict:
        binding = self._binding(task_id, scope, authorization)
        with self._transaction(readonly=True) as cur:
            self._require_binding(cur, binding)

            return self._read_bound(cur, binding, evidence_id, task_id, scope)

    @staticmethod
    def _read_bound(cur, binding, evidence_id, task_id, scope):
        """调用方须在同一事务内先验证任务绑定。"""
        def load(key):
            cur.execute("""SELECT document FROM dax_state.evidences
                           WHERE (evidence_id,task_id,domain_id,scope_id,scope_version,scope_hash)
                           = (%s,%s,%s,%s,%s,%s)""", (str(UUID(key)), *binding[:5]))
            row = cur.fetchone()
            return json.loads(row[0]) if row else None

        doc = _verified(evidence_id, load, task_id, scope)
        if doc["envelope"]["kind"] == "knowledge":
            from .knowledge_evidence import verify_origin

            verify_origin(cur, scope, doc)
        return doc
