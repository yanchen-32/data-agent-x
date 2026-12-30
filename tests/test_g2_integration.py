"""24 个预登记开发任务。隔离库内从 HTTP 受理到终态读回，独立比较真实结果。"""

import csv
import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic

import pytest
from test_g1_postgres_publication import (  # noqa: F401
    CHANNEL_FIXTURE,
    FIXTURES,
    ROOT,
    admin,
    install_channel_probe,
    install_control,
    install_duplicate_orders,
)
from test_http_investigations import create, pg, setup  # noqa: F401
from test_t02_postgres_remaining import _without_missing_product

from dataagentx.agent_provider import MockProvider
from dataagentx.http_contract import validate
from dataagentx.investigation_runtime import InvestigationRuntime
from dataagentx.runtime_accounting import Clock as SystemClock
from dataagentx.runtime_events import current
from dataagentx.scope import SCOPE_OPTIONAL, SCOPE_REQUIRED
from reference.category_cohort import calculate_category_reference
from reference.channel_cohort import calculate_channel_reference
from reference.cohort import calculate_reference
from reference.contribution import calculate_contribution_reference
from reference.region_cohort import calculate_region_reference

MATRIX = ROOT / "reference/g2/matrix.csv"
DIGEST = "0bd4ea5fc4b15c090ff275ce5548110325345927c46e8d06c69ccaebec7a1802"
SCENARIOS = [f"G2{number:02d}" for number in range(1, 25)]
DIMENSIONS = {
    "category": calculate_category_reference,
    "channel": calculate_channel_reference,
    "region": calculate_region_reference,
}


def _labels():
    assert sha256(MATRIX.read_bytes()).hexdigest() == DIGEST
    with MATRIX.open(encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert [r["id"] for r in rows] == SCENARIOS
    return {r["id"]: r for r in rows}


def test_preregistered_matrix():
    labels = _labels()
    assert len({x["分层"] for x in labels.values()}) == 6
    assert all(0 <= int(r["模型次数"]) <= 8 and 0 <= int(r["工具次数"]) <= 12 for r in labels.values())


def _install(case, install):
    if case == "G201":
        return install(CHANNEL_FIXTURE, context_changes={"filters": {"region_ids": []}})
    if case == "G202":
        return install(CHANNEL_FIXTURE, side="b", context_changes={"dimensions": ["channel"]})
    if case == "G203":
        return install(
            FIXTURES / "09_unknown_category_preserved.json",
            context_changes={"dimensions": ["category"]},
        )
    if case in {"G204", "G220"}:
        return install(CHANNEL_FIXTURE, context_changes={"dimensions": list(DIMENSIONS)})
    if case == "G205":
        return install_duplicate_orders(install)
    if case == "G206":
        return install(
            FIXTURES / "10_missing_product_join_blocks.json",
            normalized=_without_missing_product,
        )
    if case == "G207":
        return install(
            FIXTURES / "01_maturity_watermark.json",
            variant="A3-01-IMMATURE",
            input_change=lambda d: d["context"]["watermark"].update(refunds_through="2026-09-15T00:00:00Z"),
        )
    if case == "G208":
        return install_channel_probe(install, 1001)
    return None


def _oracle(case, scope, evidence, docs):
    source = FIXTURES / "09_unknown_category_preserved.json" if case == "G203" else CHANNEL_FIXTURE
    data = json.loads(source.read_bytes())["input"]
    if case == "G201":
        data["context"]["filters"] = {"region_ids": []}
    metrics = calculate_reference(data)["metrics"]
    assert scope["filters"] == data["context"]["filters"]
    assert scope["domain_id"] == ("domain_m02_b" if case == "G202" else "domain_m02_a")
    totals = [(metrics[name]["N"], metrics[name]["U"]) for name in ("baseline", "current")]
    checked = {}
    for i, dimension in enumerate(scope["dimensions"] or [None]):
        total = evidence[4 * i + 1]["payload"]["rows"]
        assert [(r["paid_orders"], r["refunded_orders"]) for r in total] == totals
        for r, (n, u) in zip(total, totals, strict=True):
            assert abs(Fraction(r["rate"]) - Fraction(u, n)) < Fraction(1, 10**48)
        if not dimension:
            continue
        expected = DIMENSIONS[dimension](data)
        groups = evidence[4 * i + 2]["payload"]["rows"]
        counts = [(r["window_index"], r["group_id"], r["paid_orders"], r["refunded_orders"]) for r in groups]
        assert counts == [
            (r["window_index"], r["group_id"], r["paid_orders"], r["refunded_orders"])
            for r in expected["aggregate_rows"]
            if r["dimension_id"] == dimension
        ]
        assert all(r["dimension_id"] == dimension for r in groups)
        for row in groups:
            assert abs(
                Fraction(row["rate"]) - Fraction(row["refunded_orders"], row["paid_orders"])
            ) < Fraction(1, 10**48)
        oracle = calculate_contribution_reference(expected, dimension_id=dimension)
        analysis = evidence[4 * i + 3]
        payload = analysis["payload"]
        fractions = docs[analysis["evidence_id"]]["private"]["details"]["fractions"]
        assert analysis["upstream_ids"] == [e["evidence_id"] for e in evidence[4 * i + 1 : 4 * i + 3]]
        actual = {
            (r["group_id"], r["contribution_type"]): Fraction(*v)
            for r, v in zip(payload["results"], fractions, strict=True)
        }
        assert len(actual) == len(payload["results"])
        assert actual == {
            (key, kind): value
            for key, group in oracle["groups"].items()
            for kind, value in group["contributions"].items()
        }
        assert sum(actual.values()) == metrics["absolute_change_ratio"]
        assert Fraction(payload["decomposition_residual"]) == oracle["totals"]["residual"] == 0
        checked[dimension] = {
            "rows": counts,
            "contributions": [[*k, str(v)] for k, v in actual.items()],
            "residual": "0",
        }
    return {
        "source": source.name,
        "sha256": sha256(source.read_bytes()).hexdigest(),
        "counts": totals,
        "delta": str(metrics["absolute_change_ratio"]),
        "dimensions": checked,
    }


def _readback(runtime, client, path):
    task = validate("TaskView", client.get(path).json())
    assert task["phase"] == "terminal", task["status"]
    report = validate("ReportView", client.get(path + "/report").json())
    assert "离线 Mock" in report["markdown"] and any("离线 Mock" in note for note in task["limitations"])
    assert report["terminal_status"] == task["status"]
    assert report["budget"] == task["budget"] and report["timing"] == task["timing"]
    assert report["budget"]["active_elapsed_ms"] == report["timing"]["active_execution_ms"]
    assert report["config_hash"] == task["config_hash"]
    assert client.post(path + "/cancel").json() == task
    evidence = [
        validate("EvidenceEnvelope", client.get(path + "/evidence/" + k).json())
        for k in report["evidence_refs"]
    ]
    assert [e["evidence_id"] for e in evidence] == report["evidence_refs"]
    tid = task["task_id"]
    with runtime.store._transaction(readonly=True) as cur:
        state = current(cur, tid)[0]
        cur.execute(
            "SELECT count(*) FROM dax_state.task_events WHERE task_id=%s AND phase='terminal'",
            (tid,),
        )
        assert cur.fetchone() == (1,)
        cur.execute("SELECT record FROM dax_state.call_records WHERE task_id=%s", (tid,))
        records = {r[0]["call_id"]: validate("CallRecord", r[0]) for r in cur.fetchall()}
        cur.execute(
            "SELECT evidence_id,document FROM dax_state.evidences WHERE task_id=%s",
            (tid,),
        )
        docs = {str(key): json.loads(doc) for key, doc in cur.fetchall()}
    sent = [c for c in state["calls"] if c["outcome"] != "released"]
    released = [c for c in state["calls"] if c["outcome"] == "released"]
    if task["reason_code"] == "MODEL_NOT_SENT":
        (unused,) = released
        assert unused["kind"] == "model" and unused["usage"] == "not_sent"
        assert "dispatch_at" not in unused and unused["call_id"] not in records
    else:
        assert not released
    assert len(records) == len(sent) == task["budget"]["model_calls_sent"] + task["budget"]["tool_calls_sent"]
    assert {c["call_id"] for c in sent} == set(records)
    for c in sent:
        record = records[c["call_id"]]
        assert record["outcome"] == c["outcome"] and record["scope_hash"] == task["scope"]["scope_hash"]
        assert record["task_id"] == tid
    linked = {}
    for c in sent:
        if c["kind"] == "tool":
            result = validate("ToolResult", c["result"])
            assert result["call_id"] == c["call_id"]
            if not result["evidence_ids"]:
                assert task["status"] in {"failed", "cancelled", "budget_exceeded"}
                if c["name"] == "sql.query":
                    assert c["query_id"] and c["execution"]["scope_hash"] == task["scope"]["scope_hash"]
                    assert len(c["execution"]["executed_sql_hash"]) == 64
                    assert c["quality_call_id"] in records
                continue
            (key,) = result["evidence_ids"]
            doc = docs[key]
            assert doc["private"]["call_id"] == result["call_id"] == c["call_id"]
            env = doc["envelope"]
            assert env["content_hash"] == c["evidence_hash"]
            assert env["domain_id"] == task["scope"]["domain_id"]
            assert env["task_id"] == tid and env["scope_hash"] == task["scope"]["scope_hash"]
            assert result["truncated"] == env["payload"].get("truncated", False)
            assert c.get("query_id") == env["payload"].get("query_id")
            linked[key] = c["call_id"]
    assert set(docs) == set(linked)
    for key in docs.keys() - set(report["evidence_refs"]):
        assert client.get(path + "/evidence/" + key).status_code == 404
    assert tid not in runtime.connections
    return task, report, evidence, docs, sent


def _verify(case, task, report, evidence, docs, sent):
    label = _labels()[case]
    assert (task["status"], task["reason_code"]) == (
        label["预期终态"],
        label["原因"] or None,
    )
    budget = task["budget"]
    assert (
        budget["tool_calls_sent"],
        budget["model_calls_sent"],
        budget["semantic_repairs"],
        len(evidence),
    ) == tuple(int(label[name]) for name in ("工具次数", "模型次数", "语义修正", "公开引用数"))
    assert budget["input_tokens_estimated"] <= 20000 and budget["output_tokens_requested_cap"] <= 4000
    if task["status"] == "completed":
        assert report["claims"] and len(docs) == len(evidence)
        return _oracle(case, task["scope"], evidence, docs)
    assert not report["claims"] and "个百分点" not in report["markdown"]
    if task["status"] == "insufficient_evidence":
        assert label["核验要点"] in report["markdown"]
        assert all(env["kind"] != "analysis" and not env["payload"].get("rows") for env in evidence)
        assert not any(c["name"] == "analysis.run" for c in sent)
        quality = evidence[0]
        details = docs[quality["evidence_id"]]["private"]["details"]
        assert details["outcome"] == (
            "blocked_by_quality" if case in {"G205", "G206"} else "insufficient_evidence"
        )
        assert label["核验要点"] in details["reasons"]
        return {
            "outcome": details["outcome"],
            "reasons": details["reasons"],
            "issues": quality["payload"]["issues"],
        }
    return {"quality_summary": report["quality_summary"]}


class _ChangedAction(MockProvider):
    """测试端替换候选动作，模型不会接触验收标签。"""

    def __init__(self, change, other_key=None):
        super().__init__()
        self.change, self.other_key = change, other_key

    def configuration(self):
        return {**super().configuration(), "test_change": self.change}

    def propose(self, context):
        action = super().propose(context)
        if self.change == "template":
            action["arguments"]["template_id"] = "unregistered"
        if self.change == "scope":
            action["arguments"]["scope_hash"] = "0" * 64
        if self.change == "early":
            return {"action_type": "finish", "candidate_claims": [], "limitations": []}
        if self.change == "other" and action.get("tool_name") == "analysis.run":
            action["arguments"]["query_evidence_ids"][0] = self.other_key
            action["input_evidence_ids"][0] = self.other_key
        if self.change == "repeat" and action.get("tool_name") == "analysis.run":
            action.update(
                tool_name="sql.query",
                input_evidence_ids=[],
                arguments={
                    "scope_hash": context["scope"]["scope_hash"],
                    "template_id": "cohort_by_dimension",
                    "dimension": "channel",
                },
            )
        return action


class _Delayed(MockProvider):
    def __init__(self):
        super().__init__()
        self.waiting = Event()
        self.aborts = []

    def configuration(self):
        return {**super().configuration(), "test_change": "delayed"}

    def await_result(self, handle, timeout):
        # 在本地中止后返回一份已生成的合法响应，模拟仍在途的远端。
        result = super().await_result(handle, timeout)
        self.waiting.set()
        assert handle.aborted.wait(8)
        return result

    def abort_local(self, handle):
        self.aborts.append(handle.call_id)
        super().abort_local(handle)


def _model(case, runtime, client, payload):
    if case == "G211":
        path, _ = create(client, payload)
        assert runtime.run_once()
        other_key = client.get(path + "/report").json()["evidence_refs"][1]
        return _ChangedAction("other", other_key)
    changes = {"G209": "template", "G210": "scope", "G212": "early", "G216": "repeat"}
    if case in changes:
        return _ChangedAction(changes[case])
    if case == "G223":
        return _Delayed()
    if case == "G224":
        return _ExitDuringWait()
    effects = {
        "G213": ["bad_json"],
        "G214": ["timeout"],
        "G215": ["timeout"] * 3,
        "G217": ["not_sent"],
        "G218": ["unknown"],
        "G219": ["excess"],
        "G220": ["timeout"] * 2,
    }
    return MockProvider(effects.get(case, ()))


class _ExitDuringWait(MockProvider):
    def configuration(self):
        return {**super().configuration(), "test_change": "process_exit"}

    def await_result(self, handle, timeout):
        # 只在专用测试子进程中模拟启动已提交、响应未结算时的进程退出。
        if multiprocessing.parent_process() is None:
            raise RuntimeError("只能在测试子进程触发故障")
        os._exit(23)


class _ExitDuringBegin(_ExitDuringWait):
    def begin(self, request, call_id):
        super().begin(request, call_id)
        if multiprocessing.parent_process() is None:
            raise RuntimeError("只能在测试子进程触发故障")
        # 下游已经接收，调用方尚未来得及提交启动回执。
        os._exit(24)


def _interrupted_worker(readers, adapter):
    InvestigationRuntime(readers=lambda: readers, provider=adapter()).run_once()


def _interrupt(runtime):
    worker = multiprocessing.get_context("spawn").Process(
        target=_interrupted_worker, args=(runtime.readers(), type(runtime.provider))
    )
    worker.start()
    worker.join(15)
    if worker.is_alive():
        worker.terminate()
        worker.join(5)
        pytest.fail("隔离子进程没有按预定位置退出")
    return worker.exitcode


@pg
def test_restart_between_acceptance_and_dispatch_receipt(setup):  # noqa: F811
    client, runtime, _, payload = setup
    runtime.clock = SystemClock()
    runtime.provider = _ExitDuringBegin()
    path, _ = create(client, payload)
    assert _interrupt(runtime) == 24
    replacement = InvestigationRuntime(readers=runtime.readers, provider=MockProvider())
    assert replacement.sweep(restart=True) is None and not replacement.run_once()
    task, report, _, _, sent = _readback(replacement, client, path)
    assert task["reason_code"] == "PROCESS_RESTARTED" and not report["claims"]
    assert task["budget"]["model_calls_sent"] == 1
    assert task["budget"]["output_tokens_unknown_reserved"] == 500
    assert sent[-1]["outcome"] == sent[-1]["usage"] == "unknown"
    assert sent[-1]["reason_code"] == "MODEL_DISPATCH_UNKNOWN"


def _restart_case(runtime, client, path):
    exit_code = _interrupt(runtime)
    assert exit_code == 23
    before = client.get(path).json()
    assert before["status"] == "running" and before["budget"]["output_tokens_pending"] == 500
    replacement = InvestigationRuntime(readers=runtime.readers, provider=MockProvider())
    assert replacement.sweep(restart=True) is None and not replacement.run_once()
    after = client.get(path).json()
    assert after["budget"]["output_tokens_unknown_reserved"] == 500
    assert after["budget"]["model_calls_sent"] == before["budget"]["model_calls_sent"] == 1
    return {"interrupted_worker_exit": exit_code, "pending_before_restart": 500}


def _late_case(runtime, client, path):
    model = runtime.provider
    with ThreadPoolExecutor() as workers:
        worker = workers.submit(runtime.run_once)
        assert model.waiting.wait(10)
        inflight = client.get(path).json()
        assert inflight["budget"]["output_tokens_pending"] == 500
        start = monotonic()
        response = workers.submit(client.post, path + "/cancel").result(timeout=2)
        gate = monotonic() - start
        assert response.status_code == 202
        frozen = response.json()
        assert frozen["phase"] == "terminal"
        assert worker.result(timeout=5)
        local = monotonic() - start
    assert client.get(path).json() == frozen
    assert frozen["budget"]["output_tokens_unknown_reserved"] == 500
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute(
            """SELECT m.call_id, m.input_tokens, m.output_tokens FROM dax_state.late_model_results m
                       JOIN dax_state.call_records c USING(call_id) WHERE c.task_id=%s""",
            (frozen["task_id"],),
        )
        ((key, used, generated),) = cur.fetchall()
    assert used > 0 and generated > 0
    assert model.aborts == [str(key)] and gate <= 2 and local <= 5
    return {
        "late_call_id": str(key),
        "observed_usage": [used, generated],
        "aborts": len(model.aborts),
        "gate_ms": round(gate * 1000, 3),
        "local_ms": round(local * 1000, 3),
    }


def _requeue(runtime, client, payload, path, as_of):
    runtime.clock.seconds = 2
    assert runtime.run_once()
    prompt = client.get(path).json()
    other, _ = create(client, dict(payload, as_of=as_of))
    assert client.post("/v1/investigations", json=payload).status_code == 429
    runtime.clock.seconds = 6
    answer = {
        "clarification_id": prompt["clarification"]["clarification_id"],
        "expected_state_version": prompt["state_version"],
        "answers": {"as_of": as_of},
    }
    response = client.post(path + "/clarifications", json=answer)
    assert response.status_code == 200 and response.json()["phase"] == "pending_requeue"
    assert client.post(path + "/clarifications", json=answer).json() == response.json()
    assert client.post(other + "/cancel").status_code == 202
    runtime.clock.seconds = 9
    assert runtime.run_once()
    timing = client.get(path).json()["timing"]
    assert timing["queue_wait_ms"] == 5000 and timing["clarification_wait_ms"] == 4000


def _exercise(case, runtime, client, payload):
    extra = {}
    as_of = None
    if case == "G222":
        runtime.capacity["queued_tasks"] = 1
        as_of = payload.pop("as_of")
    else:
        runtime.clock = SystemClock()
    runtime.provider = _model(case, runtime, client, payload)
    path, _ = create(client, payload)
    if case == "G221":
        assert client.post(path + "/cancel").status_code == 202
        assert not runtime.run_once()
    elif case == "G222":
        _requeue(runtime, client, payload, path, as_of)
    elif case == "G223":
        extra = _late_case(runtime, client, path)
    elif case == "G224":
        extra = _restart_case(runtime, client, path)
    else:
        assert runtime.run_once()
    return path, extra


def _check_calls(case, task, sent):
    models = [c for c in sent if c["kind"] == "model"]
    assert len({c["call_id"] for c in sent}) == len(sent)
    if case == "G204":
        assert [c["decision"] for c in models] == ["sql.query", "analysis.run"] * 3 + ["finish"]
    if case == "G208":
        assert [c["decision"] for c in models] == ["sql.query", "finish"]
    if case == "G213":
        assert models[0]["reason_code"] == "MODEL_INVALID_RESPONSE"
    if case in {"G214", "G215", "G220"}:
        count = 2 if case == "G214" else 3
        assert len({c["logical_operation_id"] for c in models[:count]}) == 1
        assert [c["attempt"] for c in models[:count]] == list(range(1, count + 1))
        assert models[0]["reason_code"] == "MODEL_TIMEOUT"
    if case in {"G215", "G218", "G220"}:
        assert task["budget"]["usage_reconciliation_status"] == "unknown"
        assert (
            task["budget"]["output_tokens_unknown_reserved"]
            == {"G215": 1500, "G218": 500, "G220": 1000}[case]
        )
    if case == "G217":
        assert task["budget"]["output_tokens_requested_cap"] == task["budget"]["input_tokens_estimated"] == 0
    if case == "G219":
        assert task["budget"]["usage_reconciliation_status"] == "estimate_exceeded"
        assert task["budget"]["input_tokens_known"] > task["budget"]["input_tokens_estimated"]
    if case == "G221":
        assert task["scope"] is None


def _save_observation(case, task, report, docs, sent, check, extra):
    if not os.getenv("DAX_G2_OUTPUT_DIR"):
        return
    calls = []
    for c in sent:
        row = {
            k: c[k]
            for k in (
                "call_id",
                "logical_operation_id",
                "attempt",
                "name",
                "outcome",
                "duration_ms",
                "decision",
                "decision_summary",
                "reason_code",
                "usage",
                "input",
                "output",
                "estimate",
                "cap",
                "template_id",
                "query_id",
                "analysis_id",
                "quality_call_id",
                "checked_snapshot_hash",
                "quality_version",
                "request_hash",
                "dispatch_at",
                "deadline",
            )
            if k in c
        }
        if c.get("decision") == "analysis.run":
            row["input_evidence_ids"] = c["arguments"]["query_evidence_ids"]
        elif c.get("decision") == "sql.query":
            row["dimension"] = c["arguments"]["dimension"]
        execution = c.get("execution")
        if c.get("result", {}).get("evidence_ids"):
            (key,) = c["result"]["evidence_ids"]
            env = docs[key]["envelope"]
            row.update(
                evidence_id=key,
                content_hash=env["content_hash"],
                parents=env["upstream_ids"],
                complete=env["complete"],
                version=env["source"]["version"],
            )
            if env["kind"] == "quality":
                row["checked_snapshot_hash"] = env["payload"]["checked_snapshot_hash"]
            if env["kind"] == "query":
                execution = docs[key]["private"]["details"]
        if execution:
            for field in (
                "executed_sql_hash",
                "truncated",
                "parameters_sha256",
                "dimension",
                "template_version",
                "row_count",
                "probed_row_count",
            ):
                row[field] = execution[field]
        calls.append(row)
    scope = task["scope"]
    obs = {
        "case_id": case,
        "task_id": task["task_id"],
        "report_id": report["report_id"],
        "claim_count": len(report["claims"]),
        "report_sha256": sha256(report["markdown"].encode()).hexdigest(),
        "config_hash": task["config_hash"],
        "status": task["status"],
        "reason_code": task["reason_code"],
        "budget": task["budget"],
        "timing": task["timing"],
        "clock": "controlled" if case == "G222" else "system",
        "scope": {
            k: scope[k]
            for k in (
                "domain_id",
                "scope_hash",
                "scope_version",
                "snapshot_id",
                "snapshot_hash",
                "metric_id",
                "metric_version",
                "filters",
                "dimensions",
            )
        }
        if scope
        else None,
        "public_refs": report["evidence_refs"],
        "calls": calls,
        "verified": check,
        **extra,
    }
    with (Path(os.environ["DAX_G2_OUTPUT_DIR"]) / f"{case}.json").open("x") as out:
        json.dump(obs, out, ensure_ascii=False, sort_keys=True)


@pg
@pytest.mark.parametrize("case", SCENARIOS)
def test_development_case(setup, install_control, case):  # noqa: F811
    client, runtime, readers, payload = setup
    installed = _install(case, install_control)
    if installed:
        auth, scope, _ = installed
        readers[0] = replace(readers[0], auth=auth, scopes={"north": {"snapshot_id": scope.snapshot_id}})
        payload = {k: scope.as_payload()[k] for k in SCOPE_REQUIRED | SCOPE_OPTIONAL}
        payload["question"] = "请比较两窗退款率与各组贡献"
    path, extra = _exercise(case, runtime, client, payload)
    task, report, evidence, docs, sent = _readback(runtime, client, path)
    check = _verify(case, task, report, evidence, docs, sent)
    _check_calls(case, task, sent)
    _save_observation(case, task, report, docs, sent, check, extra)
