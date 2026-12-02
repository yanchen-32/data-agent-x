from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
import json
from pathlib import Path
from uuid import UUID

import pytest

from dataagentx.query_spec import QuerySpec, build_query_spec
from dataagentx.scope import (
    REFUND_RATE_METRIC,
    AuthorizationContext,
    BoundaryError,
    DatabaseTarget,
    ScopeSpec,
    SnapshotAccess,
    freeze_scope,
)


@pytest.fixture
def context():
    snapshot = SnapshotAccess(
        domain_id="sample", snapshot_id="sample", snapshot_hash="a" * 64,
        knowledge_snapshot_id="sample", knowledge_snapshot_hash="a" * 64,
        payments_through="2026-09-15T00:00:00Z", refunds_through="2026-09-23T00:00:00Z",
        registered_regions={"region_northwest", "region_southeast"}, allowed_regions=None,
        status="approved",
    )
    return AuthorizationContext(
        "analyst", "sample", 1, "sample", DatabaseTarget("sample", "local_reader", "local_view"), (snapshot,)
    )


@pytest.fixture
def scope_request():
    return {
        "metric_id": REFUND_RATE_METRIC,
        "windows": [
            {"start": "2026-09-01T08:00:00+08:00", "end": "2026-09-08T08:00:00+08:00"},
            {"start": "2026-09-08T08:00:00+08:00", "end": "2026-09-15T08:00:00+08:00"},
        ],
        "as_of": "2026-09-23T08:00:00+08:00",
        "horizon_seconds": 604800,
        "business_timezone": "UTC",
        "dimensions": ["channel", "category"],
        "filters": {"region_ids": ["region_northwest"]},
    }


def freeze(payload, context, **options):
    return freeze_scope(payload, authorization=context, domain_id="sample", snapshot_id="sample", **options)


def assert_error(call, status, field=None):
    with pytest.raises(BoundaryError) as failure:
        call()
    error = failure.value
    assert error.status_code == status
    assert error.as_error()["retryable"] is False
    if field:
        assert field in error.as_error()["details"]["fields"]
    if status == 403:
        assert error.as_error()["details"] == {}


def test_normalization_preserves_golden_business_payload(context, scope_request):
    root = Path(__file__).resolve().parents[1]
    sample = next((root / "docs/engineering").glob("05*/DataAgentX_v1.2契约参考样例.json"))
    golden = json.loads(sample.read_bytes())["scope_normalization"]
    assert sha256(golden["canonical_json"].encode()).hexdigest() == golden["sha256"]
    expected = json.loads(golden["canonical_json"])
    # 样例的 sample 是占位符，合法业务输入使用 UTC。
    expected["business_timezone"] = "UTC"

    scope = freeze(scope_request, context)
    payload = scope.as_payload()
    business = {key: value for key, value in payload.items() if key not in ("scope_id", "scope_version", "scope_hash")}
    assert business == expected
    canonical = json.dumps(expected, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert payload["scope_hash"] == sha256(canonical.encode()).hexdigest()
    assert scope.scope_hash == freeze(scope_request | {
        "windows": expected["windows"], "as_of": expected["as_of"], "dimensions": ["category", "channel"],
    }, context, scope_id=UUID(int=100), scope_version=2).scope_hash
    assert scope.scope_hash != freeze(scope_request | {"horizon_seconds": 86400}, context).scope_hash


def test_scope_immutable_and_payload_detached(context, scope_request):
    scope = freeze(scope_request, context)
    before = scope.as_payload()
    scope_request["windows"][0]["start"] = "changed"
    scope_request["filters"]["region_ids"].clear()
    scope.as_payload()["filters"]["region_ids"].clear()
    assert scope.as_payload() == before
    with pytest.raises(FrozenInstanceError):
        scope.domain_id = "other"
    with pytest.raises(FrozenInstanceError):
        scope.windows[0].start = "other"
    with pytest.raises(TypeError):
        ScopeSpec()
    with pytest.raises(TypeError):
        replace(scope, domain_id="other")


@pytest.mark.parametrize("stamp", [
    "2026-09-23T00:00:00", "2026-09-23T00:00:00-00:00", "2026-09-23T00:00:60Z",
    "2026-09-23T00:00:00.0000001Z", "2026-02-30T00:00:00Z", "2026-09-23T00:00:00+00:60",
    "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00",
])
def test_rejects_invalid_explicit_offset_and_utc_range(context, scope_request, stamp):
    assert_error(lambda: freeze(scope_request | {"as_of": stamp}, context), 400, "as_of")


@pytest.mark.parametrize("kind", ["one", "equal", "backwards", "reversed", "extra", "nested_current"])
def test_rejects_invalid_window_structure_and_order(context, scope_request, kind):
    baseline, current = scope_request["windows"]
    invalid_windows = {
        "one": [baseline],
        "equal": [baseline | {"end": baseline["start"]}, current],
        "backwards": [baseline | {"start": current["end"]}, current],
        "reversed": [current, baseline],
        "extra": [baseline | {"source": "caller"}, current],
        "nested_current": [baseline | {"end": current["end"]}, current],
    }
    assert_error(lambda: freeze(scope_request | {"windows": invalid_windows[kind]}, context), 400)


@pytest.mark.parametrize(("field", "value"), [
    ("domain_id", "sample"), ("snapshot_id", "sample"), ("metric_id", "event_rate"),
    ("metric_version", "other"), ("horizon_seconds", True), ("horizon_seconds", 0),
    ("business_timezone", "unknown/zone"), ("dimensions", ["category", "category"]),
    ("dimensions", ["category", "unregistered"]), ("dimensions", "category"),
])
def test_rejects_bad_scope_fields(context, scope_request, field, value):
    assert_error(lambda: freeze(scope_request | {field: value}, context), 400)


@pytest.mark.parametrize("filters", [
    {}, {"region_ids": ["region_northwest", "region_southeast"]},
    {"region_ids": ["西北"]}, {"region_ids": ["region_northwest"], "override": True},
])
def test_rejects_invalid_filter_shape(context, scope_request, filters):
    assert_error(lambda: freeze(scope_request | {"filters": filters}, context), 400)


def test_all_regions_requires_entitlement_and_explicit_default(context, scope_request):
    with_no_filter = {key: value for key, value in scope_request.items() if key != "filters"}
    assert_error(lambda: freeze(with_no_filter, context), 400, "filters")
    whole = replace(context, default_all_regions=True)
    assert freeze(with_no_filter, whole).region_ids == ()
    restricted = replace(whole, snapshots=(replace(whole.snapshots[0], allowed_regions={"region_northwest"}),))
    assert freeze(scope_request, restricted).region_ids == ("region_northwest",)
    assert_error(lambda: freeze(with_no_filter, restricted), 403)
    assert_error(lambda: freeze(scope_request | {"filters": {"region_ids": []}}, restricted), 403)


def test_maturity_and_watermark_decisions_are_deferred(context, scope_request):
    stale = replace(context.snapshots[0], refunds_through="2026-09-01T00:00:00Z")
    scope = freeze(scope_request | {"as_of": "2026-09-15T00:00:00Z"}, replace(context, snapshots=(stale,)))
    assert scope.as_of == "2026-09-15T00:00:00.000000Z"
    assert scope.refunds_through == "2026-09-01T00:00:00.000000Z"


@pytest.mark.parametrize(("template", "dimension"), [
    ("cohort_totals", None), ("cohort_by_dimension", "category"), ("registered_quality_summary", None),
])
def test_query_wire_shape_and_inherited_scope(context, scope_request, template, dimension):
    scope = freeze(scope_request, context)
    request = {"template_id": template, "scope_hash": scope.scope_hash}
    if dimension:
        request["dimension"] = dimension
    query = build_query_spec(request, scope=scope, authorization=context)
    assert query.as_payload() == request
    assert query.scope is scope
    assert query.database == context.database
    expected = request.copy()
    request["template_id"] = "unregistered"
    query.as_payload()["scope_hash"] = "0" * 64
    assert query.as_payload() == expected
    with pytest.raises(FrozenInstanceError):
        query.dimension = "region"
    with pytest.raises(TypeError):
        QuerySpec()
    with pytest.raises(TypeError):
        replace(query, template_id="unknown")


@pytest.mark.parametrize("changes", [
    {"template_id": "unregistered"}, {"scope_hash": "z" * 64}, {"scope_hash": "0" * 64},
    {"dimension": ["category", "channel"]}, {"dimension": "region"}, {"dimension": "unregistered"},
    {"dimension": None}, {"template_id": "cohort_totals", "dimension": "category"},
    {"template_id": "registered_quality_summary", "dimension": "category"}, {"candidate_sql": "SELECT 1"},
    {"table_name": "orders"}, {"metric_id": REFUND_RATE_METRIC}, {"filters": {"region_ids": []}},
    {"windows": []}, {"role": "user_claimed"}, {"view_schema": "user_claimed"},
])
def test_rejects_illegal_query_spec(context, scope_request, changes):
    scope = freeze(scope_request, context)
    request = {"template_id": "cohort_by_dimension", "scope_hash": scope.scope_hash, "dimension": "category"}
    assert_error(lambda: build_query_spec(request | changes, scope=scope, authorization=context), 400)


@pytest.mark.parametrize("field", ["template_id", "scope_hash", "dimension"])
def test_query_fields_accept_only_plain_strings(context, scope_request, field):
    class WrappedString(str):
        pass

    scope = freeze(scope_request, context)
    request = {"template_id": "cohort_by_dimension", "scope_hash": scope.scope_hash, "dimension": "category"}
    request[field] = WrappedString(request[field])
    assert_error(lambda: build_query_spec(request, scope=scope, authorization=context), 400, field)


def test_query_requires_a_frozen_object_and_grouped_template_requires_dimension(context, scope_request):
    scope = freeze(scope_request, context)
    request = {"template_id": "cohort_by_dimension", "scope_hash": scope.scope_hash}
    assert_error(lambda: build_query_spec(request, scope=scope, authorization=context), 400, "dimension")
    assert_error(
        lambda: build_query_spec(request | {"dimension": "category"}, scope=scope.as_payload(), authorization=context),
        400, "scope",
    )
