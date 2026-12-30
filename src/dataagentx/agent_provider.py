"""DD03 规划适配协议和无网络的确定性反馈模型。"""

import json
from dataclasses import dataclass, field
from threading import Event
from typing import Protocol

from .evidence_store import canonical, fingerprint


class NotSent(Exception):
    """适配器能证明下游未接受请求。其他启动异常保守占额。"""


@dataclass(frozen=True, slots=True)
class ModelReply:
    text: str
    usage: tuple[int, int] | None


class PlanningProvider(Protocol):
    """begin 只启动，等待和中止不得占用调度锁。"""

    def configuration(self) -> dict: ...
    def prepare_request(self, context: dict, output_cap: int) -> str: ...
    def estimate_input(self, request: str) -> int: ...
    def begin(self, request: str, call_id: str) -> object: ...
    def await_result(self, handle: object, timeout: float) -> object: ...
    def abort_local(self, handle: object) -> None: ...
    def normalize_response(self, raw: object) -> ModelReply: ...


@dataclass
class MockHandle:
    request: str
    call_id: str
    effect: str
    aborted: Event = field(default_factory=Event)


def _tokens(text):
    return (len(text.encode("utf-8")) + 2) // 3


class MockProvider:
    """同一策略从已完成工具的反馈选动作。故障序列按任务内发送次序独立使用。"""

    def __init__(self, effects=()):
        self.effects = tuple(effects)
        if not set(self.effects) <= {
            "ok",
            "not_sent",
            "timeout",
            "bad_json",
            "bad_schema",
            "unknown",
            "excess",
        }:
            raise ValueError("未登记的模拟事件")

    def configuration(self):
        return {
            "mode": "mock",
            "version": "feedback-v1",
            "estimator": "ceil-utf8-bytes-div-3",
            "effects_hash": fingerprint(self.effects),
        }

    def prepare_request(self, context, output_cap):
        return canonical({"context": context, "output_cap": output_cap})

    def estimate_input(self, request):
        return _tokens(request)

    def begin(self, request, call_id):
        index = json.loads(request)["context"]["turn"] - 1
        effect = self.effects[index] if index < len(self.effects) else "ok"
        if effect == "not_sent":
            raise NotSent()
        return MockHandle(request, call_id, effect)

    def propose(self, context):
        scope = context["scope"]
        results = context["observations"]
        last = results[-1]
        if "knowledge_search" in context and last["result"]["complete"]:
            return {
                "action_type": "tool",
                "tool_name": "knowledge.search",
                "contract_version": "1.2",
                "arguments": context["knowledge_search"],
                "input_evidence_ids": [],
                "decision_summary": "核对登记的业务规则。",
            }
        remaining = [d for d in scope["dimensions"] if d not in context["completed_dimensions"]]
        if (
            not remaining
            or not last["result"]["complete"]
            or last["result"]["truncated"]
            or last["name"] == "analysis.run"
        ):
            return {"action_type": "finish", "candidate_claims": [], "limitations": []}
        args = {"scope_hash": scope["scope_hash"]}
        if last["template_id"] == "cohort_totals":
            name, refs = "sql.query", []
            args.update(template_id="cohort_by_dimension", dimension=remaining[0])
            summary = "总体准入已通过，按登记维度补充分组。"
        else:
            name = "analysis.run"
            refs = [entry["result"]["evidence_ids"][0] for entry in results if entry["name"] == "sql.query"]
            args.update(operator="decompose_rate_change", query_evidence_ids=refs)
            summary = "分组完整，按同一次调查的查询证据计算贡献。"
        return {
            "action_type": "tool",
            "tool_name": name,
            "contract_version": "1.2",
            "arguments": args,
            "input_evidence_ids": refs,
            "decision_summary": summary,
        }

    def await_result(self, handle, timeout):
        if handle.aborted.is_set():
            raise InterruptedError()
        if timeout <= 0 or handle.effect == "timeout":
            raise TimeoutError()
        request = json.loads(handle.request)
        text = canonical(self.propose(request["context"]))
        if handle.effect == "bad_json":
            text = "{"
        if handle.effect == "bad_schema":
            text = "{}"
        usage = self.estimate_input(handle.request), _tokens(text)
        if handle.effect == "unknown":
            usage = None
        if handle.effect == "excess":
            usage = usage[0] + 1, usage[1]
        return text, usage

    def normalize_response(self, raw):
        return ModelReply(*raw)

    def abort_local(self, handle):
        handle.aborted.set()
