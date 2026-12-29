"""调查的累计计时、澄清重入及核验和终态提交的竞争。"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic_ns

import pytest
from test_http_investigations import (  # noqa: F401
    Clock,
    admin,
    create,
    install_control,
    pg,
    setup,
)

import dataagentx.investigation_runtime as engine
from dataagentx.runtime_accounting import Clock as SystemClock
from dataagentx.runtime_accounting import utc
from dataagentx.runtime_events import current


def _unavailable():
    raise ConnectionError("授权目录暂不可用")


def _timeline(client, path):
    events = client.get(path + "/events")
    assert events.status_code == 200
    rows = [json.loads(line[6:]) for line in events.text.splitlines() if line.startswith("data: ")]
    assert [e["state_version"] for e in rows] == list(range(len(rows)))
    assert [e["phase"] for e in rows].count("terminal") == 1
    return [(e["status"], e["phase"]) for e in rows]


@pytest.mark.parametrize(
    "phase,seconds,reason",
    [
        ("queued", 30, "QUEUE_WAIT_TIMEOUT"),
        ("pending_requeue", 30, "QUEUE_WAIT_TIMEOUT"),
        ("awaiting_user", 1800, "CLARIFICATION_EXPIRED"),
        ("executing", 120, "ACTIVE_DEADLINE_EXCEEDED"),
    ],
)
def test_deadline_before_or_during_directory_read(phase, seconds, reason):
    clock = Clock()
    state = {"phase": phase, "tick": 0, "elapsed_ns": {"active": 0, "queue": 0, "human": 0, "wall": 0}}
    reads = []

    def directory():
        reads.append(clock.seconds)
        clock.seconds += 1
        _unavailable()

    runtime = engine.InvestigationRuntime(readers=directory, clock=clock)
    clock.seconds = seconds - 1
    for _ in range(2):
        now, failure, reader = runtime._check(None, state)
        assert reader is None and failure[1] == reason
        assert now == clock.now()
    assert reads == [seconds - 1]


@pg
def test_queue_and_human_deadlines_survive_directory_outage(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    missing = {k: v for k, v in payload.items() if k != "as_of"}
    human, _ = create(client, missing)
    runtime.run_once()
    runtime.clock.seconds = 1770
    queued, _ = create(client, payload)
    runtime.clock.seconds = 1800
    recent, _ = create(client, payload)
    with monkeypatch.context() as m:
        m.setattr(runtime, "readers", _unavailable)
        assert runtime.sweep() is None
        assert runtime.sweep() is None
        assert client.get(recent).status_code == 503
    for path, reason in ((human, "CLARIFICATION_EXPIRED"), (queued, "QUEUE_WAIT_TIMEOUT")):
        task = client.get(path).json()
        assert task["status"] == "failed" and task["reason_code"] == reason
        assert task["budget"]["tool_calls_sent"] == 0
        assert _timeline(client, path)[-1] == ("failed", "terminal")
    assert client.get(recent).json()["phase"] == "queued"
    runtime.run_once()
    assert client.get(recent).json()["status"] == "completed"


@pg
@pytest.mark.parametrize("seconds", [119, 120, 121])
def test_last_report_verification_is_active_time(setup, monkeypatch, seconds):  # noqa: F811
    client, runtime, _, payload = setup
    path, _ = create(client, payload)
    runtime.clock.seconds = 2
    verify = engine.report_view
    candidates = []

    def expensive(*args):
        candidates.append(verify(*args)["report_id"])
        runtime.clock.seconds += seconds

    monkeypatch.setattr(engine, "report_view", expensive)
    runtime.run_once()
    task = client.get(path).json()
    report = client.get(path + "/report").json()
    assert len(candidates) == 1
    assert task["terminal_at"] == utc(runtime.clock.now()[1])
    assert task["timing"] == report["timing"]
    assert task["timing"]["end_to_end_ms"] == (2 + seconds) * 1000
    assert task["timing"]["active_execution_ms"] == task["budget"]["active_elapsed_ms"] == seconds * 1000
    assert task["budget"] == report["budget"]
    assert task["budget"]["tool_calls_sent"] == 4
    if seconds < 120:
        assert task["status"] == "completed" and report["report_id"] == candidates[0]
        assert report["claims"] and report["evidence_refs"]
    else:
        assert task["status"] == "budget_exceeded" and task["reason_code"] == "ACTIVE_DEADLINE_EXCEEDED"
        assert report["claims"] == report["evidence_refs"] == []
    assert _timeline(client, path)[-1] == (task["status"], "terminal")


@pg
def test_real_verification_precedes_terminal_tick(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.clock = SystemClock()
    path, _ = create(client, payload)
    verify, observed = engine.report_view, []

    def measured(*args):
        start = monotonic_ns()
        report = verify(*args)
        observed.append((start, monotonic_ns()))
        return report

    monkeypatch.setattr(engine, "report_view", measured)
    assert runtime.run_once()
    returned = monotonic_ns()
    (interval,) = observed
    task = client.get(path).json()
    assert task["status"] == "completed"
    with runtime.store._transaction(readonly=True) as cur:
        state = current(cur, task["task_id"])[0]
        cur.execute(
            "SELECT (runtime->>'tick')::bigint FROM dax_state.task_events "
            "WHERE managed_task=%s AND phase='executing' ORDER BY state_version LIMIT 1",
            (task["task_id"],),
        )
        started = cur.fetchone()[0]
    terminal = state["tick"]
    assert started <= interval[0] <= interval[1] <= terminal <= returned
    assert state["elapsed_ns"]["active"] == terminal - started
    assert task["budget"]["active_elapsed_ms"] == (terminal - started) // 10**6
    timing = {
        "case": "system_clock",
        "final_verification_ms": round((interval[1] - interval[0]) / 10**6, 2),
        "active_ms": task["timing"]["active_execution_ms"],
        "terminal_tick_to_worker_return_ms": round((returned - terminal) / 10**6, 2),
    }
    print("\nOBS", json.dumps(timing))


@pg
@pytest.mark.parametrize("stop", ["cancel", "deadline", "revocation"])
def test_verification_does_not_block_terminal_competitors(setup, monkeypatch, stop):  # noqa: F811
    client, runtime, readers, payload = setup
    path, _ = create(client, payload)
    ready, resume = Event(), Event()
    verify = engine.report_view

    def pause(*args):
        report = verify(*args)
        ready.set()
        assert resume.wait(12)
        return report

    monkeypatch.setattr(engine, "report_view", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(runtime.run_once)
        try:
            assert ready.wait(12)
            assert client.get(path + "/report").status_code == 409
            if stop == "cancel":
                assert pool.submit(client.post, path + "/cancel").result(timeout=5).status_code == 202
                reason = "USER_CANCELLED"
            elif stop == "deadline":
                runtime.clock.seconds = 120
                with monkeypatch.context() as m:
                    m.setattr(runtime, "readers", _unavailable)
                    assert pool.submit(runtime.sweep).result(timeout=5) is None
                reason = "ACTIVE_DEADLINE_EXCEEDED"
            else:
                reader = readers.pop()
                try:
                    assert pool.submit(runtime.sweep).result(timeout=5) is None
                finally:
                    readers.append(reader)
                reason = "AUTH_REVOKED"
            terminal = client.get(path).json()
            assert terminal["reason_code"] == reason
        finally:
            resume.set()
        worker.result(timeout=12)
    assert client.get(path).json() == terminal
    report = client.get(path + "/report").json()
    assert report["claims"] == report["evidence_refs"] == []
    assert _timeline(client, path)[-1] == (terminal["status"], "terminal")


@pg
@pytest.mark.parametrize("outcome", ["completed", "cancelled", "failed"])
def test_pending_requeue_keeps_scope_and_never_regresses(setup, monkeypatch, outcome):  # noqa: F811
    client, runtime, _, payload = setup
    as_of = payload.pop("as_of")
    path, _ = create(client, payload)
    prepare = engine.prepare

    def timed_prepare(*args, **kwargs):
        runtime.clock.seconds += 3
        return prepare(*args, **kwargs)

    monkeypatch.setattr(engine, "prepare", timed_prepare)
    runtime.clock.seconds = 4
    runtime.run_once()
    prompt = client.get(path).json()
    runtime.clock.seconds += 9
    answer = {
        "clarification_id": prompt["clarification"]["clarification_id"],
        "expected_state_version": prompt["state_version"],
        "answers": {"as_of": as_of},
    }
    accepted = client.post(path + "/clarifications", json=answer).json()
    assert accepted["phase"] == "pending_requeue" and accepted["scope"] is not None
    wait = 26 if outcome == "failed" else 5
    runtime.clock.seconds += wait
    if outcome == "cancelled":
        assert client.post(path + "/cancel").status_code == 202
    else:
        runtime.run_once()
    task = client.get(path).json()
    assert task["status"] == outcome and task["scope"] == accepted["scope"]
    assert task["timing"]["first_started_at"] == prompt["timing"]["first_started_at"]
    assert task["timing"]["queue_wait_ms"] == (4 + wait) * 1000
    assert task["timing"]["active_execution_ms"] == 3000
    assert task["timing"]["clarification_wait_ms"] == 9000
    events = _timeline(client, path)
    after = events[events.index(("needs_clarification", "pending_requeue")) + 1 :]
    assert all(status != "validating" for status, _ in after)
    if outcome == "completed":
        assert after[0] == ("running", "executing")
    else:
        assert task["budget"]["tool_calls_sent"] == 0
