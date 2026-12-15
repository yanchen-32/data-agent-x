"""开发集的独立预期与受控调查观测。仅测试管理员核对原始行。"""

import csv
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from dataagentx.cohort_investigation import investigate_dimension
from test_g1_postgres_publication import (
    ROOT, FIXTURES, DRAFTS, admin, install_control, assert_dimension_oracle, category_request,
)
from test_t02_postgres_extension import _without_duplicate
from test_t02_postgres_remaining import _without_missing_product

MATRIX = ROOT / "reference/t03/matrix.csv"
CASES = list(csv.DictReader(MATRIX.read_text().splitlines()))


def fixture_path(name):
    if name.startswith("M04-"):
        return next(DRAFTS.glob(f"m04_{name[-2:]}_*.json"))
    return next(FIXTURES.glob(f"{name[-2:]}_*.json"))


def test_t03_matrix():
    assert sorted(c["id"] for c in CASES) == ["C01", *(f"Q{i:02}" for i in range(1, 25))]
    assert len({(c["fixture"], c["control"]) for c in CASES}) == len(CASES)
    for case in CASES:
        assert all(case.values())
        assert (case["gate"] == "ready") == (case["id"] == "C01")
        fixture = json.loads(fixture_path(case["fixture"]).read_bytes())
        if case["control"] in ("original", "A3-01-IMMATURE") and "expected" in fixture:
            expected = fixture["expected"]
            if case["control"] != "original":
                expected = next(v["expected"] for v in fixture["variants"] if v["variant_id"] == case["control"])
            assert expected["outcome"] == case["gate"]
            if case["gate"] == "insufficient_evidence":
                assert expected["reasons"] == case["rule_or_reason"].split("|")


def _options(name, control):
    if name == "A3-03":
        return dict(normalized=_without_duplicate)
    if name == "A3-10":
        return dict(normalized=_without_missing_product)
    if name.startswith("M04-"):
        return dict(normalized=lambda _: json.loads(fixture_path("A3-07").read_bytes())["input"])
    if control == "original":
        return {}
    if control == "A3-01-IMMATURE":
        return dict(variant=control)
    if control == "short_payments":
        return dict(variant="A3-01-EQUAL", raw_change=lambda data: data["context"]["watermark"].update(
            payments_through="2026-09-14T23:59:59.999999Z"))
    if control == "missing_raw":
        return dict(drop_raw_relation="refunds")

    def normalize(data):
        if control == "normalized_status":
            data["refunds"][1]["status"] = "failed"
        else:
            relation = control.removeprefix("drift_")
            field = "category_id" if relation == "products" else "label"
            data["dimensions"][relation][0][field] = "changed_value"
        return data

    if control.startswith("drift_") or control == "normalized_status":
        return dict(normalized=normalize)

    def inject(raw):
        order, refund = raw["orders"][2], raw["refunds"][1]
        assert order["order_id"] == refund["order_id"] == "S-A-C1"
        if control == "duplicate_product":
            raw["products"].append(dict(raw["products"][0], source_row_id="duplicate-product"))
        elif control == "foreign_refund":
            refund["domain_id"] = "domain_m02_b"
        elif control == "foreign_snapshot":
            refund["snapshot_id"] = "other_snapshot"
        elif control == "no_paid_at":
            del order["paid_at"]
        elif control == "no_refund_at":
            del refund["refund_at"]
        elif control == "bad_refund_at":
            refund["refund_at"] = "2026-09-31T00:00:00Z"
        elif control == "no_status":
            del refund["status"]
        elif control == "no_key":
            del refund["refund_id"]
        elif control == "bad_flag":
            order["is_payment_valid"] = "true"
        else:
            raise ValueError(control)

    return dict(payload_change=inject)


@pytest.fixture(scope="module")
def observations():
    rows = []
    yield rows
    if os.environ.get("DAX_T03_OUTPUT"):
        Path(os.environ["DAX_T03_OUTPUT"]).write_text(json.dumps({
            "matrix_sha256": sha256(MATRIX.read_bytes()).hexdigest(), "observations": rows,
        }, ensure_ascii=False, indent=2) + "\n")


def _raw_evidence(admin, scope, issues):
    with admin, admin.cursor() as cur:
        cur.execute("""SELECT relation_name, source_position, payload FROM dax_raw.rows
                       WHERE domain_id = %s AND snapshot_id = %s""", (scope.domain_id, scope.snapshot_id))
        raw = {(table, pos): row for table, pos, row in cur}
    evidence = {}
    for issue in issues:
        for source in issue.sources:
            row = raw[source.relation, source.position]
            assert row["source_row_id"] == source.source_row_id
            evidence[source.source_row_id] = row
    return evidence, raw


@pytest.mark.skipif(os.getenv("DAX_G104_R0_TEST") != "1", reason="需要隔离的 PostgreSQL 测试库")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_t03_gate(case, admin, install_control, observations):
    import psycopg2
    from psycopg2.extensions import cursor

    path = fixture_path(case["fixture"])
    auth, scope, expected = install_control(path, context_changes={"dimensions": ["category"]},
                                            **_options(case["fixture"], case["control"]))
    calls = []

    class Trace(cursor):
        def execute(self, query, vars=None):
            super().execute(query, vars)
            if calls or "registered_quality_summary" in query:
                calls.append(sha256(self.query).hexdigest())

    def connect(target):
        return psycopg2.connect(user=target.role, connect_timeout=5, cursor_factory=Trace)

    result = investigate_dimension(category_request(scope), authorization=auth, scope=scope, connect=connect)
    quality = result.quality
    assert (quality.scope_hash, quality.domain_id, quality.snapshot_id, quality.checked_snapshot_hash) == (
        scope.scope_hash, scope.domain_id, scope.snapshot_id, scope.snapshot_hash)
    assert (quality.rule_version, quality.profile_version) == ("r0-test-rules", "dd02-r0-v2")
    sources, raw = _raw_evidence(admin, scope, quality.issues)
    row = dict(id=case["id"], fixture=str(path.relative_to(ROOT)), fixture_sha256=sha256(path.read_bytes()).hexdigest(),
               role=auth.database.role, quality=asdict(quality), raw_sources=sources,
               quality_sql_sha256=calls[0], aggregate_templates=[e.template_id for e in result.query_evidence],
               aggregate_sql_sha256=calls[1:], outcome=result.outcome, reasons=result.reasons,
               comparison_returned=result.comparison is not None, groups_returned=len(result.dimension_rows))
    observations.append(row)
    assert calls[1:] == [e.executed_sql_hash for e in result.query_evidence]
    assert result.outcome == case["gate"] and not result.truncated
    if case["gate"] == "ready":
        assert_dimension_oracle(result, expected, "category")
        row["unknown_N_U"] = [[g.window_index, g.paid_orders, g.refunded_orders]
                              for g in result.dimension_rows if g.group_id == "__unknown__"]
        assert len(row["unknown_N_U"]) == 2
        return
    assert result.comparison is None and not result.dimension_rows
    if case["gate"] == "insufficient_evidence":
        assert not quality.issues and result.reasons == tuple(case["rule_or_reason"].split("|"))
        assert row["aggregate_templates"] == (["cohort_totals"] if quality.complete else [])
        row["watermarks"] = [scope.payments_through, scope.refunds_through, scope.as_of]
        return
    assert not result.query_evidence and result.readiness is None
    assert sorted(i.code for i in quality.issues) == sorted(case["rule_or_reason"].split("|"))
    assert sorted(sources) == sorted(case["source"].split("|"))
    if case["control"] == "duplicate_product":
        orders = [r for (table, _), r in raw.items() if table == "orders"]
        products = [r for (table, _), r in raw.items() if table == "products"]
        joined = sum(o["product_id"] == p["product_id"] for o in orders for p in products)
        row["orders_before_after_raw_join"] = [len(orders), joined]
        assert (len(orders), joined) == (6, 9)
    if case["control"] in ("foreign_refund", "foreign_snapshot"):
        refund = sources["r07-refund-a-c1"]
        order = raw["orders", 3]
        assert order["order_id"] == refund["order_id"]
        key = "domain_id" if case["control"] == "foreign_refund" else "snapshot_id"
        row["local_order"] = order
        assert order[key] != refund[key]


def test_t03_archived_evidence():
    packet = json.loads(MATRIX.with_name("observations.json").read_bytes())
    assert packet["matrix_sha256"] == sha256(MATRIX.read_bytes()).hexdigest()
    rows = packet["observations"]
    assert [r["id"] for r in rows] == [c["id"] for c in CASES]
    assert len({r["quality"]["snapshot_id"] for r in rows}) == len(CASES)
    for case, row in zip(CASES, rows, strict=True):
        path = fixture_path(case["fixture"])
        assert row["fixture"] == str(path.relative_to(ROOT))
        assert row["fixture_sha256"] == sha256(path.read_bytes()).hexdigest()
        quality = row["quality"]
        assert quality["domain_id"] == "domain_m02_a" and row["role"] == "dax_runtime_a"
        for digest in (quality["scope_hash"], quality["checked_snapshot_hash"],
                       row["quality_sql_sha256"], *row["aggregate_sql_sha256"]):
            assert len(bytes.fromhex(digest)) == 32
        assert row["outcome"] == case["gate"]
        ready = case["gate"] == "ready"
        assert row["comparison_returned"] is ready and row["groups_returned"] == (4 if ready else 0)
        templates = []
        if case["gate"] == "blocked_by_quality":
            issues = quality["issues"]
            assert sorted(i["code"] for i in issues) == sorted(case["rule_or_reason"].split("|"))
            assert set(row["raw_sources"]) == set(case["source"].split("|"))
            for issue in issues:
                for loc in issue["sources"]:
                    key = loc["source_row_id"]
                    assert row["raw_sources"][key]["source_row_id"] == key
        else:
            assert not quality["issues"]
            if ready:
                assert row["unknown_N_U"] == [[0, 2, 2], [1, 2, 2]]
                templates = ["cohort_totals", "cohort_by_dimension"]
            else:
                assert row["reasons"] == case["rule_or_reason"].split("|")
                if case["rule_or_reason"] != "缺少完整质量证据":
                    templates = ["cohort_totals"]
            assert quality["complete"] is bool(templates)
        assert row["aggregate_templates"] == templates
        assert len(row["aggregate_sql_sha256"]) == len(templates)
