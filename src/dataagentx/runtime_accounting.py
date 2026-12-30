"""任务事件中的累计单调时钟与调用账本。仅保存可公开计量所需的数值。"""

from datetime import datetime, timedelta, timezone
from time import monotonic_ns
from uuid import uuid4


class Clock:
    def now(self):
        return monotonic_ns(), datetime.now(timezone.utc)


def utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def elapsed(s, now):
    tick, _ = now
    totals = dict(s["elapsed_ns"])
    if s["phase"] != "terminal":
        delta = tick - s["tick"]
        if delta < 0:
            raise ValueError("单调时钟不属于本次运行")
        phase = s["phase"]
        field = {
            "queued": "queue",
            "pending_requeue": "queue",
            "executing": "active",
            "awaiting_user": "human",
        }.get(phase)
        if field:
            totals[field] += delta
        totals["wall"] += delta
    return totals


def timeout(s, now, limits):
    if s["phase"] in ("terminal", "cancelling"):
        return None
    t = elapsed(s, now)
    for name, limit, status, code in (
        ("queue", "queue_wait_seconds", "failed", "QUEUE_WAIT_TIMEOUT"),
        ("human", "clarification_seconds", "failed", "CLARIFICATION_EXPIRED"),
        ("active", "active_seconds", "budget_exceeded", "ACTIVE_DEADLINE_EXCEEDED"),
    ):
        if t[name] >= limits[limit] * 10**9:
            return status, code
    return None


def timing(s, now):
    t = elapsed(s, now)
    return {
        "accepted_at": s["accepted_at"],
        "first_started_at": s["first_started_at"],
        "queue_wait_ms": t["queue"] // 10**6,
        "active_execution_ms": t["active"] // 10**6,
        "clarification_wait_ms": t["human"] // 10**6,
        "end_to_end_ms": t["wall"] // 10**6,
    }


def budget(s, active_ms):
    calls = [c for c in s["calls"] if c["outcome"] not in ("reserved", "released")]
    models = [c for c in calls if c["kind"] == "model"]
    result = {
        "tool_calls_sent": len(calls) - len(models),
        "model_calls_sent": len(models),
        "accounting_mode": "audited",
        "active_elapsed_ms": active_ms,
        "semantic_repairs": s["repairs"],
        "input_tokens_estimated": sum(c["estimate"] for c in models),
        "output_tokens_requested_cap": sum(c["cap"] for c in models),
    }
    for side, field in (("input", "estimate"), ("output", "cap")):
        result[f"{side}_tokens_known"] = sum(c[side] for c in models if c["usage"] == "known")
        for kind, suffix in (("unknown", "unknown_reserved"), ("pending", "pending")):
            result[f"{side}_tokens_{suffix}"] = sum(c[field] for c in models if c["usage"] == kind)
    result["usage_reconciliation_status"] = (
        "not_applicable"
        if not models
        else "estimate_exceeded"
        if any(c["usage"] == "known" and (c["input"] > c["estimate"] or c["output"] > c["cap"]) for c in models)
        else "pending"
        if any(c["usage"] == "pending" for c in models)
        else "unknown"
        if any(c["usage"] == "unknown" for c in models)
        else "known"
    )
    return result


class LimitReached(Exception):
    pass


class Stopped(Exception):
    """当前任务已经关闭新调用。"""


def reserve(s, limits, name, *, kind="tool", estimate=0, cap=0):
    if (
        kind not in ("tool", "model")
        or any(type(x) is not int or x < 0 for x in (estimate, cap))
        or (kind == "model" and not (estimate and cap))
    ):
        raise ValueError("无效的调用预留")
    used = [c for c in s["calls"] if c["outcome"] != "released"]
    if (
        sum(c["kind"] == kind for c in used) >= limits[kind + "_calls"]
        or sum(c["estimate"] for c in used) + estimate > limits["input_tokens"]
        or sum(c["cap"] for c in used) + cap > limits["output_tokens"]
        or budget(s, 0)["usage_reconciliation_status"] == "estimate_exceeded"
    ):
        raise LimitReached()
    call = {
        "call_id": str(uuid4()),
        "kind": kind,
        "name": name,
        "estimate": estimate,
        "cap": cap,
        "outcome": "reserved",
        "usage": "not_sent",
        "scope_hash": s["scope_hash"],
    }
    s["calls"].append(call)
    return call


def dispatch(call, now, remaining):
    if call["outcome"] != "reserved" or remaining <= 0:
        raise LimitReached()
    tick, wall = now
    call.update(
        outcome="dispatched",
        usage="pending" if call["kind"] == "model" else "not_applicable",
        tick=tick,
        dispatch_at=utc(wall),
        deadline=utc(wall + timedelta(seconds=remaining)),
    )


def settle(call, now, outcome, usage=None):
    if call["outcome"] != "dispatched":
        raise ValueError("调用尚未发送或已结算")
    if outcome not in ("returned", "error", "abandoned", "cancelled", "unknown"):
        raise ValueError("调用结算状态无效")
    if call["kind"] == "model":
        if usage is None:
            call.update(usage="unknown")
        else:
            if len(usage) != 2 or any(type(x) is not int or x < 0 for x in usage):
                raise ValueError("无效的模型用量")
            call.update(usage="known", input=usage[0], output=usage[1])
    call.update(outcome=outcome, duration_ms=max(0, now[0] - call["tick"]) // 10**6)


def close_calls(s, now):
    for call in s["calls"]:
        if call["outcome"] == "reserved":
            call["outcome"] = "released"
        elif call["outcome"] == "dispatched":
            settle(call, now, "abandoned")


def call_record(task_id, call):
    """结清的真实调用。内部 token 估算、预留与单调时钟保留在事件中。"""
    from .http_contract import validate

    record = {
        key: call[key]
        for key in (
            "call_id",
            "logical_operation_id",
            "attempt",
            "kind",
            "name",
            "scope_hash",
            "dispatch_at",
            "deadline",
            "outcome",
            "duration_ms",
        )
    }
    usage = {"price_config_id": None, "estimated_cost": None, "currency": None}
    if call["kind"] == "tool":
        usage.update(status="known", input_tokens=0, output_tokens=0)
    else:
        usage.update(status=call["usage"], input_tokens=call.get("input"), output_tokens=call.get("output"))
        if "pricing" in call:
            from .provider_run import priced_usage

            usage.update(priced_usage(call))
    return validate("CallRecord", dict(**record, task_id=task_id, usage=usage, contract_version="1.2"))
