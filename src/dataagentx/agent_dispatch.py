"""模型请求与业务工具共用任务账本、派发锁和期限。等待期间不持事务。"""

import logging
from contextlib import contextmanager
from datetime import timedelta
from threading import Lock
from time import monotonic, sleep
from uuid import uuid4

from .agent_policy import TOOL_REGISTRY, PlanFailure, Repairable, authorize_action
from .agent_provider import ModelReply, NotSent
from .evidence_store import EvidenceError, fingerprint
from .knowledge_policy import arguments as search_arguments
from .runtime_accounting import (
    LimitReached,
    Stopped,
    budget,
    dispatch,
    reserve,
    settle,
    utc,
)
from .runtime_events import append

logger = logging.getLogger(__name__)
OUTPUT_CAP = 500
POLICY = {
    "version": "1.2",
    "instruction": "只提出一个已授权的结构化动作。保留全部必需维度，不改口径，检查不完整时停止分析。",
    "tools": dict(TOOL_REGISTRY),
    "finish": {"candidate_claims": [], "limitations": []},
}
KNOWLEDGE_POLICY = {
    **POLICY,
    "tools": {**TOOL_REGISTRY, "knowledge.search": ("query", "top_k", "scope_hash")},
}


def _context(state, scope, completed, feedback, expected=None):
    observations = []
    for call in state["calls"]:
        if call["kind"] != "tool" or call["outcome"] != "returned":
            continue
        if call["name"] == "quality.check":
            observations = []
        observations.append(
            {
                "name": call["name"],
                "template_id": call.get("template_id"),
                "result": call.get("result") or call["observation"],
            }
        )
    models = [c for c in state["calls"] if c["kind"] == "model" and c["outcome"] != "released"]
    knowledge = state.get("knowledge")
    if knowledge and expected in ("sql.query", "analysis.run"):
        # 每次分组使用相同的已登记质量与总体调用，只传本维度需要的真实回执。
        observations = observations[:2] + (observations[-1:] if expected == "analysis.run" else [])
    context = {
        "policy": KNOWLEDGE_POLICY if knowledge else POLICY,
        "turn": len(models) + 1,
        "scope": scope.as_payload(),
        "completed_dimensions": list(completed),
        "observations": observations,
        "feedback": feedback,
        "history": [c.get("decision", c.get("reason_code")) for c in models[-2:]],
    }
    if knowledge and expected == "knowledge.search":
        context["knowledge_search"] = search_arguments(scope, knowledge)
    return context


class _ModelSession:
    """与 SQL 会话共用中止入口。一次请求最多调用一次本地中止。"""

    def __init__(self, provider):
        self.provider = provider
        self.handle = self.sent_call = None
        self.closed = False
        self.lock = Lock()

    def cancel(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
        if self.handle is not None:
            self.provider.abort_local(self.handle)

    def close(self):
        self.cancel()


def _start(runtime, task, request, call_id):
    session = _ModelSession(runtime.provider)
    failure = None
    # 适配器接收与数据库提交无法原子化。先记录进入派发窗口的时间，
    # 此时仍是预留。进程幸存时由实际回执或已证未发的裁决取代它。
    with runtime._gate(task) as (cur, state, now, _, _):
        if state["status"] != "running" or state["cancel_requested"]:
            raise Stopped()
        call = runtime._reservation(state, call_id)
        call["dispatch_window"] = {
            "opened_at": utc(now[1]),
            "deadline": utc(now[1] + timedelta(seconds=runtime._remaining(state, now))),
        }
        append(cur, state, now)
    # 上次提交期间可能已取消、到期或撤权。这里必须再次裁决。
    with runtime._gate(task) as (cur, state, now, _, _):
        if state["status"] != "running" or state["cancel_requested"]:
            raise Stopped()
        call = runtime._reservation(state, call_id)
        left = runtime._remaining(state, now)
        if left <= 0:
            raise LimitReached()
        del call["dispatch_window"]
        runtime.connections[str(task)] = session
        deadline = monotonic() + left
        try:
            session.handle = session.provider.begin(request, call_id)
        except NotSent:
            call.update(outcome="released", reason_code="MODEL_NOT_SENT")
            failure = "MODEL_NOT_SENT"
        except Exception:  # noqa: BLE001
            # 只有显式 NotSent 才能释放，启动回执丢失一律保守记入。
            failure = "MODEL_DISPATCH_UNKNOWN"
        if failure != "MODEL_NOT_SENT":
            dispatch(call, now, left)
            if failure:
                settle(call, runtime.clock.now(), "unknown")
                call["reason_code"] = failure
            session.sent_call = call.copy()
        append(cur, state, runtime.clock.now())
    if failure:
        raise PlanFailure(failure)
    return session, deadline


def recover_dispatch(call):
    """仅在旧进程消失且进入派发窗口后无回执时保守占额，不推断实际到达时间。"""
    if call["outcome"] != "reserved":
        return
    model = call["kind"] == "model"
    window = call.get("dispatch_window" if model else "sql_dispatch_window")
    if window is None:
        return
    call.update(
        outcome="unknown",
        usage="unknown" if model else "not_applicable",
        reason_code="MODEL_DISPATCH_UNKNOWN" if model else "SQL_DISPATCH_UNKNOWN",
        dispatch_at=window["opened_at"],
        deadline=window["deadline"],
        duration_ms=0,  # 已持久化的窗口内等待时长。不可用重启停机时间补算。
    )


def _wait(session, deadline):
    try:
        raw = session.provider.await_result(session.handle, max(0, deadline - monotonic()))
        reply = session.provider.normalize_response(raw)
        if not isinstance(reply, ModelReply):
            raise TypeError
        usage = reply.usage
        if usage is not None and (
            type(usage) is not tuple or len(usage) != 2 or any(type(n) is not int or n < 0 for n in usage)
        ):
            raise ValueError
        return reply, None
    except TimeoutError:
        session.cancel()
        return None, "MODEL_TIMEOUT"
    except Exception:  # noqa: BLE001
        session.cancel()
        return None, "MODEL_ERROR"
    finally:
        session.closed = True


def _late(runtime, task, call_id, reply):
    """迟到响应只补记调用用量。正文不解析，不产生新的调查事件。"""
    with runtime.store._transaction(readonly=False) as cur:
        cur.execute(
            """INSERT INTO dax_state.late_model_results(call_id,received_at,input_tokens,output_tokens)
               SELECT call_id,%s,%s,%s FROM dax_state.call_records
               WHERE task_id=%s AND call_id=%s AND record->>'kind'='model'
               ON CONFLICT DO NOTHING""",
            (
                runtime.clock.now()[1],
                *(reply.usage or (None, None)),
                str(task),
                call_id,
            ),
        )
    logger.info("迟到模型响应已隔离 task=%s call=%s", task, call_id)


@contextmanager
def _settlement_gate(runtime, task, session, reply):
    """结算事务失败时，在取消或到期收尾接管前留下用量，不保留未提交的动作。"""
    received_at = runtime.clock.now()
    with runtime.lock:
        try:
            with runtime._gate(task) as values:
                yield values
        except Stopped:
            # 闸门已提交终态，迟到用量只能独立归档。
            raise
        except Exception:
            if reply and reply.usage is not None:
                settle(session.sent_call, received_at, "returned", reply.usage)
            raise


def _attempt(runtime, task, context, logical, attempt, *, expected, dimension, query_ids):
    provider = runtime.provider
    request = provider.prepare_request(context, OUTPUT_CAP)
    estimate = provider.estimate_input(request)
    with runtime._gate(task) as (cur, s, now, _, _):
        call = reserve(
            s,
            runtime.limits,
            "planner",
            kind="model",
            estimate=estimate,
            cap=OUTPUT_CAP,
        )
        if runtime.provider_run is not None:
            runtime.provider_run.admit(cur, task, call)
        call.update(
            logical_operation_id=logical,
            attempt=attempt,
            scope_version=s["scope_version"],
            request_hash=fingerprint(request),
        )
        append(cur, s, now)
        call_id = call["call_id"]
    session, deadline = _start(runtime, task, request, call_id)
    reply, error = _wait(session, deadline)
    decision = repair = None
    try:
        with _settlement_gate(runtime, task, session, reply) as (cur, s, now, reader, scope):
            call = s["calls"][-1]
            if call["call_id"] != call_id or call["kind"] != "model":
                raise EvidenceError("不能结算其他模型请求")
            settle(
                call,
                now,
                "error" if error else "returned",
                reply.usage if reply else None,
            )
            if reply:
                try:
                    decision = authorize_action(
                        reply.text,
                        scope=scope,
                        auth=reader.auth,
                        expected=expected,
                        dimension=dimension,
                        query_ids=query_ids,
                        knowledge=s.get("knowledge"),
                    )
                    call.update(
                        decision=decision.name,
                        decision_summary=decision.summary,
                        arguments=decision.arguments,
                    )
                except Repairable as exc:
                    if s["repairs"] < runtime.limits["semantic_repairs_per_task"]:
                        s["repairs"] += 1
                        repair = str(exc)
                    else:
                        error = str(exc)
                except PlanFailure as exc:
                    error = str(exc)
            call["reason_code"] = error or repair
            append(cur, s, runtime.clock.now())
    except Stopped:
        if reply:
            _late(runtime, task, call_id, reply)
        raise
    return decision, repair, error


def decide(runtime, task, *, completed, expected, dimension=None, query_ids=()):
    """暂时失败保留逻辑操作 ID，语义修正按新请求计入同一任务总账。"""
    feedback = None
    while True:
        logical = str(uuid4())
        attempts = 1 + runtime.limits["transient_retries_per_operation"]
        for attempt in range(1, attempts + 1):
            with runtime._gate(task) as (_, s, _, _, scope):
                if budget(s, 0)["model_calls_sent"] >= runtime.limits["model_calls"]:
                    raise LimitReached()
                context = _context(s, scope, completed, feedback, expected)
            decision, repair, error = _attempt(
                runtime,
                task,
                context,
                logical,
                attempt,
                expected=expected,
                dimension=dimension,
                query_ids=query_ids,
            )
            if decision:
                return decision
            if repair:
                feedback = repair
                break
            if error != "MODEL_TIMEOUT" or attempt == attempts:
                raise PlanFailure(error)
            sleep(0.25 * attempt)
