from dataclasses import replace
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dataagentx.cohort_investigation import investigate_category, investigate_dimension, investigate_totals
from dataagentx.postgres_query import CohortTotal, execute_postgres
from dataagentx.query_evidence import execute_aggregate
from dataagentx.query_spec import build_query_spec
from dataagentx.scope import (
    REFUND_RATE_METRIC, AuthorizationContext, BoundaryError, DatabaseTarget, SnapshotAccess, freeze_scope,
)
from dataagentx.sql_templates import compile_dimension_query, compile_query


@pytest.fixture
def authorized_scope():
    domain, snapshot_id = "dax_data_value", "frozen_snapshot_value"
    snapshot = SnapshotAccess(
        domain, snapshot_id, "a" * 64, "knowledge", "b" * 64,
        "2026-09-15T00:00:00Z", "2026-09-23T00:00:00Z", {"region_value"}, None, "approved",
    )
    auth = AuthorizationContext(
        "analyst", domain, 1, "metric_v1", DatabaseTarget(domain, "runtime_a", "domain_a_views"), (snapshot,)
    )
    payload = {
        "metric_id": REFUND_RATE_METRIC,
        "windows": [
            {"start": "2026-09-01T00:00:00Z", "end": "2026-09-08T00:00:00Z"},
            {"start": "2026-09-08T00:00:00Z", "end": "2026-09-15T00:00:00Z"},
        ],
        "as_of": "2026-09-23T00:00:00Z",
        "horizon_seconds": 604800,
        "business_timezone": "UTC",
        "dimensions": ["category"],
        "filters": {"region_ids": ["region_value"]},
    }
    return auth, payload, freeze_scope(payload, authorization=auth, domain_id=domain, snapshot_id=snapshot_id)


def test_compile_totals_has_fixed_relations_and_complete_business_parameters(authorized_scope):
    auth, _, scope = authorized_scope
    query = build_query_spec(
        {"template_id": "cohort_totals", "scope_hash": scope.scope_hash}, scope=scope, authorization=auth,
    )
    compiled = compile_query(query)
    assert '"domain_a_views".orders' in compiled.statement
    assert '"domain_a_views".refunds' in compiled.statement
    assert '"domain_a_views".snapshots' in compiled.snapshot_check
    assert compiled.parameters == {
        "domain_id": scope.domain_id,
        "snapshot_id": scope.snapshot_id,
        "region_id": "region_value",
        "baseline_start": "2026-09-01T00:00:00.000000Z",
        "baseline_end": "2026-09-08T00:00:00.000000Z",
        "current_start": "2026-09-08T00:00:00.000000Z",
        "current_end": "2026-09-15T00:00:00.000000Z",
        "as_of": "2026-09-23T00:00:00.000000Z",
        "horizon_seconds": 604800,
    }
    for name, value in compiled.parameters.items():
        assert f"%({name})s" in compiled.statement
        assert str(value) not in compiled.statement + compiled.snapshot_check
    assert "o.paid_at >= w.start_at AND o.paid_at < w.end_at" in compiled.statement
    assert "(r.domain_id, r.snapshot_id, r.order_id)" in compiled.statement
    assert "(o.domain_id, o.snapshot_id, o.order_id)" in compiled.statement
    assert "FILTER (WHERE EXISTS" in compiled.statement


def test_statement_is_stable_when_timing_and_filter_change(authorized_scope):
    auth, payload, first = authorized_scope
    second = freeze_scope(
        payload | {"filters": {"region_ids": []}, "horizon_seconds": 86400},
        authorization=auth, domain_id=first.domain_id, snapshot_id=first.snapshot_id,
    )
    compiled = [compile_query(build_query_spec(
        {"template_id": "cohort_totals", "scope_hash": scope.scope_hash}, scope=scope, authorization=auth,
    )) for scope in (first, second)]
    assert compiled[0].statement == compiled[1].statement
    assert compiled[1].parameters["region_id"] is None
    assert compiled[1].parameters["horizon_seconds"] == 86400
    assert CohortTotal(0, 0, 0).candidate_rate is None


@pytest.mark.parametrize(("overrides", "code"), [
    ({"template_id": "cohort_by_dimension", "dimension": "category"}, "UNSUPPORTED_TEMPLATE"),
    ({"template_id": "registered_quality_summary"}, "UNSUPPORTED_TEMPLATE"),
    ({"candidate_sql": "SELECT 1"}, "INVALID_REQUEST"),
    ({"table_name": "orders"}, "INVALID_REQUEST"),
    ({"domain_id": "other"}, "INVALID_REQUEST"),
])
def test_unimplemented_and_caller_overrides_stop_before_connection(authorized_scope, overrides, code):
    auth, _, scope = authorized_scope
    connect = Mock()
    data = {"template_id": "cohort_totals", "scope_hash": scope.scope_hash} | overrides
    with pytest.raises(BoundaryError) as failure:
        execute_postgres(data, scope=scope, authorization=auth, connect=connect)
    assert failure.value.code == code
    connect.assert_not_called()


def test_stale_authorization_stops_before_connection(authorized_scope):
    auth, _, scope = authorized_scope
    connect = Mock()
    with pytest.raises(BoundaryError) as failure:
        execute_postgres(
            {"template_id": "cohort_totals", "scope_hash": scope.scope_hash},
            scope=scope, authorization=replace(auth, auth_version=2), connect=connect,
        )
    assert failure.value.status_code == 403
    connect.assert_not_called()


@pytest.mark.parametrize("template", ("cohort_totals", "cohort_by_dimension"))
def test_formal_investigation_rejects_filter_override_before_connecting(authorized_scope, template):
    auth, _, scope = authorized_scope
    request = {"template_id": template, "scope_hash": scope.scope_hash, "filters": {"region_ids": []}}
    entry = investigate_totals
    if template == "cohort_by_dimension":
        request["dimension"] = "category"
        entry = investigate_category
    connect = Mock()
    with pytest.raises(BoundaryError) as failure:
        entry(request, scope=scope, authorization=auth, connect=connect)
    assert failure.value.status_code == 400
    connect.assert_not_called()


def test_changed_catalog_rule_version_invalidates_frozen_scope(authorized_scope):
    auth, _, scope = authorized_scope
    changed = replace(auth, snapshots=(replace(auth.snapshots[0], rule_version="new-version"),))
    connect = Mock()
    with pytest.raises(BoundaryError) as failure:
        investigate_totals({"template_id": "cohort_totals", "scope_hash": scope.scope_hash},
                           scope=scope, authorization=changed, connect=connect)
    assert failure.value.status_code == 403
    connect.assert_not_called()


def test_category_requires_r0_horizon_and_registered_category_branch(authorized_scope):
    auth, payload, original = authorized_scope
    connect = Mock()
    for horizon, dimension, code in ((86400, "category", "INVALID_REQUEST"),
                                     (604800, "region", "UNSUPPORTED_TEMPLATE")):
        scope = freeze_scope(payload | {"horizon_seconds": horizon, "dimensions": [dimension]},
                             authorization=auth, domain_id=original.domain_id, snapshot_id=original.snapshot_id)
        with pytest.raises(BoundaryError) as failure:
            investigate_category({"template_id": "cohort_by_dimension", "scope_hash": scope.scope_hash,
                                  "dimension": dimension}, scope=scope, authorization=auth, connect=connect)
        assert failure.value.code == code
    connect.assert_not_called()


@pytest.mark.parametrize(("dimension", "catalog", "order_key"), (
    ("category", "categories", "product_id"),
    ("region", "regions", "region_id"),
    ("channel", "channels", "channel_id"),
))
def test_registered_dimension_templates_share_payment_and_refund_scope(authorized_scope, dimension, catalog, order_key):
    auth, payload, original = authorized_scope
    scope = freeze_scope(payload | {"dimensions": [dimension]}, authorization=auth,
                         domain_id=original.domain_id, snapshot_id=original.snapshot_id)
    request = {"template_id": "cohort_by_dimension", "dimension": dimension, "scope_hash": scope.scope_hash}
    totals = compile_query(build_query_spec({"template_id": "cohort_totals", "scope_hash": scope.scope_hash},
                                            scope=scope, authorization=auth))
    grouped = compile_dimension_query(build_query_spec(request, scope=scope, authorization=auth))
    assert grouped.parameters == totals.parameters
    assert grouped.snapshot_check == totals.snapshot_check
    assert f'LEFT JOIN "domain_a_views".{catalog} AS d' in grouped.statement
    assert f"(o.domain_id, o.snapshot_id, o.{order_key})" in grouped.statement
    assert "(r.domain_id, r.snapshot_id, r.order_id)" in grouped.statement
    assert "%(region_id)s" in grouped.statement
    assert "o.paid_at >= w.start_at AND o.paid_at < w.end_at" in grouped.statement


@pytest.mark.parametrize("dimension", ("product", "region_id", None, ["region", "channel"]))
def test_dimension_entry_rejects_unregistered_or_multiple_dimensions(authorized_scope, dimension):
    auth, _, scope = authorized_scope
    connect = Mock()
    request = {"template_id": "cohort_by_dimension", "dimension": dimension, "scope_hash": scope.scope_hash}
    with pytest.raises(BoundaryError) as failure:
        investigate_dimension(request, scope=scope, authorization=auth, connect=connect)
    assert failure.value.status_code == 400
    connect.assert_not_called()


def test_registered_dimension_still_requires_membership_in_frozen_scope(authorized_scope):
    auth, _, scope = authorized_scope
    connect = Mock()
    request = {"template_id": "cohort_by_dimension", "dimension": "channel", "scope_hash": scope.scope_hash}
    with pytest.raises(BoundaryError) as failure:
        investigate_dimension(request, scope=scope, authorization=auth, connect=connect)
    assert failure.value.status_code == 400
    connect.assert_not_called()


@pytest.mark.parametrize(("probed", "truncated"), ((1000, False), (1001, True)))
def test_sql_probe_and_evidence_use_driver_metadata(authorized_scope, probed, truncated):
    auth, _, scope = authorized_scope
    request = {"template_id": "cohort_by_dimension", "dimension": "category", "scope_hash": scope.scope_hash}
    spec = build_query_spec(request, scope=scope, authorization=auth)
    compiled = compile_dimension_query(spec)
    executed_sql = b"driver statement with bound values"
    cursor = Mock()
    cursor.query = executed_sql
    cursor.description = [SimpleNamespace(name="paid_orders", type_code=20)]
    cursor.fetchmany.return_value = [(i,) for i in range(probed)]

    rows, evidence = execute_aggregate(cursor, spec, compiled, quality_profile_version="dq-test")

    cursor.execute.assert_called_once_with(compiled.statement, compiled.parameters)
    cursor.fetchmany.assert_called_once_with(1001)
    assert compiled.statement.endswith('ORDER BY c.window_index, c.group_id COLLATE "C"\nLIMIT 1001')
    assert evidence.probed_row_count == probed
    assert len(rows) == evidence.row_count == 1000
    assert evidence.truncated is truncated and evidence.complete is not truncated
    assert evidence.executed_sql_hash == sha256(executed_sql).hexdigest()
    assert evidence.parameter_names == tuple(sorted(compiled.parameters))
    canonical = json.dumps(compiled.parameters, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    assert evidence.parameters_sha256 == sha256(canonical).hexdigest()
    assert evidence.quality_checked_snapshot_hash == scope.snapshot_hash
    assert evidence.elapsed_ms >= 0
    record = evidence.as_record()
    assert record["columns"] == ({"name": "paid_orders", "postgres_type_oid": 20},)
    assert "region_value" not in json.dumps(record)
    assert "driver statement with bound values" not in json.dumps(record)
    assert not {"task_id", "call_id", "query_id", "evidence_id"} & record.keys()
