"""模型已响应，结算事务故障后由另一路径先提交终态。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest
from test_http_investigations import (  # noqa: F401
    admin,
    create,
    install_control,
    pg,
    setup,
)

from dataagentx.agent_provider import MockProvider, ModelReply
from dataagentx.runtime_events import current


@pg
@pytest.mark.parametrize(
    "closer,usage,reason,reconciliation",
    [
        ("cancel", (0, 0), "USER_CANCELLED", "known"),
        ("revoked", (10, 501), "AUTH_REVOKED", "estimate_exceeded"),
        ("expired", (23, 17), "ACTIVE_DEADLINE_EXCEEDED", "known"),
        ("cancel", None, "USER_CANCELLED", "unknown"),
    ],
)
def test_close_after_settlement_fault(setup, monkeypatch, closer, usage, reason, reconciliation):  # noqa: F811
    client, runtime, readers, payload = setup
    provider = runtime.provider = MockProvider()
    path, initial = create(client, payload)
    failed, resume = Event(), Event()
    received = []
    transaction, stop = runtime.store._transaction, runtime._stop

    def normalize(raw):
        received.append(raw)
        return ModelReply(raw[0], usage)

    @contextmanager
    def fault(*, readonly):
        if received and not readonly and not failed.is_set():
            raise ConnectionError("响应已到，无法打开结算事务")
        with transaction(readonly=readonly) as cur:
            yield cur

    def pause(*args):
        failed.set()
        assert resume.wait(10)
        stop(*args)

    monkeypatch.setattr(provider, "normalize_response", normalize)
    monkeypatch.setattr(runtime.store, "_transaction", fault)
    monkeypatch.setattr(runtime, "_stop", pause)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(runtime.run_once)
        try:
            assert failed.wait(10)
            if closer == "cancel":
                assert client.post(path + "/cancel").status_code == 202
            elif closer == "expired":
                runtime.clock.seconds = 120
                runtime.sweep()
            else:
                reader = readers.pop()
                try:
                    runtime.sweep()
                finally:
                    readers.append(reader)
            task = client.get(path).json()
            assert task["reason_code"] == reason
        finally:
            resume.set()
        assert worker.result(timeout=5)

    assert len(received) == 1 and client.get(path).json() == task
    report = client.get(path + "/report").json()
    budget = task["budget"]
    assert not report["claims"] and report["budget"] == budget
    assert budget["model_calls_sent"] == 1 and budget["tool_calls_sent"] == 2
    assert budget["usage_reconciliation_status"] == reconciliation
    assert (budget["input_tokens_known"], budget["output_tokens_known"]) == (usage or (0, 0))
    assert budget["output_tokens_unknown_reserved"] == (500 if usage is None else 0)
    with transaction(readonly=True) as cur:
        state = current(cur, initial["task_id"])[0]
        call = state["calls"][-1]
        assert call["kind"] == "model" and "decision" not in call
        cur.execute("SELECT record FROM dax_state.call_records WHERE call_id=%s", (call["call_id"],))
        ((record,),) = cur.fetchall()
        tokens = record["usage"]
        assert (tokens["input_tokens"], tokens["output_tokens"]) == (usage or (None, None))
        cur.execute("SELECT count(*) FROM dax_state.late_model_results WHERE call_id=%s", (call["call_id"],))
        assert cur.fetchone() == (0,)
