"""在隔离库复用冻结输入，验证已登记质量摘要和总体发布控制。"""

from contextlib import closing
from copy import deepcopy
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from dataagentx.cohort_investigation import CategoryTotal, investigate_category, investigate_dimension, investigate_totals
from dataagentx.quality_query import query_quality_summary
from dataagentx.query_spec import build_query_spec
from dataagentx.scope import AuthorizationContext, BoundaryError, DatabaseTarget, SnapshotAccess, freeze_scope
from dataagentx.sql_templates import compile_dimension_query


pytestmark = pytest.mark.skipif(os.environ.get("DAX_G104_R0_TEST") != "1", reason="需要独立 PostgreSQL 合成测试库")
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/order_boundaries"
DRAFTS = ROOT / "reference/fixture_drafts"


@pytest.fixture(scope="module")
def admin():
    import psycopg2

    assert os.environ.get("PGDATABASE") == "dax_g1_probe_db"
    with closing(psycopg2.connect(connect_timeout=5)) as connection:
        with connection, connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user")
            assert cursor.fetchone() == ("dax_g1_probe_db", "dax_g1_admin")
        yield connection


@pytest.fixture
def install_control(admin):
    from psycopg2 import sql
    from psycopg2.extras import Json

    from scripts.load_m02_business import IDENTITY_COLUMNS, TABLE_COLUMNS, canonical_json, normalized_rows

    installed = []

    def install(path, *, side="a", variant=None, normalized=None, drop_raw_relation=None, context_changes=None,
                raw_change=None, input_change=None, payload_change=None, snapshot_id=None,
                approve_staged=None, catalog_rule_version="r0-test-rules"):
        fixture_bytes = path.read_bytes()
        fixture = json.loads(fixture_bytes)
        data = fixture["input"]
        expected = fixture.get("expected")
        if variant is not None:
            control = next(entry for entry in fixture["variants"] if entry["variant_id"] == variant)
            expected = control["expected"]
            for key, value in control["input_overrides"].items():
                *parents, field = key.split(".")
                target = data
                for parent in parents:
                    target = target[parent]
                target[field] = value
        if context_changes:
            data["context"].update(context_changes)
        if input_change is not None:
            input_change(data)
        clean_input = deepcopy(data) if normalized is None else normalized(deepcopy(data))
        if raw_change:
            raw_change(data)
        domain_id = f"domain_m02_{side}"
        snapshot_id = snapshot_id or f"g1-04-r0-test-{uuid4().hex}"

        def relabel(source):
            scope_key = {"domain_id": domain_id, "snapshot_id": snapshot_id}
            for relation, rows in source["dimensions"].items():
                for position, row in enumerate(rows, 1):
                    row.setdefault("source_row_id", f"synthetic:{relation}:{position}")
            relations = {"orders": source["orders"], "refunds": source["refunds"], **source["dimensions"]}
            for rows in relations.values():
                for row in rows:
                    row.update(scope_key)
            source["context"].update(scope_key)
            return {name: relations.get(name, []) for name in TABLE_COLUMNS}

        raw = relabel(data)
        if payload_change is not None:
            payload_change(raw)  # 域与快照重标后注入错配，仍纳入输入指纹。
        context = data["context"]
        fingerprint = sha256(canonical_json(data)).hexdigest()
        scope_key = (domain_id, snapshot_id)
        norm = normalized_rows(scope_key, relabel(clean_input))
        with admin, admin.cursor() as cursor:
            cursor.execute(
                """INSERT INTO dax_raw.snapshots (
                       domain_id, snapshot_id, case_id, fixture_path, fixture_sha256, input_sha256,
                       oracle_sha256, rule_version, status, context, as_of, payments_through, refunds_through
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'r0-test-rules', %s, %s, %s, %s, %s)""",
                (*scope_key, fixture["case_id"], f"synthetic:{path.name}", sha256(fixture_bytes).hexdigest(),
                 fingerprint, sha256(canonical_json(expected)).hexdigest(),
                 "staged" if approve_staged is not None else "approved", Json(context), context["as_of"],
                 context["watermark"]["payments_through"], context["watermark"]["refunds_through"]),
            )
            cursor.executemany(
                "INSERT INTO dax_raw.rows VALUES (%s, %s, %s, %s, %s)",
                [(*scope_key, relation, position, Json(row)) for relation, raw_rows in raw.items()
                 if drop_raw_relation not in (relation, "all") for position, row in enumerate(raw_rows, 1)],
            )
            for name, rows in norm.items():
                names = (*IDENTITY_COLUMNS, *TABLE_COLUMNS[name])
                cursor.executemany(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier("dax_normalized", name), sql.SQL(", ").join(map(sql.Identifier, names)),
                    sql.SQL(", ").join([sql.Placeholder()] * len(names)),
                ), rows)
        installed.append(scope_key)
        if approve_staged is not None:
            approve_staged(scope_key, fingerprint)

        registered = {row["region_id"] for row in raw["regions"]}
        grant = SnapshotAccess(*scope_key, fingerprint, "r0_test_knowledge", "a" * 64,
                               **context["watermark"], registered_regions=registered,
                               allowed_regions=None, status="approved", rule_version=catalog_rule_version)
        target = DatabaseTarget(domain_id, f"dax_runtime_{side}", f"dax_domain_{side}")
        auth = AuthorizationContext(f"r0_analyst_{side}", domain_id, 1, "r0-test-metric", target, (grant,))
        request = {key: context[key] for key in ("metric_id", "horizon_seconds", "as_of", "business_timezone", "filters")}
        request["windows"] = [context["windows"][name] for name in ("baseline", "current")]
        request["dimensions"] = context.get("dimensions", [])
        scope = freeze_scope(request, authorization=auth, domain_id=domain_id, snapshot_id=snapshot_id)
        return auth, scope, expected

    yield install

    with admin, admin.cursor() as cursor:
        # 只清理本用例登记的快照，先解除订单的退款引用。
        normalized_order = ("refunds", *(name for name in TABLE_COLUMNS if name != "refunds"))
        tables = [sql.Identifier("dax_normalized", name) for name in normalized_order]
        tables.extend(sql.Identifier("dax_raw", name) for name in ("rows", "snapshots"))
        for table in tables:
            cursor.executemany(sql.SQL("DELETE FROM {} WHERE (domain_id, snapshot_id) = (%s, %s)").format(table), installed)


def request_for(scope, template="cohort_totals"):
    return {"template_id": template, "scope_hash": scope.scope_hash}


def assert_comparison(result, expected):
    assert result.outcome == expected["outcome"]
    metrics = expected["metrics"]
    if result.outcome != "ready":
        assert result.comparison is None
        return
    comparison = result.comparison
    for name in ("baseline", "current"):
        total = getattr(comparison, name)
        frozen = metrics[name]
        assert (total.paid_orders, total.refunded_orders, total.candidate_rate) == (
            frozen["N"], frozen["U"], Fraction(frozen["rate"]),
        )
    assert comparison.absolute_change_ratio == Fraction(metrics["absolute_change_ratio"])
    relative = metrics["relative_change"]
    assert comparison.relative_change == (Fraction(relative) if relative is not None else None)


@pytest.mark.parametrize("variant", (None, "A3-01-EQUAL", "A3-01-IMMATURE"), ids=("A3-01", "EQUAL", "IMMATURE"))
def test_a3_01_readiness_controls(install_control, variant):
    auth, scope, expected = install_control(FIXTURES / "01_maturity_watermark.json", variant=variant)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert_comparison(result, expected)
    assert result.reasons == tuple(expected["reasons"])
    print(f"{variant or 'A3-01'} {result.outcome} {result.reasons}")


def test_zero_denominator_withholds_both_windows(install_control):
    auth, scope, expected = install_control(FIXTURES / "04_zero_denominator_window.json")
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert_comparison(result, expected)
    assert result.reasons == tuple(expected["reasons"])
    assert result.readiness.empty_windows == (0,)
    print("A3-04 空基期，两窗比较不可发布")


def test_single_region_comparison_matches_a3_05(install_control):
    auth, scope, expected = install_control(FIXTURES / "05_single_region_filter.json")
    assert len(scope.region_ids) == 1
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert_comparison(result, expected)


def test_payments_watermark_precedes_latest_window_end(install_control):
    def shorten_watermark(data):
        data["context"]["watermark"]["payments_through"] = "2026-09-14T23:59:59.999999Z"

    auth, scope, _ = install_control(FIXTURES / "01_maturity_watermark.json", variant="A3-01-EQUAL",
                                     raw_change=shorten_watermark)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert result.outcome == "insufficient_evidence" and result.comparison is None
    assert result.reasons == ("支付水位不足",)


def install_duplicate_orders(install_control, context_changes=None):
    def one_copy(data):
        data["orders"] = [row for row in data["orders"] if row["source_row_id"] != "d-row-2"]
        return data

    return install_control(FIXTURES / "03_duplicate_orders.json", normalized=one_copy,
                           context_changes=context_changes)


@pytest.mark.parametrize("context_changes", (None, {"as_of": "2026-09-08T00:00:00Z"}), ids=("A3-03", "combined"))
def test_duplicate_orders_block_even_with_normalized_rows(install_control, context_changes):
    auth, scope, expected = install_duplicate_orders(install_control, context_changes)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert_comparison(result, expected)
    assert result.reasons == tuple(expected["reasons"])
    assert result.readiness is None
    issue, = result.quality.issues
    group, = expected["duplicate_order_groups"]
    assert (issue.code, issue.business_id) == ("DUPLICATE_ORDER_KEY", group["order_id"])
    assert [loc.source_row_id for loc in issue.sources] == group["source_row_ids"]
    print(f"A3-03 关键 DQ 优先 {issue.business_id} {group['source_row_ids']}")


def test_critical_product_join_blocks_comparison(install_control):
    def normalize_good_orders(data):
        invalid_order = "J10-C2"
        data["orders"] = [row for row in data["orders"] if row["order_id"] != invalid_order]
        data["refunds"] = [row for row in data["refunds"] if row["order_id"] != invalid_order]
        return data

    auth, scope, expected = install_control(FIXTURES / "10_missing_product_join_blocks.json",
                                            normalized=normalize_good_orders)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert_comparison(result, expected)
    assert result.reasons == tuple(expected["reasons"])
    issue, = result.quality.issues
    location, = expected["missing_product_joins"]
    assert (issue.code, issue.business_id, issue.sources[0].source_row_id) == (
        "MISSING_PRODUCT_JOIN", location["order_id"], location["source_row_id"],
    )


@pytest.mark.parametrize(("name", "code", "order_id", "sources"), [
    ("m04_01_duplicate_refund_event.json", "DUPLICATE_REFUND_KEY", None,
     ("r07-refund-a-c1", "m04-01-refund-a-c1-duplicate")),
    ("m04_02_orphan_refund.json", "ORPHAN_REFUND", "S-M04-MISSING", ("r07-refund-a-c1",)),
    ("m04_03_refund_before_payment.json", "REFUND_BEFORE_PAYMENT", "S-A-C1", ("r07-refund-a-c1", "r07-row-a-c1")),
])
def test_refund_dq_controls(install_control, name, code, order_id, sources):
    def clean(_data):
        return json.loads((FIXTURES / "07_same_label_distinct_category_ids.json").read_bytes())["input"]

    auth, scope, _ = install_control(DRAFTS / name, normalized=clean)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert result.outcome == "blocked_by_quality" and result.comparison is None
    issue, = result.quality.issues
    assert (issue.code, issue.business_id, issue.order_id) == (code, "SR-A-C1", order_id)
    assert tuple(source.source_row_id for source in issue.sources) == sources
    print(f"{name} {code} {sources}")


@pytest.mark.parametrize("refund_at", (None, "2026-09-31T00:00:00Z"), ids=("missing", "invalid"))
def test_critical_refund_time_is_not_silently_dropped(install_control, refund_at):
    def change(data):
        event, = [row for row in data["refunds"] if row["source_row_id"] == "r07-refund-a-c1"]
        if refund_at is None:
            del event["refund_at"]
        else:
            event["refund_at"] = refund_at

    auth, scope, _ = install_control(FIXTURES / "07_same_label_distinct_category_ids.json", raw_change=change)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert result.outcome == "blocked_by_quality" and result.comparison is None
    issue, = result.quality.issues
    assert issue.code == "INVALID_REFUND_AT" and issue.sources[0].source_row_id == "r07-refund-a-c1"


@pytest.mark.parametrize("side", ("a", "b"))
def test_m02_exact_comparison_and_bound_quality(install_control, side):
    oracle = json.loads((ROOT / "reference/manual_checks/G0_M02_cross_domain_expected.json").read_bytes())
    binding = oracle["sources"][f"input_{side}"]
    input_path = ROOT / binding["path"]
    assert sha256(input_path.read_bytes()).hexdigest() == binding["sha256"]
    auth, scope, _ = install_control(input_path, side=side)
    summary = query_quality_summary(request_for(scope, "registered_quality_summary"), authorization=auth, scope=scope)
    assert summary.complete and not summary.issues
    assert (summary.domain_id, summary.snapshot_id, summary.checked_snapshot_hash, summary.scope_hash,
            summary.rule_version, summary.profile_version) == (
        scope.domain_id, scope.snapshot_id, scope.snapshot_hash, scope.scope_hash, "r0-test-rules", "dd02-r0-v2",
    )
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert result.quality == summary
    assert_comparison(result, oracle["cases"][f"M02-{side.upper()}"]["expected"])
    print(f"M02-{side.upper()} ready，率和变化匹配冻结 Oracle")


@pytest.mark.parametrize("missing", ("all", "refunds"))
def test_missing_or_partial_raw_evidence_never_defaults_to_pass(install_control, missing):
    auth, scope, _ = install_control(FIXTURES / "04_zero_denominator_window.json", drop_raw_relation=missing)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert result.outcome == "insufficient_evidence" and result.comparison is None and result.readiness is None
    assert result.reasons == ("缺少完整质量证据",)
    assert not result.quality.complete and not result.quality.issues
    print(f"缺失原始证据 {missing}，候选聚合前停止")


def test_matching_row_counts_with_different_normalized_facts_do_not_pass(install_control):
    def change_normalized(data):
        data["refunds"][0]["status"] = "failed"
        return data

    auth, scope, _ = install_control(FIXTURES / "04_zero_denominator_window.json", normalized=change_normalized)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert result.outcome == "insufficient_evidence" and result.comparison is None
    assert result.quality is not None and not result.quality.complete and not result.quality.issues


@pytest.mark.parametrize(("side", "foreign"), (("a", "b"), ("b", "a")))
def test_quality_views_restrict_source_and_foreign_permissions(install_control, side, foreign):
    import psycopg2
    from psycopg2 import sql
    from psycopg2.errors import InsufficientPrivilege

    auth, scope, _ = install_control(FIXTURES / "04_zero_denominator_window.json", side=side)
    _, other_scope, _ = install_control(FIXTURES / "04_zero_denominator_window.json", side=foreign)
    with pytest.raises(BoundaryError) as failure:
        query_quality_summary(request_for(other_scope, "registered_quality_summary"), authorization=auth, scope=other_scope)
    assert failure.value.status_code == 403
    with closing(psycopg2.connect(user=auth.database.role, connect_timeout=5)) as connection:
        with connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT snapshot_id FROM {} WHERE (domain_id, snapshot_id) = (%s, %s)").format(
                sql.Identifier(auth.database.view_schema, "registered_quality_summary"),
            ), (other_scope.domain_id, other_scope.snapshot_id))
            assert cursor.fetchall() == []
        for identifier in (sql.Identifier(f"dax_domain_{foreign}", "registered_quality_summary"),
                           sql.Identifier("dax_raw", "rows"), sql.Identifier("dax_raw", "quality_issues")):
            with pytest.raises(InsufficientPrivilege), connection, connection.cursor() as cursor:
                cursor.execute(sql.SQL("SELECT * FROM {} LIMIT 1").format(identifier))
    print(f"{scope.domain_id} 跨域摘要/原始层直读均被拒绝")


@pytest.mark.parametrize(("relation", "field"), (
    ("products", "category_id"), ("categories", "label"), ("regions", "label"), ("channels", "label"),
))
def test_same_count_dimension_drift_blocks_with_source(install_control, relation, field):
    def drift(data):
        data["dimensions"][relation][0][field] = "changed_value"
        return data

    auth, scope, _ = install_control(FIXTURES / "07_same_label_distinct_category_ids.json", normalized=drift)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert result.outcome == "blocked_by_quality" and result.comparison is None
    assert result.quality.complete
    issue, = result.quality.issues
    assert (issue.code, issue.relation) == ("DIMENSION_FACT_MISMATCH", relation)
    assert [(source.position, source.source_row_id) for source in issue.sources] == [(1, f"synthetic:{relation}:1")]


@pytest.mark.parametrize("expected_version", (None, "wrong-rules"))
def test_missing_or_mismatched_snapshot_rule_version_cannot_release(install_control, expected_version):
    auth, scope, _ = install_control(FIXTURES / "07_same_label_distinct_category_ids.json",
                                     catalog_rule_version=expected_version)
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert (result.outcome, result.reasons, result.quality, result.comparison) == (
        "insufficient_evidence", ("缺少完整质量证据",), None, None,
    )


def test_mismatched_quality_profile_cannot_release(install_control, monkeypatch):
    monkeypatch.setattr("dataagentx.quality_query.QUALITY_PROFILE_VERSION", "different-profile")
    auth, scope, _ = install_control(FIXTURES / "09_unknown_category_preserved.json")
    result = investigate_totals(request_for(scope), authorization=auth, scope=scope)
    assert (result.outcome, result.quality, result.comparison) == ("insufficient_evidence", None, None)


def dimension_request(scope, dimension):
    return {**request_for(scope, "cohort_by_dimension"), "dimension": dimension}


def category_request(scope):
    return dimension_request(scope, "category")


def assert_dimension_oracle(result, expected, dimension):
    assert_comparison(result, expected)
    assert not result.quality.issues
    expected_rows = [row for row in expected["aggregate_rows"] if row["dimension_id"] == dimension]
    assert [
        (row.window_index, row.dimension_id, row.group_id, row.group_label,
         row.paid_orders, row.refunded_orders, row.candidate_rate) for row in result.dimension_rows
    ] == [
        (row["window_index"], row["dimension_id"], row["group_id"], row["group_label"],
         row["paid_orders"], row["refunded_orders"], Fraction(row["rate"])) for row in expected_rows
    ]
    for total in (result.comparison.baseline, result.comparison.current):
        rows = [row for row in result.dimension_rows if row.window_index == total.window_index]
        assert (sum(row.paid_orders for row in rows), sum(row.refunded_orders for row in rows)) == (
            total.paid_orders, total.refunded_orders,
        )


def assert_category_oracle(result, expected):
    assert_dimension_oracle(result, expected, "category")
    assert result.dimension_rows == result.category_rows
    assert all(type(row) is CategoryTotal for row in result.category_rows)


@pytest.mark.parametrize("name", ("08_category_entry_exit.json", "09_unknown_category_preserved.json"))
def test_category_groups_match_frozen_oracle(install_control, name):
    auth, scope, expected = install_control(FIXTURES / name, context_changes={"dimensions": ["category"]})
    result = investigate_category(category_request(scope), authorization=auth, scope=scope)
    assert_category_oracle(result, expected)
    assert investigate_dimension(category_request(scope), authorization=auth, scope=scope) == result


def test_category_complete_joins_isolate_same_ids_across_domains_and_snapshots(install_control):
    selection = {"dimensions": ["category"]}
    name = "07_same_label_distinct_category_ids.json"
    auth, scope, expected = install_control(FIXTURES / name, context_changes=selection)
    other_auth, other_scope, other_expected = install_control(
        FIXTURES / "08_category_entry_exit.json", side="b", context_changes=selection, snapshot_id=scope.snapshot_id,
    )
    install_control(FIXTURES / "08_category_entry_exit.json", context_changes=selection)
    result = investigate_category(category_request(scope), authorization=auth, scope=scope)
    assert_category_oracle(result, expected)
    assert {(row.group_id, row.group_label) for row in result.category_rows} == {
        ("category_a", "图书"), ("category_b", "图书"),
    }
    assert_category_oracle(investigate_category(category_request(other_scope), authorization=other_auth,
                                               scope=other_scope), other_expected)
    with pytest.raises(BoundaryError) as failure:
        investigate_category(category_request(other_scope), authorization=auth, scope=other_scope)
    assert failure.value.status_code == 403


def test_category_single_region_shares_total_filter_and_blocks_if_empty(install_control):
    from reference.category_cohort import calculate_category_reference

    path = FIXTURES / "05_single_region_filter.json"
    source = json.loads(path.read_bytes())["input"]
    selection = {"dimensions": ["category"]}
    auth, scope, expected = install_control(path, context_changes=selection)
    assert len({order["region_id"] for order in source["orders"]}) > len(scope.region_ids) == 1
    result = investigate_category(category_request(scope), authorization=auth, scope=scope)
    assert_category_oracle(result, expected | {"aggregate_rows": calculate_category_reference(source)["aggregate_rows"]})

    auth, scope, expected = install_control(FIXTURES / "04_zero_denominator_window.json", context_changes=selection)
    result = investigate_category(category_request(scope), authorization=auth, scope=scope)
    assert_comparison(result, expected)
    assert result.category_rows == ()


CHANNEL_FIXTURE = FIXTURES / "11_single_region_channel_grouping.json"
REGION_ORACLE = ROOT / "reference/manual_checks/G0_M01_region_expected.json"


@pytest.mark.parametrize(("case_id", "selected"), (("RG01.W", ["region_northwest"]), ("RG02.A", [])))
def test_region_grouping_matches_frozen_totals_and_groups(install_control, case_id, selected):
    oracle = json.loads(REGION_ORACLE.read_bytes())
    expected = oracle["cases"][case_id]["expected"]
    auth, scope, _ = install_control(CHANNEL_FIXTURE, context_changes={
        "filters": {"region_ids": selected}, "dimensions": ["region"],
    })
    result = investigate_dimension(dimension_request(scope, "region"), authorization=auth, scope=scope)
    assert_dimension_oracle(result, expected, "region")
    assert result.category_rows == ()


def test_all_region_channel_grouping_matches_frozen_counterexample(install_control):
    auth, scope, expected = install_control(CHANNEL_FIXTURE, context_changes={
        "filters": {"region_ids": []}, "dimensions": ["channel"],
    })
    result = investigate_dimension(dimension_request(scope, "channel"), authorization=auth, scope=scope)
    oracle = json.loads(REGION_ORACLE.read_bytes())
    assert_comparison(result, oracle["cases"]["RG02.A"]["expected"])
    names = {row["channel_id"]: row["label"]
             for row in json.loads(CHANNEL_FIXTURE.read_bytes())["input"]["dimensions"]["channels"]}
    frozen_groups = expected["unfiltered_counterexample"]["group_metrics"]
    assert {
        (row.window_index, row.group_id): (row.group_label, row.paid_orders, row.refunded_orders, row.candidate_rate)
        for row in result.dimension_rows
    } == {
        (index, key): (names[key], row["N"], row["U"], Fraction(row["rate_fraction"]))
        for index, window in enumerate(("baseline", "current"))
        for key, row in frozen_groups[window].items()
    }


@pytest.mark.parametrize("dimension", ("region", "channel"))
def test_region_and_channel_join_keys_ignore_other_snapshots_and_domains(install_control, dimension):
    fixture = json.loads(CHANNEL_FIXTURE.read_bytes())
    if dimension == "region":
        oracle = json.loads(REGION_ORACLE.read_bytes())
        expected = oracle["cases"]["RG01.W"]["expected"]
    else:
        expected = fixture["expected"]
    selection = {"dimensions": [dimension]}

    def relabel_catalog(data):
        for row in data["dimensions"][f"{dimension}s"]:
            row["label"] = "另一快照的展示名"

    auth, scope, _ = install_control(CHANNEL_FIXTURE, context_changes=selection)
    other_auth, other_scope, _ = install_control(
        CHANNEL_FIXTURE, side="b", snapshot_id=scope.snapshot_id, context_changes=selection,
        input_change=relabel_catalog,
    )
    install_control(CHANNEL_FIXTURE, context_changes=selection, input_change=relabel_catalog)

    result = investigate_dimension(dimension_request(scope, dimension), authorization=auth, scope=scope)
    assert_dimension_oracle(result, expected, dimension)
    other = investigate_dimension(dimension_request(other_scope, dimension), authorization=other_auth, scope=other_scope)
    assert_comparison(other, expected)
    assert other.dimension_rows and {row.group_label for row in other.dimension_rows} == {"另一快照的展示名"}
    with pytest.raises(BoundaryError) as failure:
        investigate_dimension(dimension_request(other_scope, dimension), authorization=auth, scope=other_scope)
    assert failure.value.status_code == 403


@pytest.mark.parametrize("dimension", ("region", "channel"))
def test_registered_group_keeps_id_without_display_name(install_control, dimension):
    from reference.channel_cohort import calculate_channel_reference
    from reference.region_cohort import calculate_region_reference

    def remove_label(data):
        data["dimensions"][f"{dimension}s"][0]["label"] = None

    input_data = json.loads(CHANNEL_FIXTURE.read_bytes())["input"]
    remove_label(input_data)
    calculate = calculate_region_reference if dimension == "region" else calculate_channel_reference
    auth, scope, _ = install_control(CHANNEL_FIXTURE, context_changes={"dimensions": [dimension]},
                                     input_change=remove_label)
    result = investigate_dimension(dimension_request(scope, dimension), authorization=auth, scope=scope)
    assert_dimension_oracle(result, calculate(input_data), dimension)
    assert any(row.group_label is None and row.group_id != "__unknown__" for row in result.dimension_rows)


@pytest.mark.parametrize("dimension", ("region", "channel"))
def test_noncatalog_order_dimension_is_retained_in_unknown_group(install_control, dimension):
    def change_order(data):
        order, = [row for row in data["orders"] if row["order_id"] == "K11-S-C-A1"]
        order[f"{dimension}_id"] = "unregistered_control"

    auth, scope, _ = install_control(CHANNEL_FIXTURE, context_changes={
        "dimensions": [dimension], "filters": {"region_ids": []},
    }, input_change=change_order)
    result = investigate_dimension(dimension_request(scope, dimension), authorization=auth, scope=scope)
    oracle = json.loads(REGION_ORACLE.read_bytes())
    assert_comparison(result, oracle["cases"]["RG02.A"]["expected"])
    unknown, = [row for row in result.dimension_rows if row.group_id == "__unknown__"]
    assert (unknown.window_index, unknown.group_label, unknown.paid_orders, unknown.refunded_orders) == (1, None, 1, 1)
    assert not result.quality.issues


@pytest.mark.parametrize("dimension", ("region", "channel"))
def test_quality_block_hides_dimension_rows(install_control, dimension):
    def drift(data):
        data["dimensions"][f"{dimension}s"][0]["label"] = "目录不一致"
        return data

    auth, scope, _ = install_control(CHANNEL_FIXTURE, context_changes={"dimensions": [dimension]}, normalized=drift)
    result = investigate_dimension(dimension_request(scope, dimension), authorization=auth, scope=scope)
    assert result.outcome == "blocked_by_quality" and result.comparison is None
    assert result.dimension_rows == ()
    assert result.query_evidence == () and not result.truncated
    assert {issue.code for issue in result.quality.issues} == {"DIMENSION_FACT_MISMATCH"}


def install_channel_probe(install_control, group_count):
    def boundary_fixture(data):
        data["orders"] = []
        data["refunds"] = []
        data["dimensions"]["channels"] = []
        context = data["context"]
        for index in range(group_count):
            window = "baseline" if index < 500 else "current"
            at = context["windows"][window]["start"]
            order_id, channel_id = f"probe_order_{index:04}", f"probe_channel_{index:04}"
            data["dimensions"]["channels"].append({"channel_id": channel_id, "label": None})
            data["orders"].append({
                "order_id": order_id, "source_row_id": f"order_source_{index}", "product_id": "product_book",
                "paid_at": at, "is_payment_valid": True, "channel_id": channel_id, "region_id": "region_northwest",
            })
            if index in (0, 500):
                data["refunds"].append({
                    "refund_id": f"probe_refund_{index}", "source_row_id": f"refund_source_{index}",
                    "order_id": order_id, "refund_at": at, "status": "success",
                })

    return install_control(
        CHANNEL_FIXTURE, context_changes={"dimensions": ["channel"]}, input_change=boundary_fixture,
    )


@pytest.mark.parametrize("group_count", (1000, 1001, 1002))
def test_postgres_group_result_probe_and_execution_evidence(install_control, admin, group_count):
    auth, scope, _ = install_channel_probe(install_control, group_count)
    request = dimension_request(scope, "channel")
    result = investigate_dimension(request, authorization=auth, scope=scope)
    totals, grouped = result.query_evidence
    assert totals.template_id == "cohort_totals" and totals.row_count == totals.probed_row_count == 2
    assert totals.complete and not totals.truncated
    assert grouped.template_id == "cohort_by_dimension" and grouped.dimension == "channel"
    assert grouped.template_version == "cohort_by_dimension-r0-v2"
    assert grouped.scope_hash == scope.scope_hash and grouped.scope_version == scope.scope_version
    assert grouped.metric_id == scope.metric_id and grouped.metric_version == scope.metric_version
    assert grouped.domain_id == scope.domain_id and grouped.snapshot_id == scope.snapshot_id
    assert grouped.snapshot_hash == grouped.quality_checked_snapshot_hash == scope.snapshot_hash
    assert grouped.snapshot_rule_version == scope.snapshot_rule_version
    assert grouped.quality_profile_version == result.quality.profile_version
    assert grouped.row_count == 1000 and grouped.probed_row_count == min(group_count, 1001)
    assert grouped.elapsed_ms >= 0
    assert [(column.name, column.postgres_type_oid) for column in grouped.columns] == [
        ("window_index", 23), ("paid_orders", 20), ("refunded_orders", 20), ("group_id", 25), ("label", 25),
    ]

    with admin, admin.cursor() as cursor:
        compiled = compile_dimension_query(build_query_spec(request, scope=scope, authorization=auth))
        sent = cursor.mogrify(compiled.statement, compiled.parameters)
    assert grouped.executed_sql_hash == sha256(sent).hexdigest()

    assert result.truncated is grouped.truncated is (group_count > 1000)
    if result.truncated:
        assert result.outcome == "insufficient_evidence"
        assert result.comparison is None and result.dimension_rows == ()
        assert result.reasons == ("分组结果超出查询行数上限",)
        assert not grouped.complete
    else:
        assert result.outcome == "ready" and grouped.complete
        assert len(result.dimension_rows) == 1000
        for index, total in enumerate((result.comparison.baseline, result.comparison.current)):
            rows = [row for row in result.dimension_rows if row.window_index == index]
            assert sum(row.paid_orders for row in rows) == total.paid_orders == 500
            assert sum(row.refunded_orders for row in rows) == total.refunded_orders == 1
    print(f"分组总数 {group_count}，探针 {grouped.probed_row_count}，"
          f"可发布组行 {len(result.dimension_rows)}，truncated={result.truncated}")
