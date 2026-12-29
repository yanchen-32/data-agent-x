"""在专用合成库控制预留、驱动启动、服务器等待和结算的先后顺序。"""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from time import monotonic, sleep

import pytest
from test_http_investigations import (  # noqa: F401
    admin,
    create,
    install_control,
    pg,
    setup,
)

import dataagentx.evidence_store as evidence
import dataagentx.investigation_runtime as engine
from dataagentx.http_contract import validate
from dataagentx.runtime_events import current

pytestmark = pg


def _audit(client, path, runtime, expected):
    task = client.get(path).json()
    report = client.get(path + "/report").json()
    assert task["phase"] == "terminal" and task["status"] == report["terminal_status"]
    assert task["budget"] == report["budget"]
    assert report["claims"] == report["evidence_refs"] == []
    assert task["budget"]["tool_calls_sent"] == len(expected)
    assert client.post(path + "/cancel").json() == task
    with runtime.store._transaction(readonly=True) as cur:
        state = current(cur, task["task_id"])[0]
        cur.execute("SELECT record FROM dax_state.call_records WHERE task_id=%s", (task["task_id"],))
        records = [validate("CallRecord", row[0]) for row in cur.fetchall()]
        assert {r["call_id"]: r["outcome"] for r in records} == expected
        assert all(r["scope_hash"] == state["scope_hash"] for r in records)
        cur.execute(
            "SELECT count(*) FROM dax_state.task_events WHERE managed_task=%s AND phase='terminal'",
            (task["task_id"],),
        )
        assert cur.fetchone() == (1,)
    assert task["task_id"] not in runtime.connections
    return state


@pytest.mark.parametrize(
    "position,stop,reason",
    [
        (1, "cancel", "USER_CANCELLED"),
        (2, "cancel", "USER_CANCELLED"),
        (3, "cancel", "USER_CANCELLED"),
        (1, "deadline", "ACTIVE_DEADLINE_EXCEEDED"),
        (1, "revoked", "AUTH_REVOKED"),
    ],
)
def test_stop_after_setup_before_driver_send(setup, monkeypatch, position, stop, reason):  # noqa: F811
    client, runtime, readers, payload = setup
    path, _ = create(client, payload)
    reached, resume = Event(), Event()
    send, started = runtime._send_sql, []

    def intercept(task, session, reservation, begin):
        if reservation is None:
            return send(task, session, None, begin)
        if len(started) == position - 1:
            reached.set()
            assert resume.wait(12)

        def counted():
            begin()
            started.append(reservation.call_id)

        return send(task, session, reservation, counted)

    monkeypatch.setattr(runtime, "_send_sql", intercept)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(runtime.run_once)
        try:
            assert reached.wait(12)
            assert client.get(path).json()["budget"]["tool_calls_sent"] == len(started) == position - 1
            if stop == "cancel":
                assert client.post(path + "/cancel").status_code == 202
            elif stop == "deadline":
                runtime.clock.seconds = 120
                runtime.sweep()
            else:
                reader = readers.pop()
                try:
                    runtime.sweep()
                finally:
                    readers.append(reader)
            final = client.get(path).json()
            assert final["reason_code"] == reason
        finally:
            resume.set()
        assert worker.result(timeout=10)
    assert client.get(path).json() == final and len(started) == position - 1
    state = _audit(client, path, runtime, dict.fromkeys(started, "returned"))
    assert len(state["calls"]) == position and state["calls"][-1]["outcome"] == "released"
    print("\nOBS", json.dumps({"case": "pre_send", "position": position, "stop": stop, "sent": len(started)}))


def test_cancel_before_local_analysis(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    path, _ = create(client, payload)
    reached, resume = Event(), Event()
    gate, analysis, seen = runtime._gate, evidence.decompose_rate_change, []

    @contextmanager
    def pause_after_reserve(task):
        with gate(task) as args:
            yield args
            calls = args[1]["calls"]
        if calls and calls[-1]["name"] == "analysis.run" and calls[-1]["outcome"] == "reserved":
            reached.set()
            assert resume.wait(12)

    def counted(result):
        seen.append(result.scope_hash)
        return analysis(result)

    monkeypatch.setattr(runtime, "_gate", pause_after_reserve)
    monkeypatch.setattr(evidence, "decompose_rate_change", counted)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(runtime.run_once)
        try:
            assert reached.wait(12)
            response = client.post(path + "/cancel")
            assert response.status_code == 202
            with runtime.store._transaction(readonly=True) as cur:
                calls = current(cur, response.json()["task_id"])[0]["calls"]
            assert len(calls) == 4 and calls[-1]["outcome"] == "released"
        finally:
            resume.set()
        assert worker.result(timeout=10)
    assert not seen
    _audit(client, path, runtime, {c["call_id"]: "returned" for c in calls[:-1]})


def _wait_for_backend(cursor, blocker):
    until = monotonic() + 8
    while monotonic() < until:
        cursor.execute(
            "SELECT DISTINCT pid FROM pg_locks WHERE NOT granted AND %s=ANY(pg_blocking_pids(pid))",
            (blocker,),
        )
        row = cursor.fetchone()
        if row:
            return row[0]
        sleep(0.01)
    pytest.fail("未观察到业务连接正在等待本测试持有的锁")


def _wait_for_disconnect(cursor, pid):
    until = monotonic() + 10
    while monotonic() < until:
        cursor.execute("SELECT pg_stat_clear_snapshot()")
        cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE pid=%s", (pid,))
        if cursor.fetchone() == (0,):
            return
        sleep(0.01)
    pytest.fail("业务连接未按时退出")


@pytest.mark.parametrize("action", ["cancel", "deadline", "sql_timeout"])
def test_stop_while_server_actually_waits(setup, admin, action):  # noqa: F811
    client, runtime, _, payload = setup
    if action == "sql_timeout":
        runtime.limits["sql_seconds"] = 1
    path, task = create(client, payload)
    with ThreadPoolExecutor() as pool, admin, admin.cursor() as cur:
        # 保持锁直到已观测到 PostgreSQL 后端退出，避免误把自然执行完成当成中断。
        cur.execute("LOCK TABLE dax_raw.rows IN ACCESS EXCLUSIVE MODE")
        worker = pool.submit(runtime.run_once)
        pid = _wait_for_backend(cur, admin.get_backend_pid())
        session = runtime.connections[task["task_id"]]
        assert session.connection.get_backend_pid() == pid
        running = client.get(path).json()
        assert running["status"] == "running" and running["budget"]["tool_calls_sent"] == 1
        with runtime.store._transaction(readonly=True) as state_cursor:
            (call,) = current(state_cursor, task["task_id"])[0]["calls"]
            assert call["outcome"] == "dispatched" and call["name"] == "quality.check"
        start = monotonic()
        if action == "cancel":
            assert pool.submit(client.post, path + "/cancel").result(timeout=2).status_code == 202
        elif action == "deadline":
            runtime.clock.seconds = 120
            assert pool.submit(runtime.sweep).result(timeout=2) is None
        closed = monotonic() - start
        assert worker.result(timeout=5)
        local = monotonic() - start
        _wait_for_disconnect(cur, pid)
        observed = monotonic() - start
        if action != "sql_timeout":
            assert closed <= 2 and local <= 5 and observed <= 10
        assert session.closed
    reason, outcome = {
        "cancel": ("USER_CANCELLED", "abandoned"),
        "deadline": ("ACTIVE_DEADLINE_EXCEEDED", "abandoned"),
        "sql_timeout": ("DB_TIMEOUT", "error"),
    }[action]
    state = _audit(client, path, runtime, {call["call_id"]: outcome})
    assert state["reason_code"] == reason
    observation = {
        "case": "server_wait",
        "action": action,
        "reason": reason,
        "close_ms": round(closed * 1000, 2) if action != "sql_timeout" else None,
        "local_ms": round(local * 1000, 2),
        "disconnect_ms": round(observed * 1000, 2),
    }
    print("\nOBS", json.dumps(observation))
    session.cancel()
    retry, _ = create(client, payload)
    assert runtime.run_once() and client.get(retry).json()["status"] == "completed"


@pytest.mark.parametrize("fail", ["write", "before_commit", "after_commit"])
def test_sent_call_not_released_after_dispatch_event_write_error(setup, monkeypatch, fail):  # noqa: F811
    client, runtime, _, payload = setup
    path, _ = create(client, payload)
    append, transaction, sent = engine.append, runtime.store._transaction, []
    interrupted = False

    def fail_once(cur, state, *args, **kwargs):
        if not sent and state["calls"] and state["calls"][-1]["outcome"] == "dispatched":
            sent.append(state["calls"][-1]["call_id"])
            if fail == "write":
                raise ConnectionError("模拟发送后第一次写账失败")
        return append(cur, state, *args, **kwargs)

    @contextmanager
    def interrupt_commit(*, readonly):
        nonlocal interrupted
        with transaction(readonly=readonly) as cur:
            yield cur
            if sent and not interrupted and fail == "before_commit":
                interrupted = True
                raise ConnectionError("模拟发送记录未提交")
        if sent and not interrupted and fail == "after_commit":
            interrupted = True
            raise ConnectionError("模拟已提交但提交回执丢失")

    monkeypatch.setattr(engine, "append", fail_once)
    monkeypatch.setattr(runtime.store, "_transaction", interrupt_commit)
    assert runtime.run_once() and len(sent) == 1
    assert interrupted == (fail != "write")
    state = _audit(client, path, runtime, {sent[0]: "error"})
    assert state["status"] == "failed" and state["reason_code"] == "EXECUTION_FAILED"
