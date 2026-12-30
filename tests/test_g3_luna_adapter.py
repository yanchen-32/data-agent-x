"""只测本地中转与规划器边界，测试回调不代表子代理实际输出。"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import httpx
import pytest

from dataagentx.agent_policy import Repairable, authorize_action
from dataagentx.agent_provider import ModelReply, NotSent
from dataagentx.evidence_store import canonical, fingerprint
from reference.g3.luna import adapter
from reference.g3.luna.adapter import LunaRelay


def _reply(packet, text):
    return {"call_id": packet["call_id"], "request_hash": packet["request_hash"], "text": text}


def _start(exchange):
    provider = LunaRelay(exchange, version="test-v1")
    request = provider.prepare_request({"turn": 1}, 500)
    return provider, provider.begin(request, str(uuid4()))


def test_mock_post_preserves_packet_and_raw_text(monkeypatch):
    seen = []
    post = httpx.MockTransport.handle_request

    def observe(transport, request):
        assert request.method == "POST" and request.url.host == "luna.invalid"
        seen.append(json.loads(request.content))
        return post(transport, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_request", observe)
    text = '  {"action_type": "finish", "candidate_claims": [], "limitations": []}\n'

    def exchange(packet, timeout, cancelled):
        assert 0 < timeout <= 3 and not cancelled.is_set()
        assert packet == seen[0]
        return _reply(packet, text)

    provider = LunaRelay(exchange, version="test-v1")
    config = {
        "mode": "mock",
        "model": "gpt-6-luna",
        "version": "test-v1",
        "estimator": "ceil-utf8-bytes-div-3",
        "transport": "httpx-mock-relay",
    }
    assert json.loads(canonical(provider.configuration())) == config
    context = {"turn": 1, "observations": [], "scope": {"region": "西北"}}
    request = provider.prepare_request(context, 500)
    assert provider.estimate_input(request) == (len(request.encode()) + 2) // 3
    key = str(uuid4())
    handle = provider.begin(request, key)
    assert not seen
    assert provider.normalize_response(provider.await_result(handle, 3)) == ModelReply(text, None)
    assert seen == [
        {
            "call_id": key,
            "request_hash": fingerprint(request),
            "request": {"context": context, "output_cap": 500},
        }
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"call_id": "other"},
        {"request_hash": "0" * 64},
        {"text": {}},
        {"usage": None},
        {"usage": [100, 20]},
    ],
)
def test_wrong_envelope_is_rejected(change):
    def exchange(packet, *_):
        return _reply(packet, "{}") | change

    provider, handle = _start(exchange)
    with pytest.raises(ValueError, match="回执"):
        provider.await_result(handle, 3)


def test_invalid_model_text_reaches_semantic_repair_unchanged():
    provider, handle = _start(lambda packet, *_: _reply(packet, "{"))
    reply = provider.normalize_response(provider.await_result(handle, 3))
    assert reply == ModelReply("{", None)
    with pytest.raises(Repairable, match="MODEL_INVALID_RESPONSE"):
        authorize_action(
            reply.text, scope=None, auth=None, expected="finish", dimension=None, query_ids=[]
        )


def test_call_and_handle_are_single_use():
    replies = []

    def exchange(packet, *_):
        replies.append(packet["call_id"])
        return _reply(packet, "{}")

    provider, handle = _start(exchange)
    other = LunaRelay(exchange, version="test-v1")
    with pytest.raises(ValueError, match="句柄"):
        other.await_result(handle, 3)
    assert provider.await_result(handle, 3) == "{}"
    with pytest.raises(ValueError, match="句柄"):
        provider.await_result(handle, 3)
    with pytest.raises(NotSent):
        provider.begin(handle.request, handle.call_id)
    assert replies == [handle.call_id]


def test_cancellation_and_expiry_prevent_exchange():
    def forbidden(*_):
        pytest.fail("中止或超时后仍向中转发送")

    provider, handle = _start(forbidden)
    provider.abort_local(handle)
    with pytest.raises(InterruptedError):
        provider.await_result(handle, 3)
    provider, handle = _start(forbidden)
    with pytest.raises(TimeoutError):
        provider.await_result(handle, 0)


def test_cancel_while_waiting_drops_returned_decision():
    started = Event()

    def exchange(packet, timeout, cancelled):
        started.set()
        assert cancelled.wait(timeout)
        return _reply(packet, "{}")

    provider, handle = _start(exchange)
    with ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(provider.await_result, handle, 5)
        assert started.wait(2)
        provider.abort_local(handle)
        with pytest.raises(InterruptedError):
            future.result(timeout=2)


def test_exact_deadline_drops_late_reply(monkeypatch):
    monkeypatch.setattr(adapter, "monotonic", lambda: 10)

    def exchange(packet, timeout, _):
        assert timeout == 3
        monkeypatch.setattr(adapter, "monotonic", lambda: 13)
        return _reply(packet, "{}")

    provider, handle = _start(exchange)
    with pytest.raises(TimeoutError):
        provider.await_result(handle, 3)
