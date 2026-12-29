"""七个冻结操作，隔离 PostgreSQL 验证，不使用真实令牌。"""

import json
import os
import secrets
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_g1_postgres_publication import (  # noqa: F401
    CHANNEL_FIXTURE,
    admin,
    install_control,
)

from dataagentx.http_contract import BASELINE, OPENAPI, Reader, validate
from dataagentx.investigation_runtime import InvestigationRuntime
from dataagentx.main import create_app
from dataagentx.runtime_accounting import (
    LimitReached,
    budget,
    close_calls,
    dispatch,
    reserve,
    settle,
)
from dataagentx.scope import SCOPE_OPTIONAL, SCOPE_REQUIRED

URL = "/v1/investigations"
pg = pytest.mark.skipif(os.getenv("DAX_G108_TEST") != "1", reason="需要隔离 HTTP 调查库")


class Clock:
    seconds = 0

    def now(self):
        return self.seconds * 10**9, datetime(2026, 12, 29, tzinfo=timezone.utc) + timedelta(
            seconds=self.seconds
        )


def test_openapi_and_no_anonymous_access(monkeypatch):
    monkeypatch.delenv("DAX_AUTH_FILE", raising=False)
    with TestClient(create_app()) as client:
        spec = client.get("/openapi.json").json()
        assert set(spec["paths"]) >= set(OPENAPI["paths"])
        for path, item in OPENAPI["paths"].items():
            for method in item.keys() - {"parameters"}:
                operation = spec["paths"][path][method]
                assert operation["security"] == [{"BearerAuth": []}]
                assert operation["responses"] == item[method]["responses"]
                res = client.request(method, path.format(task_id=uuid4(), evidence_id=uuid4()))
                assert res.status_code == 401 and res.headers["WWW-Authenticate"] == "Bearer"
                validate("ErrorEnvelope", res.json())


def test_audited_usage_and_release():
    s = {"scope_hash": "a" * 64, "calls": [], "repairs": 0}
    limits = BASELINE["limits"]
    now = Clock().now()

    def model():
        return reserve(s, limits, "model", kind="model", estimate=1000, cap=500)

    sent = model()
    dispatch(sent, now, 1)
    assert budget(s, 0)["output_tokens_pending"] == 500
    settle(sent, now, "unknown")
    model()
    close_calls(s, now)
    assert budget(s, 0)["input_tokens_unknown_reserved"] == 1000
    actual = model()
    dispatch(actual, now, 1)
    settle(actual, now, "returned", (1500, 501))
    b = validate("BudgetView", budget(s, 5))
    assert (b["usage_reconciliation_status"], b["input_tokens_known"]) == ("estimate_exceeded", 1500)
    assert b["model_calls_sent"] == 2
    with pytest.raises(LimitReached):
        model()


@pytest.fixture
def setup(install_control):  # noqa: F811
    auth, scope, _ = install_control(CHANNEL_FIXTURE, context_changes={"dimensions": ["channel"]})
    token = secrets.token_urlsafe(32)
    # 服务端地区目录直接来自本次装载的 A3-11 输入，不读取其预期标签。
    regions = json.loads(CHANNEL_FIXTURE.read_bytes())["input"]["dimensions"]["regions"]
    registration = {
        "snapshot_id": scope.snapshot_id,
        "region_labels": {row["region_id"]: row["label"] for row in regions},
    }
    readers = [Reader(auth, sha256(token.encode()).hexdigest(), {"north": registration}, "north")]
    runtime = InvestigationRuntime(readers=lambda: readers, clock=Clock())
    runtime.sweep(restart=True)
    payload = {k: scope.as_payload()[k] for k in SCOPE_REQUIRED | SCOPE_OPTIONAL}
    payload["question"] = "两窗退款率的变化是什么？"
    headers = {"Authorization": "Bearer " + token}
    with TestClient(create_app(runtime, auto_run=False), headers=headers) as client:
        yield client, runtime, readers, payload


def create(client, payload, **kwargs):
    response = client.post(URL, json=payload, **kwargs)
    assert response.status_code == 202, response.text
    view = validate("TaskView", response.json())
    return URL + "/" + view["task_id"], view


@pg
@pytest.mark.parametrize(
    "dims,calls,refs", [([], 2, 2), (["channel"], 4, 4), (["channel", "category", "region"], 12, 12)]
)
def test_complete(setup, dims, calls, refs):
    client, runtime, _, payload = setup
    path, initial = create(client, dict(payload, dimensions=dims))
    assert initial["scope"] is None and not initial["cancel_requested"]
    assert client.get(path + "/report").status_code == 409
    runtime.clock.seconds += 4
    assert runtime.run_once()
    task = client.get(path).json()
    assert task["status"] == "completed", task.get("reason_code")
    assert task["timing"]["queue_wait_ms"] == 4000
    assert task["budget"]["tool_calls_sent"] == calls and task["budget"]["model_calls_sent"] == 0
    report = validate("ReportView", client.get(path + "/report").json())
    assert report["scope_hash"] == task["scope"]["scope_hash"]
    assert len(report["evidence_refs"]) == refs
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute("SELECT record FROM dax_state.call_records WHERE task_id=%s", (task["task_id"],))
        records = [validate("CallRecord", row[0]) for row in cur.fetchall()]
        assert len(records) == calls
        assert all(r["outcome"] == "returned" and r["scope_hash"] == report["scope_hash"] for r in records)
    assert report["claims"] and report["config_hash"] == initial["config_hash"]
    for key in ("budget", "timing", "config_hash"):
        assert report[key] == task[key]
    for ref in report["evidence_refs"]:
        res = client.get(path + "/evidence/" + ref)
        assert res.status_code == 200, res.text
        assert res.json()["evidence_id"] == ref
    assert client.get(path + "/report", headers={"Accept": "text/markdown"}).text == report["markdown"]
    assert client.get(path + "/report", headers={"Accept": "image/png"}).status_code == 406
    assert client.post(path + "/cancel").json() == task
    stream = client.get(path + "/events")
    assert "text/event-stream" in stream.headers["content-type"]
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    assert [e["event_seq"] for e in events] == list(range(1, task["state_version"] + 2))
    assert "question" not in stream.text and "calls" not in stream.text
    last = str(events[-1]["event_seq"])
    assert client.get(path + "/events", headers={"Last-Event-ID": last}).text == ""
    assert client.get(path + "/events", headers={"Last-Event-ID": "999"}).status_code == 409
    assert client.get(path + "/events", headers={"Last-Event-ID": "x"}).status_code == 400


@pg
def test_auth_shape_capacity_and_replay(setup):
    client, runtime, readers, payload = setup
    for change in (
        {"principal_id": "someone"},
        {"windows": []},
        {"question": "  "},
        {"horizon_seconds": 1},
        {"dimensions": ["region", "region"]},
        {"filters": None},
    ):
        res = client.post(URL, json={**payload, **change})
        assert res.status_code == 400
        validate("ErrorEnvelope", res.json())
    assert client.post(URL, json=dict(payload, requested_scope_id="foreign")).status_code == 403
    assert client.post(URL, json=dict(payload, question="x" * 65536)).status_code == 413
    assert client.post(URL, json=payload, headers={"Authorization": "Basic invalid"}).status_code == 401
    assert client.post(URL, json=payload, headers={"Idempotency-Key": "x" * 129}).status_code == 400
    runtime.capacity["nonterminal_per_principal"] = 1
    key = {"Idempotency-Key": str(uuid4())}
    path, task = create(client, payload, headers=key)
    shifted = datetime.fromisoformat(payload["as_of"].replace("Z", "+00:00")).astimezone(
        timezone(timedelta(hours=8))
    )
    assert create(client, dict(payload, as_of=shifted.isoformat()), headers=key)[1] == task
    assert client.post(URL, json=payload).status_code == 429
    assert client.post(URL, json=dict(payload, question="其他"), headers=key).status_code == 409
    assert client.get(URL + "/x").status_code == 400
    assert client.get(URL + "/" + str(uuid4())).status_code == 404
    original = readers[0]
    readers[0] = replace(original, auth=replace(original.auth, principal_id="another"))
    assert client.get(path).status_code == 404
    assert client.post(path + "/cancel").status_code == 404
    readers[0] = replace(original, auth=replace(original.auth, auth_version=2))
    assert client.get(path).status_code == 404
    runtime.sweep()
    readers[0] = original
    assert client.get(path).json()["reason_code"] == "AUTH_REVOKED"


@pg
def test_clarify_requeue_and_cumulative_time(setup):
    client, runtime, _, payload = setup
    windows = payload.pop("windows")
    as_of = payload.pop("as_of")
    path, _ = create(client, payload)
    runtime.clock.seconds = 3
    runtime.run_once()

    def answer(data):
        task = client.get(path).json()
        return {
            "clarification_id": task["clarification"]["clarification_id"],
            "expected_state_version": task["state_version"],
            "answers": data,
        }

    url = path + "/clarifications"
    runtime.clock.seconds += 11
    partial = answer({"windows": windows})
    assert client.post(url, json=dict(partial, expected_state_version=0)).status_code == 409
    assert client.post(url, json=partial).json()["clarification"]["fields"] == ["as_of"]
    runtime.clock.seconds += 17
    final = answer({"as_of": as_of})
    accepted = client.post(url, json=final).json()
    assert accepted["phase"] == "pending_requeue" and accepted["scope"] and not accepted["clarification"]
    assert client.post(url, json=final).json() == accepted
    assert client.post(url, json=dict(final, answers={"as_of": windows[0]["start"]})).status_code == 409
    runtime.clock.seconds += 8
    runtime.run_once()
    task = client.get(path).json()
    assert task["status"] == "completed" and task["scope"] == accepted["scope"]
    assert task["timing"]["clarification_wait_ms"] == 28000
    assert task["timing"]["queue_wait_ms"] == 11000
    assert task["timing"]["end_to_end_ms"] == 39000
    assert client.post(url, json=final).json() == task


@pg
@pytest.mark.parametrize(
    "mode,reason",
    [
        ("queue", "QUEUE_WAIT_TIMEOUT"),
        ("human", "CLARIFICATION_EXPIRED"),
        ("pending", "QUEUE_WAIT_TIMEOUT"),
        ("cancel", "USER_CANCELLED"),
        ("restart", "PROCESS_RESTARTED"),
        ("budget", "CALL_BUDGET_EXCEEDED"),
    ],
)
def test_terminal_summary(setup, mode, reason):
    client, runtime, _, payload = setup
    if mode == "budget":
        runtime.limits["tool_calls"] = 1
    as_of = payload.pop("as_of") if mode in ("pending", "human") else None
    path, task = create(client, payload)
    if mode == "cancel":
        res = client.post(path + "/cancel")
        assert res.status_code == 202 and res.json()["cancel_requested"]
    elif mode == "restart":
        runtime.clock.seconds += 6
        runtime.sweep(restart=True)
        assert client.get(path).json()["timing"]["end_to_end_ms"] == 6000
    elif mode == "budget":
        runtime.run_once()
    else:
        if as_of:
            runtime.clock.seconds = 2
            runtime.run_once()
            prompt = client.get(path).json()
            if mode == "pending":
                answer = {
                    "clarification_id": prompt["clarification"]["clarification_id"],
                    "expected_state_version": prompt["state_version"],
                    "answers": {"as_of": as_of},
                }
                assert client.post(path + "/clarifications", json=answer).status_code == 200
        runtime.clock.seconds = 1802 if mode == "human" else 30
        assert not runtime.run_once()
    task = client.get(path).json()
    assert task["reason_code"] == reason
    assert task["budget"]["tool_calls_sent"] == (mode == "budget")
    report = client.get(path + "/report").json()
    assert (report["scope_hash"] is None) == (mode not in ("pending", "budget"))
    assert report["claims"] == report["evidence_refs"] == []
    runtime.clock.seconds += 1000
    assert client.post(path + "/cancel").json() == task
    assert client.get(path + "/report").json() == report


@pg
def test_lifespan_real_supervisor(setup):
    client, runtime, _, payload = setup
    background = InvestigationRuntime(readers=runtime.readers)
    with TestClient(create_app(background), headers=dict(client.headers)) as live:
        path, _ = create(live, payload)
        until = monotonic() + 12
        while monotonic() < until:
            task = live.get(path).json()
            if task["terminal_at"]:
                break
            sleep(0.1)
        assert task["status"] == "completed"
        assert task["timing"]["active_execution_ms"] == task["budget"]["active_elapsed_ms"] > 0
        assert live.get(path + "/report").json()["timing"] == task["timing"]


@pytest.mark.parametrize("digits", range(7))
def test_offset_precision(digits):
    from dataagentx.scope import utc_instant

    fraction = "123456"[:digits]
    value = "2026-01-01T08:00:00" + ("." + fraction if fraction else "") + "+08:00"
    assert utc_instant(value, "as_of") == "2026-01-01T00:00:00." + fraction.ljust(6, "0") + "Z"


@pg
@pytest.mark.parametrize("stop", ["cancel", "deadline", "revoked"])
def test_close_gate_while_quality_in_flight(setup, monkeypatch, stop):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import dataagentx.cohort_investigation as investigation

    client, runtime, readers, payload = setup
    path, task = create(client, payload)
    reached, release = Event(), Event()
    original = investigation.read_quality_summary
    reader = readers[0]

    def pause(*args):
        result = original(*args)
        reached.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(investigation, "read_quality_summary", pause)
    with ThreadPoolExecutor() as workers:
        running = workers.submit(runtime.run_once)
        try:
            assert reached.wait(10)
            assert client.get(path + "/report").status_code == 409
            runtime.clock.seconds += 120 if stop == "deadline" else 5
            if stop == "cancel":
                assert client.post(path + "/cancel").status_code == 202
            elif stop == "revoked":
                readers.clear()
                runtime.sweep()
                assert client.get(path).status_code == 401
                readers.append(reader)
            else:
                runtime.sweep()
            final = client.get(path).json()
            assert (
                final["reason_code"]
                == {
                    "cancel": "USER_CANCELLED",
                    "deadline": "ACTIVE_DEADLINE_EXCEEDED",
                    "revoked": "AUTH_REVOKED",
                }[stop]
            )
            assert final["cancel_requested"] == (stop == "cancel")
            assert final["timing"]["active_execution_ms"] == runtime.clock.seconds * 1000
            assert final["budget"]["tool_calls_sent"] == 1
        finally:
            release.set()
        assert running.result(timeout=10)
    assert client.post(path + "/cancel").json() == final
    assert client.get(path + "/report").json()["claims"] == []
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute("SELECT record FROM dax_state.call_records WHERE task_id=%s", (task["task_id"],))
        (record,) = cur.fetchall()
        assert record[0]["outcome"] == "abandoned"
        cur.execute(
            "SELECT count(*) FROM dax_state.task_events WHERE task_id=%s AND phase='terminal'",
            (task["task_id"],),
        )
        assert cur.fetchone() == (1,)


@pg
def test_quality_block_and_evidence_ownership(setup, install_control):  # noqa: F811
    from test_g1_postgres_publication import install_duplicate_orders

    client, runtime, readers, _ = setup
    auth, scope, _ = install_duplicate_orders(install_control)
    readers[0] = replace(readers[0], auth=auth, scopes={"north": {"snapshot_id": scope.snapshot_id}})
    payload = {k: scope.as_payload()[k] for k in SCOPE_REQUIRED | SCOPE_OPTIONAL}
    path, _ = create(client, dict(payload, question="核实口径"))
    runtime.run_once()
    report = client.get(path + "/report").json()
    assert report["terminal_status"] == "insufficient_evidence"
    assert report["budget"]["tool_calls_sent"] == 1 and report["claims"] == []
    (key,) = report["evidence_refs"]
    suffix = "/evidence/" + key
    assert client.get(path + suffix).json()["payload"]["issues"][0]["code"] == "DUPLICATE_ORDER_KEY"
    other, _ = create(client, dict(payload, question="重复检查"))
    runtime.run_once()
    assert client.get(other + suffix).status_code == 404
    readers[0] = replace(readers[0], auth=replace(auth, auth_version=auth.auth_version + 1))
    for item in (suffix, "/report", "/events", ""):
        assert client.get(path + item).status_code == 404


@pg
def test_external_directory_and_ledger_redaction(setup, tmp_path, monkeypatch):
    from dataclasses import asdict

    from dataagentx.http_contract import environment_readers

    client, runtime, readers, payload = setup
    r = readers[0]
    config = tmp_path / "directory.json"
    row = {
        "enabled": True,
        "role": "analyst",
        "token_sha256": r.token_sha256,
        "authorization": asdict(r.auth),
        "scopes": r.scopes,
        "default_scope": r.default_scope,
    }
    config.write_text(json.dumps([row], default=sorted))
    monkeypatch.setenv("DAX_AUTH_FILE", str(config))
    runtime.readers = environment_readers
    path, view = create(client, payload)
    runtime.run_once()
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute(
            """SELECT i.config,e.runtime FROM dax_state.investigations i
                       JOIN dax_state.task_events e USING(task_id) WHERE i.task_id=%s""",
            (view["task_id"],),
        )
        rows = cur.fetchall()
        from dataagentx.evidence_store import fingerprint

        assert all(fingerprint(config) == view["config_hash"] for config, _ in rows)
        stored = json.dumps(rows, ensure_ascii=False)
        assert not any(
            v in stored for v in (r.token_sha256, client.headers["authorization"][7:], payload["question"])
        )
    config.write_text(json.dumps([dict(row, enabled=False)], default=sorted))
    assert client.get(path).status_code == 401
    config.write_text("{")
    assert client.get(path).status_code == 503


@pg
def test_registered_region_default_and_key_expiration(setup):
    client, runtime, readers, payload = setup
    original = readers[0]
    mapping = {"north": {**original.scopes["north"], "defaults": {"filters": payload["filters"]}}}
    readers[0] = replace(original, auth=replace(original.auth, default_all_regions=True), scopes=mapping)
    key = {"Idempotency-Key": str(uuid4())}
    partial = {k: v for k, v in payload.items() if k != "filters"}
    path, task = create(client, partial, headers=key)
    assert create(client, payload, headers=key)[0] == path
    runtime.run_once()
    final = client.get(path).json()
    assert final["scope"]["filters"] == payload["filters"]
    runtime.clock.seconds += 86400
    second, replay = create(client, payload, headers=key)
    assert second != path and replay["config_hash"] == task["config_hash"]
    assert client.post(second + "/cancel").status_code == 202


@pg
def test_concurrent_replays_return_one_task(setup):
    from concurrent.futures import ThreadPoolExecutor

    client, runtime, readers, payload = setup
    key = str(uuid4())
    with ThreadPoolExecutor(max_workers=4) as pool:
        views = [f.result() for f in [pool.submit(runtime.create, readers[0], payload, key) for _ in range(4)]]
    assert len({v["task_id"] for v in views}) == 1
    assert runtime.queue_stats() == {"queued": [0], "pending_requeue": []}
    assert client.post(URL + "/" + views[0]["task_id"] + "/cancel").status_code == 202
