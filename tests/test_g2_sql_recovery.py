"""用独立状态库连接验证业务 SQL 派发窗口。仅在隔离 PostgreSQL 执行。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from threading import Event

import pytest
from test_g1_dispatch import _audit
from test_http_investigations import (  # noqa: F401
    admin,
    create,
    install_control,
    pg,
    setup,
)

from dataagentx.agent_provider import MockProvider
from dataagentx.investigation_runtime import InvestigationRuntime
from dataagentx.runtime_events import current

pytestmark = pg


@pytest.mark.parametrize(
    "action,reason",
    [
        ("cancel", "USER_CANCELLED"),
        ("revoked", "AUTH_REVOKED"),
        ("expired", "ACTIVE_DEADLINE_EXCEEDED"),
        ("restart", "PROCESS_RESTARTED"),
    ],
)
def test_sql_window_before_driver_start(setup, monkeypatch, action, reason):  # noqa: F811
    client, runtime, readers, payload = setup
    runtime.provider = MockProvider()
    runtime.limits["sql_seconds"] = 2
    path, initial = create(client, payload)
    gate, send = runtime._sql_gate, runtime._send_sql
    opened, resume = Event(), Event()
    started = []

    @contextmanager
    def pause_after_commit(*args):
        with gate(*args) as values:
            yield values
            call = values[3]
        if call and call["outcome"] == "reserved":
            opened.set()
            assert resume.wait(10)

    def track(task, session, reservation, begin):
        def counted():
            started.append(reservation.call_id)
            begin()

        return send(task, session, reservation, counted if reservation else begin)

    monkeypatch.setattr(runtime, "_sql_gate", pause_after_commit)
    monkeypatch.setattr(runtime, "_send_sql", track)
    revoked = None
    with ThreadPoolExecutor() as workers:
        worker = workers.submit(runtime.run_once)
        try:
            assert opened.wait(10)
            with runtime.store._transaction(readonly=True) as cur:
                (pending,) = current(cur, initial["task_id"])[0]["calls"]
            assert pending["outcome"] == "reserved" and pending["name"] == "quality.check"
            window = pending["sql_dispatch_window"]
            assert client.get(path).json()["budget"]["tool_calls_sent"] == 0
            if action == "cancel":
                assert client.post(path + "/cancel").status_code == 202
            elif action == "expired":
                runtime.clock.seconds = 120
            elif action == "revoked":
                revoked = readers.pop()
            else:
                # 新进程只能见到窗口，无法证明驱动尚未启动。重复恢复不得再次占额或重放。
                restored = InvestigationRuntime(readers=runtime.readers, clock=runtime.clock)
                restored.sweep(restart=True)
                restored.sweep(restart=True)
                assert not restored.run_once()
        finally:
            resume.set()
        assert worker.result(timeout=10)
    if revoked:
        readers.append(revoked)
    assert not started
    expected = {pending["call_id"]: "unknown"} if action == "restart" else {}
    state = _audit(client, path, runtime, expected)
    assert state["reason_code"] == reason
    (final,) = state["calls"]
    if action == "restart":
        assert final["reason_code"] == "SQL_DISPATCH_UNKNOWN" and final["duration_ms"] == 0
        assert final["dispatch_at"] == window["opened_at"] and final["deadline"] == window["deadline"]
        start, end = (
            datetime.fromisoformat(final[k].replace("Z", "+00:00")) for k in ("dispatch_at", "deadline")
        )
        assert (end - start).total_seconds() == 2
    else:
        assert final["outcome"] == "released"


def test_sql_driver_receipt_lost_in_same_process(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.provider = MockProvider()
    path, _ = create(client, payload)
    send, sent = runtime._send_sql, []

    def interrupt(task, session, reservation, begin):
        def lost_receipt():
            begin()
            sent.append(reservation.call_id)
            raise ConnectionError("驱动启动回执中断")

        return send(task, session, reservation, lost_receipt if reservation else begin)

    monkeypatch.setattr(runtime, "_send_sql", interrupt)
    assert runtime.run_once()
    (call_id,) = sent
    state = _audit(client, path, runtime, {call_id: "unknown"})
    assert state["status"] == "failed"
    assert state["calls"][0]["reason_code"] == "SQL_DISPATCH_UNKNOWN"
