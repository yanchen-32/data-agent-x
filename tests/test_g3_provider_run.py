"""仅用离线 Mock 和合成单价验证运行级停发。费用不代表任何供应商报价。"""

import json
import os
from fractions import Fraction
from uuid import UUID, uuid4

import pytest
from test_g3_provider_audit import BINDING
from test_http_investigations import (  # noqa: F401
    URL,
    admin,
    create,
    install_control,
    setup,
)

from dataagentx.agent_dispatch import _late
from dataagentx.agent_provider import MockProvider, ModelReply
from dataagentx.http_contract import validate
from dataagentx.investigation_runtime import InvestigationRuntime
from dataagentx.provider_run import ProviderRun
from dataagentx.runtime_events import current

pg = pytest.mark.skipif(
    os.getenv("DAX_G303_TEST") != "1" or os.getenv("PGDATABASE") != "dax_g1_probe_db",
    reason="仅在隔离 PostgreSQL 验证整轮模拟预算",
)
PRICE = BINDING | {
    "provider": "mock",
    "model": "feedback-v1",
    "full_input_estimator": "ceil-utf8-bytes-div-3",
    "max_cost": "0.1",
}


def test_immutable_registration_and_capability_check():
    source = PRICE.copy()
    run = ProviderRun(uuid4(), source)
    source["max_cost"] = "100"
    with pytest.raises(TypeError):
        run.binding["provider"] = "different"
    metadata = MockProvider().configuration()
    config = run.configuration(metadata, 500)
    assert config["binding"] == PRICE
    for key in ("estimator", "version", "mode"):
        with pytest.raises(ConnectionError):
            run.configuration(metadata | {key: "other"}, 500)
    with pytest.raises(ConnectionError):
        run.configuration(metadata, 501)
    with pytest.raises(ValueError):
        ProviderRun("from-client", PRICE)


def test_nonmock_metadata_must_match_binding_without_extra_fields():
    run = ProviderRun(uuid4(), BINDING)
    descriptor = {
        "mode": "real",
        "provider": BINDING["provider"],
        "model": BINDING["model"],
        "estimator": BINDING["full_input_estimator"],
        "max_output_tokens": BINDING["max_output_tokens"],
        "usage_policy": BINDING["usage_policy"],
        "cancellation_policy": BINDING["cancellation_policy"],
    }
    assert run.configuration(descriptor, 500)["binding"] == BINDING
    for key in [*descriptor, "unregistered"]:
        with pytest.raises(ConnectionError):
            run.configuration(descriptor | {key: "mismatch"}, 500)


def _execute(system, *, worker=None):
    client, runtime, _, payload = system
    path, initial = create(client, dict(payload, dimensions=[]))
    assert (worker or runtime).run_once()
    report = validate("ReportView", client.get(path + "/report").json())
    with runtime.store._transaction(readonly=True) as cur:
        state = current(cur, initial["task_id"])[0]
        cur.execute(
            """SELECT record FROM dax_state.call_records WHERE task_id=%s AND record->>'kind'='model'""",
            (state["task_id"],),
        )
        records = [validate("CallRecord", row[0]) for row in cur.fetchall()]
    assert report["terminal_status"] == state["status"]
    assert len(records) == report["budget"]["model_calls_sent"]
    calls = {c["call_id"]: c for c in state["calls"]}
    if state["status"] != "completed":
        assert not report["claims"] and not report["evidence_refs"]
    print(
        "G3_RUN",
        json.dumps(
            {
                "case": os.environ["PYTEST_CURRENT_TEST"].split("::")[-1].split(" (")[0],
                "run_id": str(runtime.provider_run.run_id),
                "limits": {
                    k: runtime.provider_run.binding[k] for k in ("max_calls", "max_cost", "usage_policy")
                },
                "task_id": state["task_id"],
                "status": state["status"],
                "reason": state["reason_code"],
                "models": [
                    {
                        "call_id": r["call_id"],
                        "outcome": r["outcome"],
                        "usage": r["usage"],
                        "estimate": calls[r["call_id"]]["estimate"],
                        "cap": calls[r["call_id"]]["cap"],
                    }
                    for r in records
                ],
            }
        ),
    )
    return path, state, records


@pg
@pytest.mark.parametrize(
    "limit, effect, reason",
    [
        ({"max_calls": 1}, "ok", "RUN_CALL_LIMIT"),
        ({"max_cost": "0.005"}, "ok", "RUN_COST_LIMIT"),
        ({"max_cost": "0.005"}, "unknown", "RUN_COST_LIMIT"),
        ({"max_cost": "0.007", "usage_policy": "always_reserved"}, "ok", "RUN_COST_LIMIT"),
        ({}, "excess", "ESTIMATE_EXCEEDED"),
    ],
)
def test_stopped_across_tasks_and_restart(setup, limit, effect, reason):  # noqa: F811
    _, runtime, readers, _ = setup
    runtime.provider = MockProvider([effect])
    run_id = uuid4()
    runtime.provider_run = ProviderRun(run_id, PRICE | limit)
    _, first, records = _execute(setup)
    assert first["status"] == "completed" and len(records) == 1
    call = first["calls"][-1]
    usage = records[0]["usage"]
    if effect == "unknown":
        assert usage["status"] == "unknown" and usage["input_tokens"] is None
        inputs, outputs = call["estimate"], call["cap"]
    else:
        assert usage["status"] == "known"
        inputs, outputs = call["input"], call["output"]
    assert usage["price_config_id"] == PRICE["price_config_id"] and usage["currency"] == PRICE["currency"]
    assert Fraction(usage["estimated_cost"]) == Fraction(inputs + 2 * outputs, 400_000)
    # 新实例未继承内存中的计量，必须以已提交的事件为准。
    worker = InvestigationRuntime(
        readers=lambda: readers,
        clock=runtime.clock,
        provider=MockProvider([effect]),
        provider_run=ProviderRun(run_id, PRICE | limit),
    )
    _, second, sent = _execute(setup, worker=worker)
    assert (second["status"], second["reason_code"]) == ("budget_exceeded", reason)
    assert not sent and [c["kind"] for c in second["calls"]] == ["tool", "tool"]


@pg
def test_timeout_occupies_run_limit_but_proven_unsent_does_not(setup):  # noqa: F811
    runtime = setup[1]
    runtime.provider_run = ProviderRun(uuid4(), PRICE | {"max_calls": 1})
    runtime.provider = MockProvider(["not_sent"])
    _, first, sent = _execute(setup)
    assert not sent and first["calls"][-1]["outcome"] == "released"
    runtime.provider = MockProvider(["timeout"])
    _, second, sent = _execute(setup)
    assert second["reason_code"] == "RUN_CALL_LIMIT"
    assert len(sent) == 1 and sent[0]["usage"]["status"] == "unknown"
    assert sent[0]["outcome"] == "error"


@pg
def test_late_usage_changes_next_admission_only(setup):  # noqa: F811
    client, runtime, _, _ = setup
    runtime.provider_run = ProviderRun(uuid4(), PRICE)
    runtime.provider = MockProvider(["unknown"])
    path, first, records = _execute(setup)
    before = client.get(path + "/report").json()
    call = first["calls"][-1]
    _late(runtime, UUID(first["task_id"]), call["call_id"], ModelReply("", (call["estimate"] + 1, 0)))
    assert client.get(path + "/report").json() == before
    assert records[0]["usage"]["status"] == "unknown"
    _, second, sent = _execute(setup)
    assert second["reason_code"] == "ESTIMATE_EXCEEDED" and not sent


@pg
def test_registration_cannot_be_replaced_or_declared_by_client(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.provider = MockProvider()
    run_id = uuid4()
    runtime.provider_run = ProviderRun(run_id, PRICE)
    assert _execute(setup)[1]["status"] == "completed"
    assert client.post(URL, json=dict(payload, provider_run={"run_id": str(uuid4())})).status_code == 400
    runtime.provider_run = ProviderRun(run_id, PRICE | {"max_cost": "100"})
    assert client.post(URL, json=payload).status_code == 503
    runtime.provider_run = None
    monkeypatch.setattr(runtime.provider, "configuration", lambda: {"mode": "real"})
    assert client.post(URL, json=payload).status_code == 503
