"""证据存储的规范化、真实双库隔离及损坏数据拒绝。"""

from contextlib import closing
from dataclasses import replace
from fractions import Fraction
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from dataagentx.cohort_investigation import investigate_dimension, investigate_totals
from dataagentx.contribution import decompose_rate_change
from dataagentx.evidence_resolver import EvidenceResolver
from dataagentx.evidence_store import EvidenceError, EvidenceStore, canonical, decimal_text, fingerprint
from dataagentx.scope import BoundaryError
from test_g1_postgres_publication import (
    CHANNEL_FIXTURE, FIXTURES, admin, dimension_request, install_control, request_for,
)


def test_canonical_hash():
    assert canonical({"z": "中文", "a": [2, 1]}) == '{"a":[2,1],"z":"中文"}'
    assert fingerprint({"b": 1, "a": 2}) == fingerprint({"a": 2, "b": 1})
    assert fingerprint([1, 2]) != fingerprint([2, 1])
    with pytest.raises(ValueError):
        canonical({"n": float("nan")})


@pytest.mark.parametrize("value,expected", [
    (Fraction(1, 3), "0." + "3" * 50), (Fraction(-1, 8), "-0.125"),
    (Fraction(0), "0"), (Fraction(10), "10"), (Fraction(2, 3), "0." + "6" * 49 + "7"),
])
def test_decimal_projection(value, expected):
    assert decimal_text(value) == expected


requires_state = pytest.mark.skipif(os.getenv("DAX_G106_TEST") != "1", reason="需要隔离 app_state")


@pytest.fixture
def state_db():
    import psycopg2

    with closing(psycopg2.connect(dbname="app_state", connect_timeout=5)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_user")
            assert cur.fetchone() == ("app_state", "dax_g1_admin")
        yield conn


@pytest.fixture
def saved(state_db, install_control):
    auth, scope, _ = install_control(CHANNEL_FIXTURE, context_changes={"dimensions": ["channel"]})
    result = investigate_dimension(dimension_request(scope, "channel"), scope=scope, authorization=auth)
    binding = dict(task_id=uuid4(), scope=scope, authorization=auth)
    ids = EvidenceStore().save(result, **binding)
    try:
        yield ids, binding, result
    finally:
        with state_db, state_db.cursor() as cur:
            for table in ("evidences", "evidence_scopes"):
                cur.execute(f"DELETE FROM dax_state.{table} WHERE task_id=%s", (str(binding["task_id"]),))


@requires_state
def test_real_chain_and_exact_readback(saved):
    ids, binding, result = saved
    store = EvidenceStore()
    assert len(set(ids)) == 4 and all(isinstance(key, UUID) for key in ids)
    docs = [store.read(key, **binding) for key in ids]
    for key, doc in zip(ids, docs, strict=True):
        assert EvidenceStore().read(key, **binding) == doc
        env = doc["envelope"]
        assert env["source"]["content_hash"] == fingerprint(doc["private"])
        assert env["content_hash"] == fingerprint({k: v for k, v in env.items() if k != "content_hash"})
    quality, total, groups, analysis = [d["envelope"] for d in docs]
    assert quality["upstream_ids"] == []
    assert total["upstream_ids"] == groups["upstream_ids"] == [str(ids[0])]
    assert analysis["upstream_ids"] == [str(ids[1]), str(ids[2])]
    assert total["payload"]["rows"][0]["rate"] == "0." + "3" * 50
    for doc, original, rows in zip(docs[1:3], result.query_evidence, (
        (result.comparison.baseline, result.comparison.current), result.dimension_rows,
    ), strict=True):
        assert canonical(doc["private"]["details"]) == canonical(original.as_record())
        for stored, row in zip(doc["envelope"]["payload"]["rows"], rows, strict=True):
            assert Fraction(stored["refunded_orders"], stored["paid_orders"]) == row.candidate_rate
    terms = {g.group_id: g for g in decompose_rate_change(result).groups}
    for item, pair in zip(analysis["payload"]["results"], docs[3]["private"]["details"]["fractions"], strict=True):
        term = getattr(terms[item["group_id"]], item["contribution_type"])
        assert Fraction(*pair) == term and item["value"] == decimal_text(term)
    assert analysis["payload"]["decomposition_residual"] == "0"
    if os.getenv("DAX_EVIDENCE_SAMPLE"):
        Path(os.environ["DAX_EVIDENCE_SAMPLE"]).write_text(canonical([d["envelope"] for d in docs]))


@requires_state
def test_identity_and_scope_rechecked(saved, install_control):
    ids, binding, result = saved
    store = EvidenceStore()
    with pytest.raises(EvidenceError):
        store.read(ids[-1], **(binding | dict(task_id=uuid4())))
    with pytest.raises(BoundaryError):
        store.read(ids[-1], **(binding | dict(authorization=replace(binding["authorization"], auth_version=2))))
    auth, scope, _ = install_control(FIXTURES / "08_category_entry_exit.json", context_changes={"dimensions": ["category"]})
    other = binding | dict(scope=scope, authorization=auth)
    with pytest.raises(EvidenceError, match="任务范围"):
        store.read(ids[1], **other)
    with pytest.raises(EvidenceError, match="Scope"):
        store.save(result, **other)
    with pytest.raises(EvidenceError):
        store.save(replace(result, outcome="insufficient_evidence", comparison=None), **binding)


@pytest.mark.parametrize("fault,reason", [
    ("missing", "缺失"), ("payload", "哈希"), ("metadata", "哈希"),
    ("cycle", "循环"), ("scope", "Scope"), ("rehash", "哈希"),
])
@requires_state
def test_read_rejects_broken_parent(saved, state_db, fault, reason):
    ids, binding, _ = saved
    key = str(ids[1])
    with state_db, state_db.cursor() as cur:
        cur.execute("SELECT document FROM dax_state.evidences WHERE evidence_id=%s", (key,))
        doc = json.loads(cur.fetchone()[0])
        env = doc["envelope"]
        if fault == "missing":
            cur.execute("DELETE FROM dax_state.evidences WHERE evidence_id=%s", (key,))
        else:
            if fault == "cycle":
                env["upstream_ids"] = [str(ids[-1])]
            elif fault == "scope":
                env["scope_hash"] = "0" * 64
            elif fault == "metadata":
                doc["private"]["details"]["elapsed_ms"] = 99999
            else:
                env["payload"]["rows"][0]["paid_orders"] += 1
                if fault == "rehash":
                    del env["content_hash"]
                    env["content_hash"] = fingerprint(env)
            cur.execute("UPDATE dax_state.evidences SET document=%s WHERE evidence_id=%s", (canonical(doc), key))
    with pytest.raises(EvidenceError, match=reason):
        EvidenceStore().read(ids[-1], **binding)


@requires_state
def test_totals_only_and_cross_scope_edge(saved, state_db, install_control):
    ids, binding, _ = saved
    auth, scope, _ = install_control(FIXTURES / "08_category_entry_exit.json")
    result = investigate_totals(request_for(scope), scope=scope, authorization=auth)
    args = dict(task_id=uuid4(), scope=scope, authorization=auth)
    store = EvidenceStore()
    with pytest.raises(EvidenceError, match="任务范围"):
        store.save(result, **(args | dict(task_id=binding["task_id"])))
    quality, query = store.save(result, **args)
    try:
        assert store.read(query, **args)["envelope"]["upstream_ids"] == [str(quality)]
        with state_db, state_db.cursor() as cur:
            key = str(ids[1])
            cur.execute("SELECT document FROM dax_state.evidences WHERE evidence_id=%s", (key,))
            doc = json.loads(cur.fetchone()[0])
            doc["envelope"]["upstream_ids"] = [str(quality)]
            cur.execute("UPDATE dax_state.evidences SET document=%s WHERE evidence_id=%s", (canonical(doc), key))
        with pytest.raises(EvidenceError, match="缺失"):
            store.read(ids[-1], **binding)
    finally:
        with state_db, state_db.cursor() as cur:
            for table in ("evidences", "evidence_scopes"):
                cur.execute(f"DELETE FROM dax_state.{table} WHERE task_id=%s", (str(args["task_id"]),))


@requires_state
def test_role_separation(state_db):
    import psycopg2

    for role, db in (("dax_runtime_a", "app_state"), ("dax_runtime_b", "app_state"),
                     ("dax_evidence", "dax_g1_probe_db")):
        with state_db, state_db.cursor() as cur:
            cur.execute("SELECT has_database_privilege(%s,%s,'CONNECT')", (role, db))
            assert cur.fetchone() == (False,)
        with pytest.raises(psycopg2.OperationalError):
            psycopg2.connect(user=role, dbname=db, connect_timeout=5)
    with closing(psycopg2.connect(dbname="app_state", user="dax_evidence")) as conn:
        with pytest.raises(psycopg2.errors.InsufficientPrivilege), conn, conn.cursor() as cur:
            cur.execute("UPDATE dax_state.evidences SET document='' WHERE false")


@requires_state
def test_failed_chain_insert_rolls_back(saved, state_db, monkeypatch):
    import psycopg2

    ids, binding, result = saved
    task = uuid4()
    # 首条质量证据先写入，随后让总体查询 ID 与既有记录冲突。
    issued = iter((uuid4(), uuid4(), ids[1], uuid4(), uuid4(), uuid4(), uuid4()))
    monkeypatch.setattr("dataagentx.evidence_store.uuid4", lambda: next(issued))
    with pytest.raises(psycopg2.errors.UniqueViolation):
        EvidenceStore().save(result, **(binding | dict(task_id=task)))
    with state_db, state_db.cursor() as cur:
        for table in ("evidences", "evidence_scopes"):
            cur.execute(f"SELECT count(*) FROM dax_state.{table} WHERE task_id=%s", (str(task),))
            assert cur.fetchone() == (0,)


def test_archived_envelopes():
    sample = Path(__file__).resolve().parents[1] / "reference/regression_checks/G1_06a_envelopes.json"
    rows = json.loads(sample.read_bytes())
    assert [r["kind"] for r in rows] == ["quality", "query", "query", "analysis"]
    assert len({r["evidence_id"] for r in rows}) == 4
    assert len({(r["task_id"], r["scope_version"], r["scope_hash"], r["domain_id"]) for r in rows}) == 1
    for row in rows:
        assert row["content_hash"] == fingerprint({k: v for k, v in row.items() if k != "content_hash"})
    assert rows[1]["upstream_ids"] == rows[2]["upstream_ids"] == [rows[0]["evidence_id"]]
    assert rows[3]["upstream_ids"] == [rows[1]["evidence_id"], rows[2]["evidence_id"]]
    assert rows[3]["payload"]["decomposition_residual"] == "0"


def _resolver(binding, store=None):
    return EvidenceResolver(
        store or EvidenceStore(), current_reader=lambda: binding["authorization"],
        task_scope=lambda task, auth: binding["scope"] if task == binding["task_id"] else None,
    )


def _assert_error(response, status, code, message, **details):
    actual, body = response
    assert actual == status
    assert UUID(body["request_id"]).version == 4
    assert body == {"request_id": body["request_id"], "error": {
        "code": code, "message": message, "retryable": status == 503, "details": details,
    }}


def test_resolver_authentication_precedes_lookup():
    service = _resolver({"authorization": None})
    _assert_error(service.resolve("bad", "bad"), 401, "UNAUTHENTICATED", "需要有效身份")


@requires_state
def test_resolve_public_envelopes_and_revoke(saved):
    ids, binding, _ = saved
    service = _resolver(binding)
    task = str(binding["task_id"])
    for key in ids:
        status, body = service.resolve(task, str(key))
        assert status == 200
        assert body == EvidenceStore().read(key, **binding)["envelope"]
        assert "private" not in body
    for field in ("task_id", "evidence_id"):
        args = {"task_id": task, "evidence_id": str(ids[1]), field: "invalid"}
        _assert_error(service.resolve(**args), 400, "INVALID_REQUEST", "请求格式无效", fields=[field])
    auth = binding["authorization"]
    try:
        binding["authorization"] = replace(auth, auth_version=auth.auth_version + 1)
        _assert_error(service.resolve(task, str(ids[1])), 404, "NOT_FOUND", "未找到证据")
    finally:
        binding["authorization"] = auth


@pytest.mark.parametrize("case", [
    "domain", "snapshot", "snapshot_hash", "staged", "region", "principal",
    "other_task", "unknown_task", "forged_id",
])
@requires_state
def test_resolve_hidden_relationships(saved, install_control, case, state_db, request):
    ids, binding, _ = saved
    task, key = binding["task_id"], ids[1]
    auth = binding["authorization"]
    if case in ("domain", "snapshot"):
        other, scope, _ = install_control(
            CHANNEL_FIXTURE, side="b" if case == "domain" else "a",
            snapshot_id=binding["scope"].snapshot_id if case == "domain" else None,
            context_changes={"dimensions": ["channel"]},
        )
        binding = binding | dict(authorization=other, scope=scope)
    elif case in ("snapshot_hash", "staged", "region"):
        changes = {"snapshot_hash": dict(snapshot_hash="0" * 64), "staged": dict(status="staged"),
                   "region": dict(allowed_regions=frozenset())}[case]
        grant = replace(auth.snapshots[0], **changes)
        binding = binding | dict(authorization=replace(auth, snapshots=(grant,)))
    elif case == "principal":
        binding = binding | dict(authorization=replace(auth, principal_id="another_reader"))
    elif case == "other_task":
        # 两个任务属于同一主体、同一 Scope，且都真实存在。
        _, _, result = saved
        other = binding | dict(task_id=uuid4())
        key = EvidenceStore().save(result, **other)[1]

        def cleanup():
            with state_db, state_db.cursor() as cur:
                for table in ("evidences", "evidence_scopes"):
                    cur.execute(f"DELETE FROM dax_state.{table} WHERE task_id=%s", (str(other["task_id"]),))

        request.addfinalizer(cleanup)
    elif case == "unknown_task":
        task = uuid4()
    else:
        key = uuid4()
    _assert_error(_resolver(binding).resolve(str(task), str(key)), 404, "NOT_FOUND", "未找到证据")


@requires_state
def test_resolve_corruption_and_unavailable(saved, state_db):
    import psycopg2

    ids, binding, _ = saved
    task = str(binding["task_id"])

    def unavailable():
        raise psycopg2.OperationalError("private connection details")

    _assert_error(_resolver(binding, EvidenceStore(unavailable)).resolve(task, str(ids[1])),
                  503, "DEPENDENCY_UNAVAILABLE", "证据服务暂不可用")
    with state_db, state_db.cursor() as cur:
        cur.execute("""UPDATE dax_state.evidences SET document=replace(document, '"paid_orders":3',
                       '"paid_orders":999') WHERE evidence_id=%s""", (str(ids[1]),))
    for key in (ids[1], ids[-1]):
        _assert_error(_resolver(binding).resolve(task, str(key)), 500, "INTERNAL_ERROR", "证据读取失败")


@requires_state
@pytest.mark.parametrize("index,change", [
    (0, {"template_version": "cohort_totals-r0-v1"}),
    (1, {"parameters_sha256": "0" * 64}),
    (0, {"parameter_names": ("domain_id",)}),
])
def test_persistence_rechecks_compiled_source(saved, state_db, index, change):
    ids, binding, result = saved
    store = EvidenceStore()
    original = store.read(ids[index + 1], **binding)
    assert original["private"]["details"] == json.loads(canonical(result.query_evidence[index].as_record()))
    changed = list(result.query_evidence)
    changed[index] = replace(changed[index], **change)
    with pytest.raises(EvidenceError, match="查询来源"):
        store.save(replace(result, query_evidence=tuple(changed)), **binding)
    with state_db, state_db.cursor() as cur:
        cur.execute("SELECT count(*) FROM dax_state.evidences WHERE task_id=%s", (str(binding["task_id"]),))
        assert cur.fetchone() == (len(ids),)
    assert store.read(ids[index + 1], **binding) == original
