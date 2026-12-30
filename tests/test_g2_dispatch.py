"""规划器真实启动边界、独立连接可见性及并发收尾。只用临时业务库与状态库。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from test_g1_dispatch import _wait_for_backend, _wait_for_disconnect
from test_http_investigations import (  # noqa: F401
    admin,
    create,
    install_control,
    pg,
    setup,
)

import dataagentx.agent_dispatch as dispatch
import dataagentx.evidence_store as evidence
from dataagentx.agent_provider import MockProvider
from dataagentx.evidence_resolver import EvidenceResolver
from dataagentx.main import create_mock_app
from dataagentx.runtime_events import current

pytestmark = pg


def _state(runtime, task):
    with runtime.store._transaction(readonly=True) as cur:
        return current(cur, task)[0]


@pytest.mark.parametrize(
    "action,reason",
    [
        ("cancel", "USER_CANCELLED"),
        ("revoked", "AUTH_REVOKED"),
        ("expired", "ACTIVE_DEADLINE_EXCEEDED"),
        ("configuration", "AUTH_REVOKED"),
    ],
)
def test_cannot_begin_after_gate_closes(setup, monkeypatch, action, reason):  # noqa: F811
    client, runtime, readers, payload = setup
    runtime.provider = MockProvider()
    path, initial = create(client, payload)
    ready, resume = Event(), Event()
    start, begin = dispatch._start, runtime.provider.begin
    started = []

    def pause(*args):
        ready.set()
        assert resume.wait(10)
        return start(*args)

    def observed(*args):
        started.append(args[1])
        return begin(*args)

    monkeypatch.setattr(dispatch, "_start", pause)
    monkeypatch.setattr(runtime.provider, "begin", observed)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(runtime.run_once)
        try:
            assert ready.wait(10)
            pending = _state(runtime, initial["task_id"])["calls"][-1]
            assert pending["kind"] == "model" and pending["outcome"] == "reserved"
            if action == "cancel":
                assert client.post(path + "/cancel").status_code == 202
            elif action == "expired":
                runtime.clock.seconds = 120
            elif action == "revoked":
                reader = readers.pop()
                try:
                    runtime.sweep()
                finally:
                    readers.append(reader)
            else:
                runtime.provider = MockProvider(["unknown"])
        finally:
            resume.set()
        assert worker.result(timeout=5)
    task = client.get(path).json()
    assert task["reason_code"] == reason and not started
    assert task["budget"]["tool_calls_sent"] == 2
    assert task["budget"]["model_calls_sent"] == task["budget"]["input_tokens_estimated"] == 0
    assert _state(runtime, task["task_id"])["calls"][-1]["outcome"] == "released"
    assert not client.get(path + "/report").json()["claims"]


def test_failed_model_dispatch_write_is_not_refunded(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.provider = MockProvider()
    path, _ = create(client, payload)
    append, started = dispatch.append, []

    def fail_after_begin(cur, state, *args, **kwargs):
        call = state["calls"][-1]
        if not started and call["kind"] == "model" and call["outcome"] == "dispatched":
            started.append(call["call_id"])
            raise ConnectionError("启动回执写入失败")
        return append(cur, state, *args, **kwargs)

    monkeypatch.setattr(dispatch, "append", fail_after_begin)
    assert runtime.run_once()
    task = client.get(path).json()
    call = _state(runtime, task["task_id"])["calls"][-1]
    assert task["status"] == "failed" and started == [call["call_id"]]
    assert task["budget"]["model_calls_sent"] == 1
    assert task["budget"]["output_tokens_unknown_reserved"] == 500
    assert call["outcome"] == "abandoned" and call["usage"] == "unknown"


def test_cancel_after_intent_but_before_begin_releases_reservation(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.provider = MockProvider()
    path, _ = create(client, payload)
    gate, intent, resume = runtime._gate, Event(), Event()

    @contextmanager
    def pause_after_commit(task):
        with gate(task) as values:
            yield values
            calls = values[1]["calls"]
            pending = calls and "dispatch_window" in calls[-1]
        if pending:
            intent.set()
            assert resume.wait(10)

    monkeypatch.setattr(runtime, "_gate", pause_after_commit)
    monkeypatch.setattr(runtime.provider, "begin", lambda *_: pytest.fail("取消后仍启动模型"))
    with ThreadPoolExecutor() as workers:
        worker = workers.submit(runtime.run_once)
        try:
            assert intent.wait(10)
            assert client.post(path + "/cancel").status_code == 202
        finally:
            resume.set()
        assert worker.result(timeout=5)
    task = client.get(path).json()
    assert task["reason_code"] == "USER_CANCELLED"
    assert task["budget"]["model_calls_sent"] == task["budget"]["output_tokens_unknown_reserved"] == 0
    assert _state(runtime, task["task_id"])["calls"][-1]["outcome"] == "released"


@pytest.mark.parametrize("mode", ["begin_error", "malformed_usage", "denied", "too_many_repairs"])
def test_unknown_send_and_invalid_result(setup, monkeypatch, mode):  # noqa: F811
    client, runtime, _, payload = setup
    provider = MockProvider(["bad_schema"] * 3 if mode == "too_many_repairs" else ())
    runtime.provider = provider
    path, _ = create(client, payload)

    def unknown(*_):
        raise ConnectionError("内部标记不得泄露")

    if mode == "begin_error":
        monkeypatch.setattr(provider, "begin", unknown)
    if mode == "malformed_usage":
        monkeypatch.setattr(provider, "await_result", lambda *_: ("{}", (False, -1)))
    if mode == "denied":
        monkeypatch.setattr(provider, "await_result", unknown)
    assert runtime.run_once()
    task = client.get(path).json()
    assert task["status"] == "failed"
    assert task["reason_code"] == {
        "begin_error": "MODEL_DISPATCH_UNKNOWN",
        "too_many_repairs": "MODEL_INVALID_RESPONSE",
    }.get(mode, "MODEL_ERROR")
    assert task["budget"]["tool_calls_sent"] == 2
    assert task["budget"]["model_calls_sent"] == (3 if mode == "too_many_repairs" else 1)
    assert task["budget"]["semantic_repairs"] == (2 if mode == "too_many_repairs" else 0)
    if mode != "too_many_repairs":
        assert task["budget"]["output_tokens_unknown_reserved"] == 500
    assert "内部标记" not in client.get(path + "/report").text


@pytest.mark.parametrize("case", ["input", "cap", "actual", "tool"])
def test_budget_refused_before_new_connection(setup, monkeypatch, case):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.provider = MockProvider(["excess"] if case == "actual" else ())
    runtime.limits.update(
        {
            "input": {"input_tokens": 1},
            "cap": {"output_tokens": 499},
            "actual": {},
            "tool": {"tool_calls": 2},
        }[case]
    )
    opened, connect = [], runtime.connect

    def counted(target):
        opened.append(target.role)
        return connect(target)

    monkeypatch.setattr(runtime, "connect", counted)
    path, _ = create(client, payload)
    assert runtime.run_once()
    status = client.get(path).json()
    assert status["status"] == "budget_exceeded" and status["reason_code"] == "CALL_BUDGET_EXCEEDED"
    assert status["budget"]["tool_calls_sent"] == 2
    assert status["budget"]["model_calls_sent"] == int(case in ("actual", "tool"))
    assert opened == ["dax_runtime_a"]


def test_queries_private_before_terminal_and_analyzed_once(setup, monkeypatch):  # noqa: F811
    client, runtime, readers, payload = setup
    provider = MockProvider()
    runtime.provider = provider
    payload["question"] = "请比较两窗退款率与贡献，内部标记不能作为规划输入"
    path, initial = create(client, payload)
    ready, resume = Event(), Event()
    original, decompose, inputs, counted = (
        provider.await_result,
        evidence.decompose_rate_change,
        [],
        [],
    )

    def pause(handle, timeout):
        inputs.append(handle.request)
        if len(inputs) == 2:
            ready.set()
            assert resume.wait(10)
        return original(handle, timeout)

    def trace(result):
        counted.append(result.scope_hash)
        return decompose(result)

    monkeypatch.setattr(provider, "await_result", pause)
    monkeypatch.setattr(evidence, "decompose_rate_change", trace)
    tid = initial["task_id"]
    resolver = EvidenceResolver(evidence.EvidenceStore(), current_reader=lambda: readers[0].auth)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(runtime.run_once)
        try:
            assert ready.wait(10)
            state = _state(runtime, tid)
            ids = [c["result"]["evidence_ids"][0] for c in state["calls"] if "result" in c]
            assert len(ids) == 3 and not counted
            assert client.get(path + "/report").status_code == 409
            for key in ids:
                assert client.get(path + "/evidence/" + key).status_code == 404
                assert resolver.resolve(tid, key)[0] == 404
        finally:
            resume.set()
        assert worker.result(timeout=5)
    assert counted == [state["scope_hash"]]
    assert client.get(path + "/report").json()["evidence_refs"][:3] == ids
    assert all(resolver.resolve(tid, key)[0] == 200 for key in ids)
    assert len(inputs) == 3
    assert not any(
        word in text
        for text in inputs
        for word in (
            "内部标记",
            "expected",
            "principal_id",
            "dax_runtime_a",
            "dax_domain_a",
            "token_sha256",
            "call_records",
            "executed_sql_hash",
            "question",
            "source_row_id",
            readers[0].token_sha256,
        )
    )


def test_real_sql_cancel_after_model_decision(setup, admin, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.provider = MockProvider()
    path, initial = create(client, payload)
    waiting, resume = Event(), Event()
    original = runtime.provider.await_result

    def pause(handle, timeout):
        waiting.set()
        assert resume.wait(10)
        return original(handle, timeout)

    monkeypatch.setattr(runtime.provider, "await_result", pause)
    with ThreadPoolExecutor() as pool, admin, admin.cursor() as cur:
        worker = pool.submit(runtime.run_once)
        try:
            assert waiting.wait(10)
            # 此处成功取得独占锁也证明规划等待没有占用原业务事务。
            cur.execute("SET LOCAL lock_timeout TO '2s'")
            cur.execute("LOCK TABLE dax_normalized.channels IN ACCESS EXCLUSIVE MODE")
        finally:
            resume.set()
        pid = _wait_for_backend(cur, admin.get_backend_pid())
        session = runtime.connections[initial["task_id"]]
        assert session.connection.get_backend_pid() == pid
        start = monotonic()
        assert pool.submit(client.post, path + "/cancel").result(timeout=2).status_code == 202
        closed = monotonic() - start
        assert worker.result(timeout=5)
        local = monotonic() - start
        _wait_for_disconnect(cur, pid)
        stopped = monotonic() - start
    assert closed <= 2 and local <= 5 and stopped <= 10
    task = client.get(path).json()
    assert task["status"] == "cancelled" and task["budget"]["model_calls_sent"] == 1
    assert task["budget"]["tool_calls_sent"] == 3 and session.closed
    assert not client.get(path + "/report").json()["claims"]
    print(
        f"分组取消 关闭发送 {closed * 1000:.2f} ms 本地退出 {local * 1000:.2f} ms SQL 连接退出 {stopped * 1000:.2f} ms"
    )


def test_supervisor_runs_mock_without_manual_dispatch(setup):  # noqa: F811
    client, first, _, payload = setup
    app = create_mock_app()
    app.state.runtime.readers = first.readers
    with TestClient(app, headers={"Authorization": client.headers["authorization"]}) as managed:
        path, _ = create(managed, payload)
        until = monotonic() + 10
        while monotonic() < until:
            task = managed.get(path).json()
            if task["phase"] == "terminal":
                break
            sleep(0.05)
        assert task["status"] == "completed" and task["budget"]["model_calls_sent"] == 3
        assert managed.get(path + "/report").json()["claims"]
        assert managed.get(path + "/events").text.count('"phase":"terminal"') == 1


def test_retry_backoff_is_active_time(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.provider = MockProvider(["timeout"])
    path, _ = create(client, payload)
    pauses = []

    def advance(seconds):
        pauses.append(seconds)
        runtime.clock.seconds = 120

    monkeypatch.setattr(dispatch, "sleep", advance)
    assert runtime.run_once() and pauses == [0.25]
    task = client.get(path).json()
    assert task["reason_code"] == "ACTIVE_DEADLINE_EXCEEDED"
    assert task["budget"]["model_calls_sent"] == 1
    assert task["budget"]["active_elapsed_ms"] == task["timing"]["active_execution_ms"] == 120000
    assert task["budget"]["output_tokens_unknown_reserved"] == 500


def test_group_limit_1000_can_still_finish(setup, install_control):  # noqa: F811
    from test_g1_postgres_publication import install_channel_probe
    from test_g1_report_capacity import _run

    setup[1].provider = MockProvider()
    report, docs = _run(setup, install_channel_probe(install_control, 1000))
    assert report["terminal_status"] == "completed"
    assert report["budget"]["model_calls_sent"] == 3
    assert len(docs[2]["payload"]["rows"]) == len(docs[3]["payload"]["results"]) == 1000
    assert docs[2]["complete"] and not docs[2]["payload"]["truncated"]
    assert docs[3]["payload"]["decomposition_residual"] == "0"
