"""仅供受信服务端调用。一次调查的证据在 app_state 中原子追加。"""

from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
from hashlib import sha256
import json
from uuid import UUID, uuid4

from .business_admission import check_r0_scope
from .cohort_investigation import CohortInvestigation, _check_counts
from .contribution import decompose_rate_change
from .quality_query import QUALITY_PROFILE_VERSION
from .query_spec import build_query_spec
from .scope import AuthorizationContext, HASH_PATTERN, SCHEMA_VERSION, ScopeSpec, authorize_scope
from .sql_templates import MAX_RESULT_ROWS, RESULT_PROBE_ROWS, compile_dimension_query, compile_query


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


def _document(task, scope, kind, source_id, version, payload, details, parents=(), *, complete=True):
    private = dict(scope_id=str(scope.scope_id), details=details,
                   upstream_hashes=[p["envelope"]["content_hash"] for p in parents])
    envelope = dict(schema_version=SCHEMA_VERSION, evidence_id=str(uuid4()), task_id=str(task),
                    domain_id=scope.domain_id, scope_version=scope.scope_version, scope_hash=scope.scope_hash,
                    source=dict(source_id=source_id, version=version, content_hash=fingerprint(private)),
                    upstream_ids=[p["envelope"]["evidence_id"] for p in parents],
                    complete=complete, kind=kind, payload=payload)
    envelope["content_hash"] = fingerprint(envelope)
    return dict(envelope=envelope, private=private)


def _analysis(output):
    rows, exact = [], []
    for group in output.groups:
        for term in ("within", "structure", "entry", "exit"):
            value = getattr(group, term)
            if value is None:
                continue
            label = (group.current or group.baseline).row.group_label
            rows.append(dict(name="decomposition_contribution", value=decimal_text(value), unit=output.unit,
                             reason_code=None, dimension_id=output.dimension_id, group_id=group.group_id,
                             group_label=label, contribution_type=term, window_index=None))
            exact.append([value.numerator, value.denominator])
    if not 1 <= len(rows) <= 1000:
        raise EvidenceError("分解结果超过 AnalysisPayload 边界")
    return dict(analysis_id=str(uuid4()), formula_version=output.method, results=rows,
                decomposition_residual=decimal_text(output.residual)), dict(fractions=exact)


def _check_query_source(item, scope, authorization):
    """只重建受信模板和参数，不连接业务库或重跑查询。"""
    request = dict(template_id=item.template_id, scope_hash=scope.scope_hash)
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


def _documents(task, scope, result, authorization, tool):
    check_r0_scope(scope)
    q, ready, comparison = result.quality, result.readiness, result.comparison
    if (result.scope_hash != scope.scope_hash or not q or type(q.complete) is not bool
            or q.scope_hash != scope.scope_hash or q.domain_id != scope.domain_id or q.snapshot_id != scope.snapshot_id
            or q.checked_snapshot_hash != scope.snapshot_hash or not q.rule_version
            or q.rule_version != scope.snapshot_rule_version or q.profile_version != QUALITY_PROFILE_VERSION):
        raise EvidenceError("缺少当前 Scope 的真实质量摘要")
    publish = result.outcome == "ready"
    output = None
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
        if result.dimension_rows:
            with tool("analysis.run"):
                output = decompose_rate_change(result)
    else:
        _stopped_shape(result, scope)

    details = dict(summary=asdict(q), readiness=asdict(ready) if ready else None, scope=scope.as_payload())
    if not publish:
        details.update(outcome=result.outcome, reasons=result.reasons)
    issues = [dict(code=code, severity="critical", count=count, disposition="block")
              for code, count in sorted(Counter(issue.code for issue in q.issues).items())]
    quality = _document(task, scope, "quality", q.snapshot_id, q.profile_version,
                        dict(issues=issues, comparable=publish, checked_snapshot_hash=q.checked_snapshot_hash),
                        details, complete=q.complete)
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
        aggregate = [dict(window_index=r.window_index, paid_orders=r.paid_orders, refunded_orders=r.refunded_orders,
                          rate=decimal_text(r.candidate_rate), dimension_id=item.dimension,
                          group_id=r.group_id if i else None, group_label=r.group_label if i else None) for r in rows]
        payload = dict(query_id=str(uuid4()), template_id=item.template_id, executed_sql_hash=item.executed_sql_hash,
                       rows=aggregate, truncated=item.truncated, reused_from=None)
        queries.append(_document(task, scope, "query", item.template_id, item.template_version, payload,
                                 item.as_record(), [quality], complete=publish))
    chain = [quality, *queries]
    if output:
        payload, details = _analysis(output)
        chain.append(_document(task, scope, "analysis", "decompose_rate_change", output.method,
                               payload, details, queries))
    return chain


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
        kinds = {"quality": [], "query": ["quality"], "analysis": ["query", "query"]}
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
            if (not parent["complete"] or parent["payload"]["issues"]
                    or env["complete"] is not parent["payload"]["comparable"]
                    or (not env["complete"] and env["payload"]["rows"])
                    or (env["complete"] and env["payload"]["truncated"])):
                raise EvidenceError("查询证据与质量处置不一致")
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
        chain = _documents(task_id, scope, result, authorization, tool)
        documents = {d["envelope"]["evidence_id"]: d for d in chain}
        for key in documents:
            _verified(key, documents.get, task_id, scope)
        with self._transaction(readonly=False) as cur:
            cur.execute("""INSERT INTO dax_state.evidence_scopes
                           (task_id,domain_id,scope_id,scope_version,scope_hash,principal_id,auth_version)
                           VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (task_id) DO NOTHING""", binding)
            self._require_binding(cur, binding)
            cur.executemany("""INSERT INTO dax_state.evidences
                               (evidence_id,task_id,domain_id,scope_id,scope_version,scope_hash,document)
                               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                            [(key, *binding[:5], canonical(doc)) for key, doc in documents.items()])
        return tuple(UUID(key) for key in documents)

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

        return _verified(evidence_id, load, task_id, scope)
