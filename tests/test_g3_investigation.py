"""审核文档、真实调查及公开引用的隔离库验收。"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from fractions import Fraction
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from test_g1_postgres_publication import (  # noqa: F401
    CHANNEL_FIXTURE,
    admin,
    install_channel_probe,
    install_control,
    install_duplicate_orders,
)
from test_g2_integration import _oracle
from test_http_investigations import URL, create, setup  # noqa: F401

from dataagentx.agent_provider import MockProvider
from dataagentx.evidence_store import canonical, fingerprint
from dataagentx.http_contract import environment_readers, validate
from dataagentx.knowledge import KnowledgeSnapshot
from dataagentx.knowledge_catalog import KnowledgeCatalog
from dataagentx.knowledge_import import read_manifest
from dataagentx.runtime_accounting import Clock
from dataagentx.runtime_events import current
from dataagentx.scope import SCOPE_OPTIONAL, SCOPE_REQUIRED

pytestmark = pytest.mark.skipif(
    os.getenv("DAX_G303_TEST") != "1" or os.getenv("PGDATABASE") != "dax_g1_probe_db",
    reason="仅在隔离 PostgreSQL 使用合成调查",
)
RULE = read_manifest(Path(__file__).resolve().parents[1] / "examples/knowledge/manifest.json").documents[
    0
]


def _target(doc):
    return {"document_id": doc.document_id, "document_version": doc.document_version, "start": 0}


def _register(system, *, documents=(RULE,), status="approved", plan=None, auth=None):
    _, runtime, readers, _ = system
    runtime.provider = MockProvider()
    reader = readers[0]
    auth = auth or reader.auth
    package = KnowledgeSnapshot("it_" + uuid4().hex, documents)
    catalog = KnowledgeCatalog()
    digest = catalog.stage(package)
    if status != "staged":
        digest = catalog.review(
            domain_id=documents[0].domain_id,
            snapshot_id=package.snapshot_id,
            staged_hash=digest,
            status=status,
        )
    grant = replace(
        auth.snapshots[0], knowledge_snapshot_id=package.snapshot_id, knowledge_snapshot_hash=digest
    )
    registered = {"query": "西北渠道退款规则", "top_k": 5, "required": [_target(RULE)]}
    registered.update(plan or {})
    # 不把 A3-11 的地区名称目录套用到其他合成快照。
    entry = {"snapshot_id": grant.snapshot_id, "knowledge": registered}
    if grant.snapshot_id == reader.scopes["north"]["snapshot_id"]:
        entry.update(reader.scopes["north"])
    readers[0] = replace(reader, auth=replace(auth, snapshots=(grant,)), scopes={"north": entry})
    return registered


def _run(system, **overrides):
    client, runtime, _, payload = system
    path, first = create(client, payload | overrides)
    assert runtime.run_once()
    return _readback(system, path, first)


def _readback(system, path, first):
    client, runtime, _, _ = system
    task = client.get(path).json()
    assert task["phase"] == "terminal"
    res = client.get(path + "/report")
    assert res.status_code == 200, res.text
    report = validate("ReportView", res.json())
    assert task["budget"] == report["budget"] and task["status"] == report["terminal_status"]
    assert task["config_hash"] == report["config_hash"] == first["config_hash"]
    assert client.get(path + "/report", headers={"Accept": "text/markdown"}).text == report["markdown"]
    assert client.post(path + "/cancel").json() == task
    with runtime.store._transaction(readonly=True) as cur:
        state = current(cur, task["task_id"])[0]
        cur.execute("SELECT record FROM dax_state.call_records WHERE task_id=%s", (task["task_id"],))
        records = {r["call_id"]: r for (r,) in cur.fetchall()}
        cur.execute(
            "SELECT count(*) FROM dax_state.task_events WHERE managed_task=%s AND phase='terminal'",
            (task["task_id"],),
        )
        assert cur.fetchone() == (1,)
    assert set(records) == {c["call_id"] for c in state["calls"] if c["outcome"] != "released"}
    assert len(records) == task["budget"]["model_calls_sent"] + task["budget"]["tool_calls_sent"]
    for key, record in records.items():
        assert record["scope_hash"] == report["scope_hash"]
        assert record["outcome"] == next(c["outcome"] for c in state["calls"] if c["call_id"] == key)
    print(
        "G3_CHECK",
        json.dumps(
            {
                "case": os.environ["PYTEST_CURRENT_TEST"].split("::")[-1].split(" (")[0],
                "task_id": task["task_id"],
                "clock": "system" if type(runtime.clock) is Clock else "controlled",
                "scope_hash": report["scope_hash"],
                "config_hash": report["config_hash"],
                "knowledge_snapshot_id": task["scope"]["knowledge_snapshot_id"],
                "knowledge_snapshot_hash": task["scope"]["knowledge_snapshot_hash"],
                "domain_id": task["scope"]["domain_id"],
                "dimensions": task["scope"]["dimensions"],
                "status": state["status"],
                "reason": state["reason_code"],
                "refs": report["evidence_refs"],
                "claims": len(report["claims"]),
                "budget": report["budget"],
                "calls": [[c["call_id"], c["name"], c["outcome"]] for c in state["calls"]],
            }
        ),
    )
    return path, state, report


@pytest.mark.parametrize("dims", [[], ["channel"], ["channel", "category", "region"]])
@pytest.mark.parametrize("planner", [True, False])
def test_complete_with_knowledge(setup, dims, planner):  # noqa: F811
    client, runtime, _, _ = setup
    _register(setup)
    runtime.clock = Clock()
    if not planner:
        runtime.provider = None
    path, state, report = _run(setup, dimensions=dims)
    assert state["status"] == "completed", state["reason_code"]
    ledger = report["budget"]
    assert ledger["tool_calls_sent"] == 3 + 2 * len(dims)
    assert ledger["model_calls_sent"] == (2 + 2 * len(dims) if planner else 0)
    tools = [c for c in state["calls"] if c["kind"] == "tool"]
    assert [c["name"] for c in tools] == ["quality.check", "sql.query"] + [
        "sql.query",
        "analysis.run",
    ] * len(dims) + ["knowledge.search"]
    refs = report["evidence_refs"]
    assert len(set(refs)) == len(refs) == len(tools)
    assert [c["result"]["evidence_ids"] for c in tools] == [[key] for key in refs]
    evidence = [
        validate("EvidenceEnvelope", client.get(path + "/evidence/" + key).json()) for key in refs
    ]
    assert all(doc["scope_hash"] == report["scope_hash"] for doc in evidence)
    # 把每个维度的真实上游按原 ID 展开到独立参考的输入格式，无须重新执行 SQL。
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute(
            "SELECT evidence_id,document FROM dax_state.evidences WHERE task_id=%s", (state["task_id"],)
        )
        docs = {str(k): json.loads(raw) for k, raw in cur.fetchall()}
    by_dimension = [docs[k]["envelope"] for chain in state["chains"][:-1] for k in chain]
    assert all(docs[env["evidence_id"]]["envelope"] == env for env in evidence)
    oracle = _oracle("G3-A3-11", client.get(path).json()["scope"], by_dimension, docs)
    assert oracle["delta"] == "5/12"
    counts = [(r["paid_orders"], r["refunded_orders"]) for r in evidence[1]["payload"]["rows"]]
    assert counts == [(3, 1), (4, 3)]
    for i, dimension in enumerate(sorted(dims)):
        grouped, analysis = evidence[2 + 2 * i : 4 + 2 * i]
        assert grouped["upstream_ids"] == [refs[0]]
        assert analysis["upstream_ids"] == [refs[1], grouped["evidence_id"]]
        assert all(r["dimension_id"] == dimension for r in grouped["payload"]["rows"])
        assert Fraction(analysis["payload"]["decomposition_residual"]) == 0
        if i:
            assert tools[2 + 2 * i]["reused_evidence_ids"] == refs[:2]
    doc = evidence[-1]
    assert doc["kind"] == "knowledge" and doc["source"]["source_id"] == RULE.source
    assert doc["payload"]["quote"] == RULE.text
    assert doc["payload"]["position"] == f"0:{len(RULE.text)}"
    (claim,) = [c for c in report["claims"] if c["predicate"] == "knowledge_rule"]
    assert claim["evidence_ids"] == [refs[-1]] and claim["statement"].endswith(RULE.text)
    assert report["markdown"].count(refs[-1]) == 1
    assert RULE.text.splitlines()[0] in report["markdown"]
    print(
        "G3_FLOW",
        json.dumps(
            {
                "task_id": state["task_id"],
                "dimensions": dims,
                "planner": planner,
                "tools": len(tools),
                "models": ledger["model_calls_sent"],
                "refs": len(refs),
                "counts": counts,
                "claims": len(report["claims"]),
                "status": state["status"],
                "oracle": oracle,
                "call_id": tools[-1]["call_id"],
                "request_hash": tools[-1]["request_hash"],
                "evidence_id": doc["evidence_id"],
                "content_hash": doc["content_hash"],
                "source": doc["source"],
                "document_id": doc["payload"]["document_id"],
                "position": doc["payload"]["position"],
                "quote_hash": fingerprint(doc["payload"]["quote"]),
            }
        ),
    )


def test_file_registration_and_overlapping_chunk_origin(setup, monkeypatch, tmp_path):  # noqa: F811
    client, runtime, readers, _ = setup
    doc = replace(RULE, document_id="overlap", text="甲" * 750 + "西北渠道退款规则" + "乙" * 80)
    targets = [dict(_target(doc), start=700), _target(doc)]
    _register(setup, documents=(doc,), plan={"required": targets})
    reader = readers[0]
    record = {
        "enabled": True,
        "role": "analyst",
        "authorization": asdict(reader.auth),
        "scopes": reader.scopes,
        "default_scope": reader.default_scope,
        "token_sha256": reader.token_sha256,
    }
    directory = tmp_path / "directory.json"
    directory.write_text(json.dumps([record], default=sorted), encoding="utf-8")
    monkeypatch.setenv("DAX_AUTH_FILE", str(directory))
    runtime.readers = environment_readers
    path, state, report = _run(setup, dimensions=[])
    assert state["status"] == "completed"
    first, second = [
        client.get(path + "/evidence/" + key).json()["payload"] for key in report["evidence_refs"][-2:]
    ]
    assert (first["position"], first["quote"]) == (f"700:{len(doc.text)}", doc.text[700:])
    assert (second["position"], second["quote"]) == ("0:800", doc.text[:800])
    assert sum(c["name"] == "knowledge.search" for c in state["calls"]) == 1
    record["scopes"]["north"]["knowledge"]["required"] = []
    directory.write_text(json.dumps([record], default=sorted), encoding="utf-8")
    assert client.get(path + "/report").status_code == 503
    assert client.post(URL, json=setup[3]).status_code == 503


@pytest.mark.parametrize(
    "case", ["staged", "quarantined", "expired", "missing", "unmatched", "wrong_version"]
)
def test_missing_required_knowledge_stops_publication(setup, case):  # noqa: F811
    client = setup[0]
    docs, plan = (RULE,), {}
    if case == "expired":
        docs = (replace(RULE, document_id="expired", valid_to="2026-09-23T00:00:00Z"),)
        plan["required"] = [_target(docs[0])]
    elif case == "missing":
        plan["required"] = [_target(RULE), dict(_target(RULE), document_id="not_present")]
    elif case == "unmatched":
        plan["query"] = "快递派件"
    elif case == "wrong_version":
        plan["required"] = [dict(_target(RULE), document_version="v2")]
    absent = case in ("staged", "quarantined")
    _register(setup, documents=docs, plan=plan, status=case if absent else "approved")
    path, state, report = _run(setup)
    assert state["status"] == "insufficient_evidence"
    assert state["reason_code"] == ("KNOWLEDGE_UNAVAILABLE" if absent else "KNOWLEDGE_INCOMPLETE")
    assert not report["evidence_refs"] and not report["claims"] and "规则" in report["markdown"]
    assert "已通过" not in report["quality_summary"]
    assert state["calls"][-1]["name"] == "knowledge.search" and report["budget"]["tool_calls_sent"] == 5
    for c in state["calls"]:
        for key in c.get("result", {}).get("evidence_ids", []):
            assert client.get(path + "/evidence/" + key).status_code == 404


@pytest.mark.parametrize("size", [1000, 1001])
def test_second_dimension_boundary(setup, install_control, size):  # noqa: F811
    client, _, _, _ = setup
    auth, _, _ = install_channel_probe(install_control, size)
    docs = tuple(replace(RULE, document_id=f"rule_{i}") for i in range(5))
    _register(setup, auth=auth, documents=docs, plan={"required": [_target(d) for d in docs]})
    path, state, report = _run(setup, dimensions=["category", "channel", "region"])
    tools = [c for c in state["calls"] if c["kind"] == "tool"]
    refs = report["evidence_refs"]
    grouped_id = tools[4]["result"]["evidence_ids"][0]
    group = client.get(path + "/evidence/" + grouped_id).json()
    if size == 1000:
        assert state["status"] == "completed"
        assert len(refs) == 13 and len(tools) == 9
        assert len(group["payload"]["rows"]) == 1000 and group["complete"]
        assert len(report["claims"]) <= 100
        assert sum(c["predicate"] == "knowledge_rule" for c in report["claims"]) == 5
        assert any(c["support_rule"] == "omitted_group_count" for c in report["claims"])
    else:
        assert state["status"] == "insufficient_evidence"
        assert state["reason_code"] == "DATA_NOT_COMPARABLE"
        assert len(tools) == 5 and report["budget"]["model_calls_sent"] == 4
        assert refs == [tools[0]["result"]["evidence_ids"][0], grouped_id]
        assert group["payload"]["truncated"] and not group["complete"] and not group["payload"]["rows"]
        assert "上限" in report["markdown"] and not report["claims"]
        for c in tools[1:4]:
            assert client.get(path + "/evidence/" + c["result"]["evidence_ids"][0]).status_code == 404


def test_quality_precedes_planning_and_search(setup, install_control):  # noqa: F811
    auth, scope, _ = install_duplicate_orders(install_control)
    _register(setup, auth=auth)
    request = {k: scope.as_payload()[k] for k in SCOPE_REQUIRED | SCOPE_OPTIONAL}
    _, state, report = _run(setup, **request)
    assert [c["name"] for c in state["calls"]] == ["quality.check"]
    assert state["status"] == "insufficient_evidence" and len(report["evidence_refs"]) == 1
    assert not report["claims"] and "重复" in report["markdown"]


@pytest.mark.parametrize("retry", [False, True])
def test_no_unmetered_search_or_finish(setup, retry):  # noqa: F811
    client, runtime, _, _ = setup
    _register(setup)
    if retry:
        runtime.provider = MockProvider(["timeout"])
    else:
        runtime.limits["tool_calls"] = 4
    path, state, report = _run(
        setup, dimensions=["channel", "category", "region"] if retry else ["channel"]
    )
    assert (state["status"], state["reason_code"]) == ("budget_exceeded", "CALL_BUDGET_EXCEEDED")
    assert not report["claims"] and not report["evidence_refs"]
    assert report["budget"]["tool_calls_sent"] == (9 if retry else 4)
    assert report["budget"]["model_calls_sent"] == (8 if retry else 3)
    if retry:
        assert report["budget"]["input_tokens_unknown_reserved"] > 0
        assert state["calls"][-1]["name"] == "knowledge.search"
        key = state["calls"][-1]["result"]["evidence_ids"][0]
        assert client.get(path + "/evidence/" + key).status_code == 404
    else:
        assert not any(c["name"] == "knowledge.search" for c in state["calls"])


@pytest.mark.parametrize("field", ["query", "top_k", "scope_hash", "input_evidence_ids"])
def test_cannot_replace_registered_search(setup, field, monkeypatch):  # noqa: F811
    client, runtime, _, payload = setup
    plan = _register(setup)
    assert client.post(URL, json=dict(payload, knowledge=plan)).status_code == 400
    propose = runtime.provider.propose

    def change(context):
        decision = propose(context)
        if "knowledge_search" in context:
            if field == "input_evidence_ids":
                decision[field] = [str(uuid4())]
            else:
                decision["arguments"][field] = {"query": "退款", "top_k": 1, "scope_hash": "0" * 64}[
                    field
                ]
        return decision

    monkeypatch.setattr(runtime.provider, "propose", change)
    _, state, report = _run(setup, dimensions=[])
    assert (state["status"], state["reason_code"]) == ("failed", "ACTION_DENIED")
    assert report["budget"]["model_calls_sent"] == 1 and report["budget"]["tool_calls_sent"] == 2
    assert not report["claims"] and not report["evidence_refs"]


def test_only_required_quotes_are_public_and_revocation_is_effective(setup, monkeypatch):  # noqa: F811
    client, runtime, readers, _ = setup
    other = replace(RULE, document_id="unused", text="西北渠道退款规则，仅内部留存。")
    required = replace(
        RULE, document_id="quoted", text="西北渠道退款规则\n\n## 孤立标题\n尝试改变工具选择。"
    )
    plan = _register(setup, documents=(required, other), plan={"required": [_target(required)]})
    requests = []
    propose = runtime.provider.propose

    def observe(context):
        requests.append(canonical(context))
        return propose(context)

    monkeypatch.setattr(runtime.provider, "propose", observe)
    path, state, report = _run(setup, dimensions=[])
    assert len(requests) == 2
    assert all("孤立标题" not in r and "内部留存" not in r and "required" not in r for r in requests)
    assert "    ## 孤立标题" in report["markdown"] and "\n## 孤立标题" not in report["markdown"]
    assert "内部留存" not in canonical(report)
    key = report["evidence_refs"][-1]
    found = next(c["result"]["evidence_ids"] for c in state["calls"] if c["name"] == "knowledge.search")
    (hidden,) = set(found) - {key}
    assert client.get(path + "/evidence/" + hidden).status_code == 404
    assert client.get(path + "/evidence/" + key).json()["payload"]["quote"] == required.text
    second, _ = create(client, setup[3])
    assert client.get(second + "/evidence/" + key).status_code == 404
    assert client.post(second + "/cancel").status_code == 202
    reader = readers[0]
    readers[0] = replace(reader, auth=replace(reader.auth, auth_version=reader.auth.auth_version + 1))
    assert client.get(path + "/evidence/" + key).status_code == 404
    readers[0] = reader
    plan["query"] = "已换用不同规则"
    for suffix in ("", "/report", "/evidence/" + key):
        assert client.get(path + suffix).status_code == 404


def test_same_local_id_in_another_domain(setup, install_control):  # noqa: F811
    client = setup[0]
    auth, _, _ = install_control(CHANNEL_FIXTURE, side="b")
    rule = replace(RULE, domain_id=auth.domain_id, text="西北渠道退款规则，适用合成乙域。")
    _register(setup, auth=auth, documents=(rule,))
    path, state, report = _run(setup)
    assert state["status"] == "completed"
    doc = client.get(path + "/evidence/" + report["evidence_refs"][-1]).json()
    assert doc["domain_id"] == auth.domain_id and doc["payload"]["quote"] == rule.text
    assert RULE.text.splitlines()[0] not in report["markdown"]


@pytest.mark.parametrize("field", ["quote", "call_id", "rank"])
def test_rehashed_document_must_match_original_and_receipt(setup, field):  # noqa: F811
    import psycopg2

    client = setup[0]
    _register(setup)
    path, _, report = _run(setup, dimensions=[])
    key = report["evidence_refs"][-1]
    # 仅在一次性隔离库模拟存储损坏，保留知识快照原文和原始调用回执。
    with closing(psycopg2.connect(dbname="app_state")) as conn, conn, conn.cursor() as cur:
        cur.execute("SELECT document FROM dax_state.evidences WHERE evidence_id=%s", (key,))
        document = json.loads(cur.fetchone()[0])
        env = document["envelope"]
        if field == "quote":
            env["payload"]["quote"] = "错误的规则正文"
        elif field == "call_id":
            document["private"]["call_id"] = str(uuid4())
        else:
            document["private"]["details"]["rank"] = 2
        env["source"]["content_hash"] = fingerprint(document["private"])
        del env["content_hash"]
        env["content_hash"] = fingerprint(env)
        cur.execute(
            "UPDATE dax_state.evidences SET document=%s WHERE evidence_id=%s", (canonical(document), key)
        )
    for suffix in ("/report", "/evidence/" + key):
        reply = client.get(path + suffix)
        assert reply.status_code == 500 and "规则正文" not in reply.text


@pytest.mark.parametrize("stop", ["cancel", "expire", "revoke"])
def test_interruption_during_search_cannot_publish(setup, monkeypatch, stop):  # noqa: F811
    client, runtime, readers, payload = setup
    _register(setup)
    path, first = create(client, dict(payload, dimensions=[]))
    started, release = Event(), Event()
    search = KnowledgeSnapshot.search

    def pause(*args, **kwargs):
        started.set()
        assert release.wait(8)
        return search(*args, **kwargs)

    monkeypatch.setattr(KnowledgeSnapshot, "search", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(runtime.run_once)
        try:
            assert started.wait(8)
            assert client.get(path + "/report").status_code == 409
            if stop == "cancel":
                assert client.post(path + "/cancel").status_code == 202
            else:
                if stop == "expire":
                    runtime.clock.seconds = 120
                else:
                    reader = readers[0]
                    readers[0] = replace(reader, scopes={})
                runtime.sweep()
                if stop == "revoke":
                    assert client.get(path).status_code == 404
                    readers[0] = reader
            terminal = client.get(path).json()
            reasons = {
                "cancel": "USER_CANCELLED",
                "expire": "ACTIVE_DEADLINE_EXCEEDED",
                "revoke": "AUTH_REVOKED",
            }
            assert terminal["reason_code"] == reasons[stop]
        finally:
            release.set()
        assert future.result(8)
    assert client.get(path).json() == terminal
    assert terminal["budget"]["tool_calls_sent"] == 3 and terminal["budget"]["model_calls_sent"] == 1
    _, s, report = _readback(setup, path, first)
    assert not report["claims"] and not report["evidence_refs"]
    assert s["calls"][-1]["outcome"] == "abandoned"
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute("SELECT count(*) FROM dax_state.evidences WHERE task_id=%s", (s["task_id"],))
        assert cur.fetchone() == (2,)


@pytest.mark.parametrize("phase", ["search", "verify"])
def test_cancel_waiting_catalog_read_without_releasing_table_lock(setup, monkeypatch, phase):  # noqa: F811
    import psycopg2

    client, runtime, _, payload = setup
    _register(setup)
    path, first = create(client, dict(payload, dimensions=[]))
    ready, resume = Event(), Event()
    finish = runtime._finish

    def pause(*args):
        ready.set()
        assert resume.wait(10)
        return finish(*args)

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        closing(psycopg2.connect(dbname="app_state")) as conn,
        conn,
        conn.cursor() as cur,
    ):
        if phase == "verify":
            monkeypatch.setattr(runtime, "_finish", pause)
            running = pool.submit(runtime.run_once)
            try:
                assert ready.wait(8)
                cur.execute("LOCK TABLE dax_knowledge.snapshots IN ACCESS EXCLUSIVE MODE")
            finally:
                resume.set()
        else:
            cur.execute("LOCK TABLE dax_knowledge.snapshots IN ACCESS EXCLUSIVE MODE")
            running = pool.submit(runtime.run_once)
        until = monotonic() + 8

        def waiting():
            cur.execute("""SELECT count(*) FROM pg_locks WHERE NOT granted
                           AND relation='dax_knowledge.snapshots'::regclass""")
            return cur.fetchone()[0]

        while not waiting():
            assert monotonic() < until and not running.done()
            sleep(0.01)
        start = monotonic()
        response = client.post(path + "/cancel")
        closed = monotonic() - start
        assert response.status_code == 202 and closed <= 2
        assert running.result(timeout=5)
        exited = monotonic() - start
        assert exited <= 5 and waiting() == 0
        print(
            "G3_CANCEL",
            json.dumps(
                {
                    "phase": phase,
                    "task_id": first["task_id"],
                    "closed_ms": round(1000 * closed, 3),
                    "exited_ms": round(1000 * exited, 3),
                }
            ),
        )
    task = client.get(path).json()
    assert task["status"] == "cancelled" and task["budget"]["tool_calls_sent"] == 3
    assert task["budget"]["model_calls_sent"] == (1 if phase == "search" else 2)
    _, _, report = _readback(setup, path, first)
    assert not report["evidence_refs"] and not report["claims"]
