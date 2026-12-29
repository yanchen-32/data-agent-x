"""0c929c6 的补充验收探针，显式指定本文件执行，详见 G1_08_review.md。

仅在一次性、已初始化的合成 PostgreSQL 测试环境运行。复用原 setup，
其启动清理会处理未终态任务。原有测试分母保持不变。失败用于定位差异。
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event

import pytest
from test_g1_postgres_publication import (  # noqa: F401
    CHANNEL_FIXTURE,
    FIXTURES,
    admin,
    install_control,
)
from test_http_investigations import create, setup  # noqa: F401

import dataagentx.cohort_investigation as investigation
import dataagentx.investigation_runtime as runtime_module
from dataagentx.scope import SCOPE_OPTIONAL, SCOPE_REQUIRED

pytestmark = pytest.mark.skipif(
    os.getenv("DAX_G108_TEST") != "1" or os.getenv("PGDATABASE") != "dax_g1_probe_db",
    reason="只允许一次性隔离库",
)


def observe(case, **values):
    print("\nOBS", json.dumps({"case": case, **values}, ensure_ascii=False))


def result(client, runtime, payload):
    path, _ = create(client, payload)
    assert runtime.run_once()
    task = client.get(path).json()
    report = client.get(path + "/report").json()
    assert report["terminal_status"] == task["status"]
    return path, task, report


def test_explicit_region_in_question(setup):  # noqa: F811
    client, runtime, readers, payload = setup
    readers[0] = replace(readers[0], auth=replace(readers[0].auth, default_all_regions=True))
    payload["question"] = "只看西北地区（region_northwest），两窗退款率如何变化？"
    expected = json.loads(CHANNEL_FIXTURE.read_bytes())["expected"]
    path, _, report = result(client, runtime, payload)
    refs = report["evidence_refs"]
    totals = client.get(path + "/evidence/" + refs[1]).json()["payload"]["rows"]

    def counts(rows):
        return [[r["paid_orders"], r["refunded_orders"]] for r in rows]

    def truth(label):
        return [[expected[label][w][k] for k in ("N", "U")] for w in ("baseline", "current")]

    assert counts(totals) == truth("metrics")
    payload.pop("filters")
    path, _ = create(client, payload)
    runtime.run_once()
    view = client.get(path).json()
    if view["status"] == "needs_clarification":
        return
    report = client.get(path + "/report").json()
    rows = client.get(path + "/evidence/" + report["evidence_refs"][1]).json()["payload"]["rows"]
    observe(
        "region",
        status=view["status"],
        filters=view["scope"]["filters"],
        explicit=counts(totals),
        text_only=counts(rows),
        unfiltered=truth("unfiltered_counterexample"),
    )
    assert counts(rows) == truth("metrics")


def test_cancel_before_adapter_start(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    path, _ = create(client, payload)
    registered, resume = Event(), Event()
    original_gate = runtime._gate
    quality = investigation.read_quality_summary
    observed = []

    @contextmanager
    def paused(task):
        # 控制线程交错。执行原 gate 和原 SQL，不替换其结果。
        with original_gate(task) as args:
            yield args
            calls = args[1]["calls"]
            pause = calls and calls[-1]["outcome"] == "dispatched"
        if pause and not registered.is_set():
            registered.set()
            assert resume.wait(12)

    def counted(cursor, compiled, scope):
        before = client.get(path).json()["status"]
        response = quality(cursor, compiled, scope)
        observed.append([before, cursor.statusmessage, response.complete])
        return response

    monkeypatch.setattr(runtime, "_gate", paused)
    monkeypatch.setattr(investigation, "read_quality_summary", counted)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(runtime.run_once)
        try:
            assert registered.wait(12)
            res = client.post(path + "/cancel")
            assert res.status_code == 202 and res.json()["status"] == "cancelled"
        finally:
            resume.set()
        worker.result(timeout=12)
    final = client.get(path).json()
    observe(
        "cancel",
        after=observed,
        status=final["status"],
        calls=final["budget"]["tool_calls_sent"],
        claims=len(client.get(path + "/report").json()["claims"]),
    )
    assert observed == []


def test_deadline_with_directory_unavailable(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    path, _ = create(client, payload)
    runtime.clock.seconds = 31

    def down():
        raise ConnectionError("目录不可用")

    failures = 0
    with monkeypatch.context() as m:
        m.setattr(runtime, "readers", down)
        for _ in range(2):
            try:
                runtime.sweep()
            except ConnectionError:
                failures += 1
    task = client.get(path).json()
    runtime.sweep()
    restored = client.get(path).json()
    observe(
        "directory",
        failures=failures,
        phase=task["phase"],
        before=task["reason_code"],
        after=restored["reason_code"],
    )
    assert task["reason_code"] == "QUEUE_WAIT_TIMEOUT"


def test_terminal_verification_time(setup, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    original = runtime_module.report_view

    def expensive(*args):
        # 在 append 后、终态事务实际提交前的最后一次报告验证中推进测试时钟。
        runtime.clock.seconds += 121
        return original(*args)

    monkeypatch.setattr(runtime_module, "report_view", expensive)
    _, task, _ = result(client, runtime, payload)
    observe(
        "verification",
        simulated_ms=121000,
        status=task["status"],
        recorded=task["timing"]["active_execution_ms"],
    )
    assert task["reason_code"] == "ACTIVE_DEADLINE_EXCEEDED"


def test_answer_timeline(setup):  # noqa: F811
    client, runtime, _, payload = setup
    as_of = payload.pop("as_of")
    path, _ = create(client, payload)
    runtime.run_once()
    v = client.get(path).json()
    data = {
        "clarification_id": v["clarification"]["clarification_id"],
        "expected_state_version": v["state_version"],
        "answers": {"as_of": as_of},
    }
    assert client.post(path + "/clarifications", json=data).status_code == 200
    runtime.run_once()
    timeline = []
    for line in client.get(path + "/events").text.splitlines():
        if line.startswith("data: "):
            event = json.loads(line[6:])
            pair = (event["status"], event["phase"])
            if not timeline or timeline[-1] != pair:
                timeline.append(pair)
    observe("requeue", states=timeline)
    assert ("validating", "executing") not in timeline[
        timeline.index(("needs_clarification", "pending_requeue")) + 1 :
    ]


def for_scope(readers, auth, scope):
    readers[0] = replace(readers[0], auth=auth, scopes={"north": {"snapshot_id": scope.snapshot_id}})
    return {
        "question": "请比较两窗退款率与各组贡献",
        **{k: scope.as_payload()[k] for k in SCOPE_REQUIRED | SCOPE_OPTIONAL},
    }


@pytest.mark.parametrize("n", [46, 47])
def test_shared_group_limit(setup, install_control, n):  # noqa: F811
    client, runtime, readers, _ = setup

    def shared(data):
        data["dimensions"]["channels"] = [{"channel_id": f"ch_{i}", "label": None} for i in range(n)]
        data["orders"], data["refunds"] = [], []
        for w in ("baseline", "current"):
            at = data["context"]["windows"][w]["start"]
            for i in range(n):
                oid = f"ord_{w}_{i}"
                data["orders"].append(
                    {
                        "order_id": oid,
                        "source_row_id": oid,
                        "paid_at": at,
                        "channel_id": f"ch_{i}",
                        "region_id": "region_northwest",
                        "product_id": "product_book",
                        "is_payment_valid": True,
                    }
                )
                if i == 0 and w == "current":
                    data["refunds"].append(
                        {
                            "order_id": oid,
                            "refund_at": at,
                            "refund_id": "ref_0",
                            "source_row_id": "refund_0",
                            "status": "success",
                        }
                    )

    auth, scope, _ = install_control(
        CHANNEL_FIXTURE, context_changes={"dimensions": ["channel"]}, input_change=shared
    )
    _, task, report = result(client, runtime, for_scope(readers, auth, scope))
    observe(
        "groups",
        groups=n,
        status=task["status"],
        reason=task["reason_code"],
        claims=len(report["claims"]),
        calls=task["budget"]["tool_calls_sent"],
        refs=len(report["evidence_refs"]),
    )
    # 允许改进后的实现明确报告容量不足，不能将通用执行故障当成正常结果。
    assert task["status"] == "completed" or (
        n == 47 and task["status"] == "insufficient_evidence" and task["reason_code"]
    )


def test_unknown_scale_and_residual(setup, install_control):  # noqa: F811
    client, runtime, readers, _ = setup
    auth, scope, _ = install_control(
        FIXTURES / "09_unknown_category_preserved.json", context_changes={"dimensions": ["category"]}
    )
    path, task, report = result(client, runtime, for_scope(readers, auth, scope))
    assert task["status"] == "completed"
    rows = client.get(path + "/evidence/" + report["evidence_refs"][2]).json()["payload"]["rows"]
    unknown = [
        [row["paid_orders"], row["refunded_orders"]] for row in rows if row["group_id"] == "__unknown__"
    ]
    md = report["markdown"]
    observe(
        "unknown",
        rows=unknown,
        mention=[line for line in md.splitlines() if "__unknown__" in line],
        residual="残差" in md,
    )
    # 固定模板缺项检查，仅作展示诊断。若渲染模板改版，需人工重新核对语义。
    assert "残差" in md
