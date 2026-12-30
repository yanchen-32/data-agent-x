"""仅供开发的 Luna 中转。HTTP 在内存中完成，任务账本只记录中转请求和未知用量。"""

import json
from dataclasses import dataclass, field
from math import isfinite
from threading import Event, Lock
from time import monotonic

import httpx

from dataagentx.agent_provider import ModelReply, NotSent
from dataagentx.evidence_store import canonical, fingerprint


@dataclass(frozen=True, slots=True)
class _Handle:
    call_id: str
    request: str
    cancelled: Event = field(default_factory=Event)


class LunaRelay:
    """由受信开发程序注入 exchange(packet, timeout, cancelled)，等待须响应取消和期限。"""

    def __init__(self, exchange, *, version):
        if not callable(exchange) or type(version) is not str or not version.strip():
            raise ValueError("需要中转回调和版本")
        self._exchange = exchange
        self._version = version
        self._lock = Lock()
        self._calls: dict[str, _Handle | None] = {}

    def configuration(self):
        return {
            "mode": "mock",
            "model": "gpt-6-luna",
            "version": self._version,
            "estimator": "ceil-utf8-bytes-div-3",
            "transport": "httpx-mock-relay",
        }

    def prepare_request(self, context, output_cap):
        if type(context) is not dict or type(output_cap) is not int or output_cap <= 0:
            raise ValueError("中转输入无效")
        return canonical({"context": context, "output_cap": output_cap})

    def estimate_input(self, request):
        return (len(request.encode("utf-8")) + 2) // 3

    def begin(self, request, call_id):
        # 只接受本地派发，不在调度锁下执行 HTTP 或等待子代理。
        with self._lock:
            if type(call_id) is not str or not call_id or call_id in self._calls:
                raise NotSent("中转调用标识无效或已使用")
            handle = _Handle(call_id, request)
            self._calls[call_id] = handle
            return handle

    def await_result(self, handle, timeout):
        with self._lock:
            if self._calls.get(handle.call_id) is not handle:
                raise ValueError("中转句柄不属于本实例或已经消费")
            self._calls[handle.call_id] = None

        deadline = monotonic() + timeout

        def remaining():
            if handle.cancelled.is_set():
                raise InterruptedError
            left = deadline - monotonic()
            if not isfinite(left) or left <= 0:
                raise TimeoutError
            return left

        request_hash = fingerprint(handle.request)
        packet = {
            "call_id": handle.call_id,
            "request_hash": request_hash,
            "request": json.loads(handle.request),
        }

        def relay(request):
            reply = self._exchange(json.loads(request.content), remaining(), handle.cancelled)
            remaining()
            return httpx.Response(200, json=reply)

        with httpx.Client(transport=httpx.MockTransport(relay), trust_env=False) as client:
            response = client.post("https://luna.invalid/plan", json=packet, timeout=remaining())
            response.raise_for_status()
            reply = response.json()
        remaining()
        if (
            type(reply) is not dict
            or set(reply) != {"call_id", "request_hash", "text"}
            or reply["call_id"] != handle.call_id
            or reply["request_hash"] != request_hash
            or type(reply["text"]) is not str
        ):
            raise ValueError("中转回执与本次调用不符")
        return reply["text"]

    def abort_local(self, handle):
        handle.cancelled.set()

    def normalize_response(self, raw):
        # 原文不修补。结构及动作权限统一由 authorize_action 核验。
        if type(raw) is not str:
            raise ValueError("中转结果只能是原始文本")
        return ModelReply(raw, None)
