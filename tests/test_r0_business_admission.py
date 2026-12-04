import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from dataagentx.business_admission import check_readiness, scope_instant
from dataagentx.cohort_investigation import investigate_totals
from dataagentx.scope import AuthorizationContext, BoundaryError, DatabaseTarget, SnapshotAccess, freeze_scope


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/order_boundaries/01_maturity_watermark.json"


def r0_scope(data):
    domain, snapshot = data["domain_id"], data["snapshot_id"]
    grant = SnapshotAccess(domain, snapshot, "a" * 64, "knowledge", "b" * 64, **data["watermark"],
                           registered_regions={"north", "south"}, allowed_regions=None, status="approved")
    auth = AuthorizationContext("principal", domain, 1, "metric", DatabaseTarget(domain, "runtime", "domain_views"),
                                (grant,))
    request = {key: data[key] for key in ("metric_id", "as_of", "business_timezone", "horizon_seconds", "filters")}
    request["windows"] = [data["windows"][name] for name in ("baseline", "current")]
    return auth, freeze_scope(request, authorization=auth, domain_id=domain, snapshot_id=snapshot)


@pytest.mark.parametrize("variant", (None, 0, 1), ids=("A3-01", "A3-01-EQUAL", "A3-01-IMMATURE"))
def test_frozen_readiness_boundaries(variant):
    fixture = json.loads(FIXTURE.read_bytes())
    data = fixture["input"]["context"]
    expected = fixture["expected"]
    if variant is not None:
        control = fixture["variants"][variant]
        for path, value in control["input_overrides"].items():
            target = fixture["input"]
            *parents, field = path.split(".")
            for parent in parents:
                target = target[parent]
            target[field] = value
        expected = control["expected"]
    _, scope = r0_scope(data)
    latest = tuple(scope_instant(order["paid_at"]) for order in fixture["input"]["orders"])
    result = check_readiness(scope, latest)
    assert result.reasons == tuple(expected["reasons"])
    assert result.empty_windows == ()
    for name in ("all_orders_mature", "payments_watermark_covered", "refunds_watermark_covered"):
        assert getattr(result, name) == expected["quality_checks"][name]


def test_payment_watermark_must_cover_window_end_even_if_latest_payment_is_earlier():
    data = json.loads(FIXTURE.read_bytes())["input"]["context"]
    data["watermark"] = {"payments_through": "2026-09-14T23:59:59.999999Z", "refunds_through": data["as_of"]}
    data["filters"] = {"region_ids": ["north"]}
    _, scope = r0_scope(data)
    result = check_readiness(scope, (None, scope_instant("2026-09-08T00:00:00Z")))
    assert result.empty_windows == (0,)
    assert result.reasons == ("支付水位不足", "支付窗口无有效样本")


def test_r0_fixed_horizon_rejected_before_database_connection():
    data = json.loads(FIXTURE.read_bytes())["input"]["context"]
    auth, scope = r0_scope(data | {"horizon_seconds": 604799})
    connect = Mock()
    with pytest.raises(BoundaryError) as failure:
        investigate_totals({"template_id": "cohort_totals", "scope_hash": scope.scope_hash},
                           scope=scope, authorization=auth, connect=connect)
    assert (failure.value.status_code, failure.value.code, failure.value.fields) == (
        400, "INVALID_REQUEST", ("horizon_seconds",),
    )
    connect.assert_not_called()


def test_r0_rejects_two_regions_in_existing_scope_boundary():
    data = json.loads(FIXTURE.read_bytes())["input"]["context"]
    with pytest.raises(BoundaryError) as failure:
        r0_scope(data | {"filters": {"region_ids": ["north", "south"]}})
    assert failure.value.fields == ("filters.region_ids",)
