"""HTTP 调查的结构化口径、登记范围及澄清答案。"""

from zoneinfo import ZoneInfo

from .business_admission import R0_HORIZON_SECONDS
from .http_contract import validate
from .scope import (
    REFUND_RATE_METRIC,
    SCOPE_OPTIONAL,
    SCOPE_REQUIRED,
    _approved_snapshot,
    _authorize_regions,
    _windows,
    forbidden,
    freeze_scope,
    invalid,
    utc_instant,
)


def normalize(data):
    values = dict(data)
    if "windows" in values:
        values["windows"] = [w.as_payload() for w in _windows(values["windows"])]
    if "as_of" in values:
        values["as_of"] = utc_instant(values["as_of"], "as_of")
    if "dimensions" in values:
        values["dimensions"] = sorted(values["dimensions"])
    return values


def prepare(reader, data):
    auth = reader.auth
    scope_id = data.get("requested_scope_id", reader.default_scope)
    values = {}
    snapshot = None
    if scope_id is not None:
        if scope_id not in reader.scopes:
            raise forbidden()
        registered = reader.scopes[scope_id]
        snapshot = _approved_snapshot(auth, auth.domain_id, registered["snapshot_id"])
        defaults = registered.get("defaults", {})
        if defaults:
            validate("ClarificationAnswers", defaults)
            values.update(normalize(defaults))
    values.update({k: v for k, v in data.items() if k in SCOPE_REQUIRED | SCOPE_OPTIONAL})
    values.setdefault("horizon_seconds", R0_HORIZON_SECONDS)
    values.setdefault("business_timezone", "UTC")
    values.setdefault("dimensions", [])
    if auth.default_all_regions:
        values.setdefault("filters", {"region_ids": []})
    if values.get("metric_id", REFUND_RATE_METRIC) != REFUND_RATE_METRIC:
        raise invalid("指标未登记", "metric_id")
    if values.get("metric_version", auth.metric_version) != auth.metric_version:
        raise invalid("指标版本不匹配", "metric_version")
    if type(values["horizon_seconds"]) is not int or values["horizon_seconds"] != R0_HORIZON_SECONDS:
        raise invalid("观察期无效", "horizon_seconds")
    try:
        ZoneInfo(values["business_timezone"])
    except (KeyError, ValueError):
        raise invalid("业务时区无效", "business_timezone") from None
    if snapshot and "filters" in values:
        _authorize_regions(snapshot, tuple(values["filters"]["region_ids"]))
    missing = sorted((SCOPE_REQUIRED | {"filters"}) - values.keys())
    if not snapshot:
        missing.append("requested_scope_id")
    if missing:
        return None, missing
    return freeze_scope(
        values, authorization=auth, domain_id=auth.domain_id, snapshot_id=snapshot.snapshot_id
    ), []
