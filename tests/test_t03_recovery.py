"""仅隔离测试库。保留异常快照，审批独立副本后重新调查。"""

from contextlib import closing
from copy import deepcopy
import csv
from dataclasses import asdict
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from dataagentx.cohort_investigation import investigate_dimension
from dataagentx.scope import BoundaryError, authorize_scope
from reference.category_cohort import calculate_category_reference
from test_g1_postgres_publication import ROOT, admin, install_control, category_request, assert_dimension_oracle
from test_t02_postgres_round1 import _actual_values, _expected_values
from test_t03_quality import CASES, MATRIX, _options, fixture_path

PLAN = MATRIX.with_name("recovery_matrix.csv")
RECOVERIES = list(csv.DictReader(PLAN.read_text().splitlines()))
BASE = {case["id"]: case for case in CASES}
INPUTS = [PLAN, MATRIX, ROOT / "reference/cohort.py", ROOT / "reference/category_cohort.py"]


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _repair(case, original, snapshot_id):
    data = deepcopy(original)
    products = data["dimensions"]["products"]
    if case == "R01":
        first, second, _ = data["orders"]
        assert [first["source_row_id"], second["source_row_id"]] == ["d-row-1", "d-row-2"]
        assert first["order_id"] == "D-B" and first == dict(second, source_row_id="d-row-1")
        data["orders"].pop(1)
    elif case == "R02":
        assert all(p["product_id"] != "product_missing" for p in products)
        assert any(c["category_id"] == "category_a" for c in data["dimensions"]["categories"])
        products.append(dict(products[0], product_id="product_missing", category_id="category_a",
                             source_row_id="repair-product-missing"))
    elif case in ("R03", "R04"):
        assert data["refunds"] == []
        watermark = data["context"]["watermark"]
        assert watermark["refunds_through"] == "2026-09-14T23:59:59.999999Z"
        watermark["refunds_through"] = "2026-09-15T00:00:00Z"
    else:
        raise ValueError(case)
    data["context"]["snapshot_id"] = snapshot_id
    for rows in (data["orders"], data["refunds"], *data["dimensions"].values()):
        for row in rows:
            row["snapshot_id"] = snapshot_id
    return data


def _snapshot(admin, key, status):
    """从库中重建真实输入，包含规范化表及元数据的摘要用于检查 S1 未变。"""
    from psycopg2 import sql
    from scripts.load_m02_business import TABLE_COLUMNS

    with admin, admin.cursor() as cur:
        cur.execute("SELECT to_jsonb(s) FROM dax_raw.snapshots s WHERE (domain_id,snapshot_id)=(%s,%s)", key)
        meta, = cur.fetchone()
        assert meta["status"] == status
        data = dict(context=meta["context"], orders=[], refunds=[], dimensions={})
        cur.execute("""SELECT relation_name,payload FROM dax_raw.rows WHERE (domain_id,snapshot_id)=(%s,%s)
                       ORDER BY relation_name,source_position""", key)
        for relation, row in cur:
            target = data if relation in ("orders", "refunds") else data["dimensions"]
            target.setdefault(relation, []).append(row)
        assert _digest(data) == meta["input_sha256"]
        normalized = {}
        for table in TABLE_COLUMNS:
            cur.execute(sql.SQL("""SELECT to_jsonb(n) FROM dax_normalized.{} n
                                   WHERE (domain_id,snapshot_id)=(%s,%s) ORDER BY source_row_id""").format(
                sql.Identifier(table)), key)
            normalized[table] = cur.fetchall()
    return data, meta, _digest([meta, data, normalized])


def _investigate(auth, scope):
    import psycopg2
    from psycopg2.extensions import cursor

    calls = []

    class Trace(cursor):
        def execute(self, query, vars=None):
            super().execute(query, vars)
            if calls or "registered_quality_summary" in query:
                calls.append(sha256(self.query).hexdigest())

    def connect(target):
        return psycopg2.connect(user=target.role, connect_timeout=5, cursor_factory=Trace)

    result = investigate_dimension(category_request(scope), authorization=auth, scope=scope, connect=connect)
    q = result.quality
    assert (q.domain_id, q.snapshot_id, q.checked_snapshot_hash, q.scope_hash) == (
        scope.domain_id, scope.snapshot_id, scope.snapshot_hash, scope.scope_hash)
    assert (q.rule_version, q.profile_version) == (scope.snapshot_rule_version, "dd02-r0-v2")
    assert calls and calls[1:] == [e.executed_sql_hash for e in result.query_evidence]
    for e in result.query_evidence:
        assert e.complete and (e.scope_hash, e.snapshot_id, e.quality_checked_snapshot_hash) == (
            scope.scope_hash, scope.snapshot_id, scope.snapshot_hash)
    return result, dict(scope=scope.as_payload(), role=auth.database.role, quality=asdict(q),
                        readiness=asdict(result.readiness) if result.readiness else None,
                        sql_sha256=calls, templates=["registered_quality_summary",
                                                   *(e.template_id for e in result.query_evidence)],
                        actual=_actual_values(result))


def _check(case, row):
    old, new = row["s1"], row["s2"]
    base = BASE[case["base"]]
    assert row["id"] == case["id"] and row["base"] == base["id"]
    assert row["fixture_sha256"] == sha256(fixture_path(base["fixture"]).read_bytes()).hexdigest()
    assert old["actual"]["outcome"] == base["gate"]
    assert old["actual"]["totals"] == old["actual"]["groups"] == []
    if base["gate"] == "blocked_by_quality":
        issue, = old["quality"]["issues"]
        assert issue["code"] == base["rule_or_reason"]
        assert [s["source_row_id"] for s in issue["sources"]] == base["source"].split("|")
    else:
        assert old["actual"]["reasons"] == base["rule_or_reason"].split("|")
    assert row["s1_before"] == row["s1_after"]
    assert old["sql_sha256"][0] != new["sql_sha256"][0]
    for field in ("snapshot_id", "snapshot_hash", "scope_hash", "scope_id"):
        assert old["scope"][field] != new["scope"][field]
    for state in (old, new):
        scope, q = state["scope"], state["quality"]
        business = {k: v for k, v in scope.items() if k not in ("scope_id", "scope_hash", "scope_version")}
        assert _digest(business) == scope["scope_hash"]
        assert (q["scope_hash"], q["snapshot_id"], q["checked_snapshot_hash"]) == (
            scope["scope_hash"], scope["snapshot_id"], scope["snapshot_hash"])
        templates = ["registered_quality_summary"]
        if state["actual"]["outcome"] != "blocked_by_quality":
            templates.append("cohort_totals")
        if state["actual"]["outcome"] == "ready":
            templates.append("cohort_by_dimension")
        assert state["templates"] == templates and len(state["sql_sha256"]) == len(templates)
    assert row["approval"] == dict(staged_visible=False, approved_visible=True,
                                   snapshot_id=new["scope"]["snapshot_id"], input_sha256=new["scope"]["snapshot_hash"])
    assert new["quality"]["complete"] and not new["quality"]["issues"]
    assert new["actual"] == row["oracle"]
    assert row["stale_scope_status"] == 403
    assert new["readiness"]["payments_watermark_covered"] and not new["readiness"]["empty_windows"]
    assert new["readiness"]["refunds_watermark_covered"]
    assert new["actual"]["outcome"] == case["expected"]
    assert new["scope"]["as_of"] == old["scope"]["as_of"]
    if case["remaining_reason"]:
        assert new["actual"]["reasons"] == [case["remaining_reason"]]
        assert new["actual"]["totals"] == new["actual"]["groups"] == []
        assert not new["readiness"]["all_orders_mature"] and new["readiness"]["refunds_watermark_covered"]
    else:
        assert new["readiness"]["all_orders_mature"] and new["actual"]["groups"]
        for name, total in zip(("baseline", "current"), new["actual"]["totals"], strict=True):
            n, u, rate = case[name + "_N_U_rate"].split("/")
            assert total == [int(n), int(u), str(Fraction(rate))]


def _bindings():
    return {str(p.relative_to(ROOT)): sha256(p.read_bytes()).hexdigest() for p in INPUTS}


def test_recovery_archive():
    packet = json.loads(PLAN.with_name("recovery_observations.json").read_bytes())
    assert packet["inputs_sha256"] == _bindings()
    assert [c["id"] for c in RECOVERIES] == ["R01", "R02", "R03", "R04"]
    for case, row in zip(RECOVERIES, packet["observations"], strict=True):
        _check(case, row)


@pytest.fixture(scope="module")
def recovery_rows():
    rows = []
    yield rows
    if os.getenv("DAX_T03_RECOVERY_OUTPUT") and len(rows) == len(RECOVERIES):
        packet = dict(inputs_sha256=_bindings(), observations=rows)
        with Path(os.environ["DAX_T03_RECOVERY_OUTPUT"]).open("x") as file:
            json.dump(packet, file, ensure_ascii=False, indent=2)
            file.write("\n")


@pytest.mark.skipif(os.getenv("DAX_G104_R0_TEST") != "1", reason="需要隔离的 PostgreSQL 测试库")
@pytest.mark.parametrize("case", RECOVERIES, ids=lambda c: c["id"])
def test_recovery_chain(case, admin, install_control, tmp_path, recovery_rows):
    import psycopg2

    base = BASE[case["base"]]
    path = fixture_path(base["fixture"])
    auth, s1, frozen = install_control(path, context_changes={"dimensions": ["category"]},
                                       **_options(base["fixture"], base["control"]))
    old_key = (s1.domain_id, s1.snapshot_id)
    original, meta, before = _snapshot(admin, old_key, "approved")
    assert meta["input_sha256"] == s1.snapshot_hash
    failure, old = _investigate(auth, s1)
    assert old["actual"] == _expected_values(frozen, "category")
    assert failure.comparison is None and not failure.dimension_rows

    new_id = "t03-recovery-" + uuid4().hex
    repaired = _repair(case["id"], original, new_id)
    expected = calculate_category_reference(repaired)
    if case["id"] == "R03":
        equal, = [v for v in json.loads(path.read_bytes())["variants"] if v["variant_id"] == "A3-01-EQUAL"]
        assert _expected_values(expected, None) == _expected_values(equal["expected"], None)
    # 临时装载包绑定修复后的独立预期，不复用异常快照的 Oracle。
    derived = tmp_path / (case["id"] + ".json")
    derived.write_text(json.dumps(dict(case_id=case["id"], input=repaired, expected=expected), default=str))
    approval = {}

    def visible(key):
        with closing(psycopg2.connect(user=auth.database.role, connect_timeout=5)) as conn, conn.cursor() as cur:
            cur.execute("SELECT input_sha256 FROM dax_domain_a.snapshots WHERE (domain_id,snapshot_id)=(%s,%s)", key)
            return cur.fetchall()

    def approve(key, fingerprint):
        assert key == (s1.domain_id, new_id) and fingerprint == _digest(repaired)
        staged, metadata, _ = _snapshot(admin, key, "staged")
        assert staged == repaired and metadata["oracle_sha256"] == _digest(json.loads(derived.read_bytes())["expected"])
        assert not visible(key)
        with admin, admin.cursor() as cur:
            cur.execute("""UPDATE dax_raw.snapshots SET status='approved'
                           WHERE (domain_id,snapshot_id,input_sha256)=(%s,%s,%s) AND status='staged'
                           RETURNING snapshot_id,input_sha256""", (*key, fingerprint))
            assert cur.fetchall() == [(new_id, fingerprint)]
        assert visible(key) == [(fingerprint,)]
        approval.update(staged_visible=False, approved_visible=True, snapshot_id=new_id, input_sha256=fingerprint)

    auth2, s2, _ = install_control(derived, snapshot_id=new_id, approve_staged=approve)
    with pytest.raises(BoundaryError) as stale:
        authorize_scope(s1, auth2)
    assert stale.value.status_code == 403
    result, new = _investigate(auth2, s2)
    if expected["outcome"] == "ready":
        assert_dimension_oracle(result, expected, "category")
    else:
        assert result.comparison is None and result.dimension_rows == ()
    assert tuple(expected["reasons"]) == result.reasons
    assert _snapshot(admin, (s2.domain_id, new_id), "approved")[0] == repaired
    _, _, after = _snapshot(admin, old_key, "approved")
    row = dict(id=case["id"], base=case["base"], fixture_sha256=sha256(path.read_bytes()).hexdigest(),
               s1=old, s1_before=before, s1_after=after, approval=approval, s2=new, stale_scope_status=stale.value.status_code,
               oracle=_expected_values(expected, "category"))
    _check(case, row)
    recovery_rows.append(row)
