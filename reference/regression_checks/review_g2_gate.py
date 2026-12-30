"""G2 增量验收。显式在一次性 PostgreSQL 运行，保留原矩阵和测试分母。"""

import json
import multiprocessing
import os
from contextlib import contextmanager
from fractions import Fraction
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from test_g1_postgres_publication import (  # noqa: F401
    FIXTURES,
    admin,
    install_channel_probe,
    install_control,
)
from test_g1_report_capacity import _run
from test_http_investigations import create, setup  # noqa: F401

import dataagentx.investigation_runtime as engine
from dataagentx.agent_provider import MockProvider
from dataagentx.investigation_runtime import InvestigationRuntime
from dataagentx.main import create_mock_app
from dataagentx.runtime_accounting import Clock
from dataagentx.runtime_events import current

pytestmark = pytest.mark.skipif(
    os.getenv("DAX_G108_TEST") != "1"
    or os.getenv("PGDATABASE") != "dax_g1_probe_db"
    or os.getenv("DAX_G2_GATE_REVIEW") != "1",
    reason="仅在显式启用的一次性验收库运行",
)


def observe(case, **values):
    print("\nG2_REVIEW", json.dumps({"case": case, **values}, ensure_ascii=False, sort_keys=True))


def _sql_worker(readers, number, phase, pipe):
    """用驱动真实完成一次业务查询，控制应用库回执提交前后的进程退出。"""
    if multiprocessing.parent_process() is None:
        raise RuntimeError("只能在隔离测试子进程中退出")
    runtime = InvestigationRuntime(readers=lambda: readers, provider=MockProvider())
    original_send, original_append = runtime._send_sql, engine.append
    dispatched = []

    def stop():
        pipe.send(dispatched)
        pipe.close()
        os._exit(31)

    def track(task, session, reservation, begin):
        if reservation is None:
            return original_send(task, session, reservation, begin)
        if len(dispatched) + 1 == number and phase == "not_started":
            stop()

        def confirmed():
            begin()
            # 只在本次故障点等待业务库确认。SQL、查询值和运行时账本由原实现生成。
            if len(dispatched) + 1 == number:
                session.wait(monotonic() + 10)
            dispatched.append(reservation.call_id)

        deadline = original_send(task, session, reservation, confirmed)
        if len(dispatched) == number and phase == "committed":
            stop()
        return deadline

    def after_insert(cur, state, *args, **kwargs):
        result = original_append(cur, state, *args, **kwargs)
        if (
            phase == "uncommitted"
            and len(dispatched) == number
            and state["calls"][-1]["outcome"] == "dispatched"
        ):
            stop()
        return result

    runtime._send_sql = track
    engine.append = after_insert
    runtime.run_once()


def _read(runtime, client, path):
    task = client.get(path).json()
    report = client.get(path + "/report").json()
    assert task["phase"] == "terminal" and task["status"] == report["terminal_status"]
    assert task["budget"] == report["budget"]
    with runtime.store._transaction(readonly=True) as cur:
        key = task["task_id"]
        state = current(cur, key)[0]
        cur.execute(
            "SELECT count(*) FROM dax_state.task_events WHERE task_id=%s AND phase='terminal'", (key,)
        )
        assert cur.fetchone() == (1,)
        cur.execute("SELECT record FROM dax_state.call_records WHERE task_id=%s", (key,))
        records = [r[0] for r in cur.fetchall()]
    return task, report, state, records


@pytest.mark.parametrize(
    "number,phase",
    [(1, "not_started"), (1, "uncommitted"), (2, "uncommitted"), (3, "uncommitted"), (3, "committed")],
)
def test_restart_sql(setup, number, phase):  # noqa: F811
    client, runtime, readers, payload = setup
    runtime.provider, runtime.clock = MockProvider(), Clock()
    path, _ = create(client, payload)
    ctx = multiprocessing.get_context("spawn")
    receiver, sender = ctx.Pipe(duplex=False)
    child = ctx.Process(target=_sql_worker, args=(readers, number, phase, sender))
    with receiver, sender:
        child.start()
        child.join(20)
        if child.is_alive():
            child.terminate()
            child.join(5)
            pytest.fail("进程未到达预定退出点")
        assert child.exitcode == 31 and receiver.poll(1)
        sent = receiver.recv()
    assert len(sent) == (number - 1 if phase == "not_started" else number)
    restored = InvestigationRuntime(readers=runtime.readers, provider=MockProvider())
    assert restored.sweep(restart=True) is None and not restored.run_once()
    task, report, state, records = _read(restored, client, path)
    assert task["reason_code"] == "PROCESS_RESTARTED" and not report["claims"]
    tools = {c["call_id"] for c in records if c["kind"] == "tool"}
    observe(
        "sql",
        number=number,
        phase=phase,
        sent=len(sent),
        records=len(tools),
        counted=task["budget"]["tool_calls_sent"],
        outcome=state["calls"][-1]["outcome"],
        matched=tools == set(sent),
        status=task["reason_code"],
        claims=len(report["claims"]),
    )
    assert tools == set(sent) and task["budget"]["tool_calls_sent"] == len(sent)


@pytest.mark.parametrize(
    "effect,phase",
    [
        ("ok", "uncommitted"),
        ("excess", "uncommitted"),
        ("excess", "committed"),
    ],
)
def test_usage_receipt(setup, monkeypatch, effect, phase):  # noqa: F811
    client, runtime, _, payload = setup
    provider = runtime.provider = MockProvider([effect])
    path, _ = create(client, payload)
    receipts, interrupted = [], False
    original, transaction = provider.normalize_response, runtime.store._transaction

    def record(raw):
        response = original(raw)
        receipts.append(response.usage)
        return response

    @contextmanager
    def interrupt(*, readonly):
        nonlocal interrupted
        with transaction(readonly=readonly) as cur:
            yield cur
            trigger = not readonly and bool(receipts) and not interrupted
            if trigger:
                interrupted = True
                if phase == "uncommitted":
                    raise ConnectionError("模拟模型结算事务在提交前中断")
        if trigger:
            raise ConnectionError("模拟模型结算已提交但提交回执丢失")

    monkeypatch.setattr(provider, "normalize_response", record)
    monkeypatch.setattr(runtime.store, "_transaction", interrupt)
    assert runtime.run_once() and interrupted
    task, report, _, records = _read(runtime, client, path)
    assert not report["claims"] and len(receipts) == 1
    (model,) = [c for c in records if c["kind"] == "model"]
    b = task["budget"]
    known = (b["input_tokens_known"], b["output_tokens_known"])
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute("SELECT count(*) FROM dax_state.late_model_results WHERE call_id=%s", (model["call_id"],))
        late_count = cur.fetchone()[0]
    observe(
        "usage",
        effect=effect,
        phase=phase,
        actual=receipts[0],
        known=known,
        estimated=b["input_tokens_estimated"],
        unknown_reserved=[b["input_tokens_unknown_reserved"], b["output_tokens_unknown_reserved"]],
        late_count=late_count,
        usage=model["usage"]["status"],
        token_status=b["usage_reconciliation_status"],
        status=task["reason_code"],
        models=b["model_calls_sent"],
        tools=b["tool_calls_sent"],
        claims=len(report["claims"]),
    )
    assert b["model_calls_sent"] == 1 and b["tool_calls_sent"] == 2
    assert known == receipts[0] and model["usage"]["status"] == "known"
    assert (model["usage"]["input_tokens"], model["usage"]["output_tokens"]) == known
    assert b["usage_reconciliation_status"] == ("estimate_exceeded" if effect == "excess" else "known")


@pytest.mark.parametrize(
    "fixture", ["07_same_label_distinct_category_ids.json", "08_category_entry_exit.json"]
)
def test_category_contributions(setup, install_control, fixture):  # noqa: F811
    """将既有 A3-07 和 A3-08v2 静态真值延伸至 G2 报告与分析证据读回。"""
    setup[1].provider = MockProvider()
    source = FIXTURES / fixture
    report, docs = _run(setup, install_control(source, context_changes={"dimensions": ["category"]}))
    assert report["terminal_status"] == "completed" and len(docs) == 4
    expected = json.loads(source.read_bytes())["expected"]
    for i in (1, 2):
        assert docs[i]["payload"]["rows"] == [
            r for r in expected["aggregate_rows"] if bool(r["dimension_id"]) == (i == 2)
        ]
    # G1_05_boundaries B01 和 G0 M03 手算台账，按类别身份、贡献类型逐项比对。
    if fixture.startswith("07"):
        values = {
            ("category_a", "within"): "1/4",
            ("category_a", "structure"): "0",
            ("category_b", "within"): "-1/2",
            ("category_b", "structure"): "0",
        }
    else:
        values = {
            ("category_a", "within"): "3/8",
            ("category_a", "structure"): "-1/8",
            ("category_b", "exit"): "-1/2",
            ("category_c", "entry"): "3/4",
        }
    analysis = docs[3]["payload"]
    actual = {(r["group_id"], r["contribution_type"]): str(Fraction(r["value"])) for r in analysis["results"]}
    claims = {
        (r["group_id"], r["contribution_type"]): str(Fraction(r["typed_value"]))
        for r in report["claims"]
        if r["kind"] == "contribution"
    }
    assert len(analysis["results"]) == 4 and actual == claims == values
    assert Fraction(analysis["decomposition_residual"]) == 0
    delta = sum(Fraction(x) for x in actual.values())
    assert delta == Fraction(expected["metrics"]["absolute_change_ratio"])
    observe("category", fixture=fixture, delta=str(delta), terms=len(actual), refs=len(docs))


def test_later_dimension_truncated(setup, install_control):  # noqa: F811
    def install(*args, **kwargs):
        kwargs["context_changes"]["dimensions"] = ["channel", "category", "region"]
        return install_control(*args, **kwargs)

    setup[1].provider = MockProvider()
    report, docs = _run(setup, install_channel_probe(install, 1001))
    counts = report["budget"]
    observe(
        "multi_truncated",
        status=report["terminal_status"],
        refs=len(docs),
        claims=len(report["claims"]),
        models=counts["model_calls_sent"],
        tools=counts["tool_calls_sent"],
    )
    assert report["terminal_status"] == "insufficient_evidence" and not report["claims"]
    assert [d["kind"] for d in docs] == ["quality", "query", "query"]
    assert docs[-1]["payload"]["truncated"] and not docs[-1]["payload"]["rows"]
    assert (counts["tool_calls_sent"], counts["model_calls_sent"]) == (7, 4)


def _await_phase(client, path, phase):
    end = monotonic() + 12
    while monotonic() < end:
        task = client.get(path).json()
        if task["phase"] == phase:
            return task
        sleep(0.05)
    pytest.fail(f"未自动到达 {phase}")


def test_automatic_requeue(setup, monkeypatch):  # noqa: F811
    initial, original, _, payload = setup
    app = create_mock_app()
    runtime = app.state.runtime
    runtime.readers = original.readers
    runtime.capacity["queued_tasks"] = 1
    waiting, resume = Event(), Event()
    request = runtime.provider.await_result

    def busy(handle, timeout):
        waiting.set()
        assert resume.wait(10)
        return request(handle, timeout)

    monkeypatch.setattr(runtime.provider, "await_result", busy)
    with TestClient(app, headers={"Authorization": initial.headers["authorization"]}) as client:
        partial = payload.copy()
        answer = partial.pop("as_of")
        target, _ = create(client, partial)
        first = _await_phase(client, target, "awaiting_user")
        try:
            occupied, _ = create(client, payload)
            assert waiting.wait(10)
            queued, _ = create(client, payload)
            assert client.post("/v1/investigations", json=payload).status_code == 429
            res = client.post(
                target + "/clarifications",
                json={
                    "expected_state_version": first["state_version"],
                    "clarification_id": first["clarification"]["clarification_id"],
                    "answers": {"as_of": answer},
                },
            )
            assert res.status_code == 200 and res.json()["phase"] == "pending_requeue"
            pending = res.json()
            assert client.post(queued + "/cancel").status_code == 202
        finally:
            resume.set()
        assert _await_phase(client, occupied, "terminal")["status"] == "completed"
        _await_phase(client, target, "terminal")
        task, report, _, _ = _read(runtime, client, target)
        observe(
            "automatic_requeue",
            status=task["status"],
            refs=len(report["evidence_refs"]),
            before=first["timing"]["queue_wait_ms"],
            after=task["timing"]["queue_wait_ms"],
        )
        assert task["status"] == "completed" and report["claims"]
        assert task["timing"]["first_started_at"] == first["timing"]["first_started_at"]
        assert task["timing"]["queue_wait_ms"] > first["timing"]["queue_wait_ms"]
        assert task["timing"]["clarification_wait_ms"] == pending["timing"]["clarification_wait_ms"]
