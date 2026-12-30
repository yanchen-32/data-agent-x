"""有界反馈调查。规划器只提议下一步，服务端执行强制检查并决定发布。"""

from .agent_dispatch import decide
from .agent_evidence import (
    analysis_inputs,
    archive_analysis,
    archive_queries,
    record_totals,
)
from .cohort_investigation import continue_dimension, investigate_totals
from .evidence_store import _analysis_document
from .knowledge_catalog import KnowledgeUnavailable, load_approved
from .knowledge_evidence import archive_hits
from .knowledge_policy import arguments as search_arguments
from .runtime_events import append
from .runtime_postgres import ReadSession


def _archive(runtime, task, result, *, reuse=()):
    with runtime._gate(task) as (cur, state, _, reader, scope):
        ids = archive_queries(runtime.store, cur, state, scope, reader.auth, result, reuse=reuse)
        append(cur, state, runtime.clock.now())
        return ids


def _analyze(runtime, task, ids, dimension):
    with runtime._gate(task) as (cur, state, _, reader, scope):
        result, docs = analysis_inputs(runtime.store, cur, state, scope, reader.auth, ids, dimension)
    with runtime._tool(task, "analysis.run") as call_id:
        analysis = _analysis_document(task, scope, result, docs[1:], call_id=call_id)
    with runtime._gate(task) as (cur, state, _, reader, scope):
        key = archive_analysis(runtime.store, cur, state, scope, reader.auth, docs, analysis)
        append(cur, state, runtime.clock.now())
        return key


def _search(runtime, task, request):
    session = ReadSession()
    with runtime._tool(task, "knowledge.search", session=session) as call_id:
        # 先完成派发记账和身份复核，退出协调锁再等待目录。取消不能被目录锁阻塞。
        with runtime._gate(task) as (_, state, now, reader, scope):
            left = min(runtime.limits["sql_seconds"], runtime._remaining(state, now))
        try:
            with runtime.store._transaction(readonly=True) as cur, session.reading(cur, left):
                catalog = load_approved(cur, scope)
            session.checkpoint()
            hits = catalog.search(
                request["query"],
                scope=scope,
                authorization=reader.auth,
                top_k=request["top_k"],
                checkpoint=session.checkpoint,
            )
        finally:
            session.close()
    with runtime._gate(task) as (cur, state, _, reader, scope):
        ids = archive_hits(runtime.store, cur, state, scope, reader.auth, call_id, request, hits)
        append(cur, state, runtime.clock.now())
        return ids


def run_agent(runtime, task, scope, reader, connect, tool, *, knowledge=None):
    completed, chains = [], []
    planning = runtime.provider is not None
    options = {
        "scope": scope,
        "authorization": reader.auth,
        "connect": connect,
        "tool": tool,
    }
    for dimension in scope.dimensions or (None,):
        # 仅登记知识的路径在同一次调查中复用首个总体。每维仍重检业务快照和授权。
        reuse = chains[0][:2] if knowledge and chains else ()
        if not reuse:
            base = investigate_totals(
                {"template_id": "cohort_totals", "scope_hash": scope.scope_hash}, **options
            )
            if not base.quality:
                runtime._stop(task, "insufficient_evidence", "QUALITY_EVIDENCE_MISSING")
                return
            if base.outcome != "ready":
                runtime._finish(task, [_archive(runtime, task, base)])
                return
            if dimension is None:
                chains.append(_archive(runtime, task, base))
                break
            with runtime._gate(task) as (cur, state, now, _, current_scope):
                record_totals(state, current_scope, base)
                append(cur, state, now)
        if planning:
            args = decide(
                runtime, task, completed=completed, expected="sql.query", dimension=dimension
            ).arguments
        else:
            args = {
                "scope_hash": scope.scope_hash,
                "template_id": "cohort_by_dimension",
                "dimension": dimension,
            }
        grouped = continue_dimension(args, base, **options)
        chain = _archive(runtime, task, grouped, reuse=reuse)
        if grouped.truncated:
            if planning:
                decide(runtime, task, completed=completed, expected="finish")
            runtime._finish(task, [chain])
            return
        ids = chain[1:]
        if planning:
            plan = decide(
                runtime,
                task,
                completed=completed,
                expected="analysis.run",
                dimension=dimension,
                query_ids=ids,
            )
            ids = plan.arguments["query_evidence_ids"]
        chain.append(_analyze(runtime, task, ids, dimension))
        chains.append(chain)
        completed.append(dimension)
    if knowledge:
        request = search_arguments(scope, knowledge)
        if planning:
            request = decide(runtime, task, completed=completed, expected="knowledge.search").arguments
        try:
            keys = _search(runtime, task, request)
        except KnowledgeUnavailable:
            runtime._stop(task, "insufficient_evidence", "KNOWLEDGE_UNAVAILABLE")
            return
        if not keys:
            runtime._stop(task, "insufficient_evidence", "KNOWLEDGE_INCOMPLETE")
            return
        chains.append(keys)
    if planning:
        decide(runtime, task, completed=completed, expected="finish")
    runtime._finish(task, chains)
