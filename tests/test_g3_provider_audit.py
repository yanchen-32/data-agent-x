"""只用合成单价、冻结配置与本地账本，不发模型请求。"""

from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timezone
from fractions import Fraction

import pytest

from dataagentx.agent_dispatch import recover_dispatch
from dataagentx.http_contract import BASELINE
from dataagentx.provider_audit import audit_run, preflight_provider
from dataagentx.runtime_accounting import dispatch, reserve, settle

BINDING = {
    "provider": "fixture",
    "model": "synthetic-v1",
    "budget_mode": "audited",
    "full_input_estimator": "完整序列化请求的 UTF-8 字节数除以 3 向上取整",
    "estimator_limitations": "不覆盖外部隐藏 Token，不能保证供应商账单上限",
    "max_output_tokens": 500,
    "usage_policy": "reported_or_reserved",
    "cancellation_policy": "local_abort_track_residual",
    "price_config_id": "synthetic-rates",
    "price_date": "2026-12-29",
    "currency": "USD",
    "input_per_million": "2.5",
    "output_per_million": "5",
    "max_calls": 10,
    "max_cost": "0.01",
}


def _call(outcome, usage=None, *, kind="model"):
    state = {"calls": [], "repairs": 0, "scope_hash": "a" * 64}
    now = 1, datetime(2026, 12, 29, tzinfo=timezone.utc)
    if kind == "tool":
        call = reserve(state, BASELINE["limits"], "quality.check")
    else:
        call = reserve(state, BASELINE["limits"], "planner", kind="model", estimate=100, cap=50)
    if outcome in ("reserved", "released"):
        call["outcome"] = outcome
    else:
        dispatch(call, now, 1)
        if outcome != "dispatched":
            settle(call, now, outcome, usage)
    return call


def _audit(calls, **limits):
    return audit_run(BINDING | limits, calls, next_estimate=100, next_cap=50)


def test_no_real_binding_by_default_and_no_missing_or_extra_fields():
    with pytest.raises(ValueError):
        preflight_provider(BASELINE["provider"]["real_binding"])
    for name in BINDING:
        with pytest.raises(ValueError):
            preflight_provider({k: v for k, v in BINDING.items() if k != name})
    with pytest.raises(ValueError) as error:
        preflight_provider(BINDING | {"credential": "forbidden-field"})
    assert "forbidden-field" not in str(error.value)
    original = BINDING.copy()
    config = preflight_provider(original)
    original["model"] = "later"
    assert config.model == "synthetic-v1" and config.price_date == date(2026, 12, 29)
    with pytest.raises(FrozenInstanceError):
        config.model = "later"


@pytest.mark.parametrize(
    "change",
    [
        {"provider": " "},
        {"model": None},
        {"full_input_estimator": ""},
        {"budget_mode": "strict_calibrated"},
        {"max_output_tokens": False},
        {"usage_policy": "assume_free"},
        {"cancellation_policy": "forget"},
        {"price_date": "2026-02-29"},
        {"currency": "usd"},
        {"input_per_million": 1.1},
        {"output_per_million": "-1"},
        {"max_calls": 0},
        {"max_cost": "0"},
        {"max_cost": "NaN"},
        {"max_cost": "1e6"},
    ],
)
def test_incomplete_or_ambiguous_configuration(change):
    with pytest.raises(ValueError):
        preflight_provider(BINDING | change)


def test_reconcile_each_state_and_reserve_unconfirmed_usage_exactly_once():
    restart = _call("reserved")
    restart["dispatch_window"] = {"opened_at": "2026-12-29T00:00:00Z", "deadline": "2026-12-29T00:00:01Z"}
    recover_dispatch(restart)
    calls = [
        _call("returned", (70, 30)),
        _call("error"),
        restart,
        _call("dispatched"),
        _call("reserved"),
        _call("released"),
        _call("returned", kind="tool"),
    ]
    original = deepcopy(calls)
    audit = _audit(iter(calls), max_cost="0.002825", max_calls=6)
    assert audit.sent_calls == 4 and audit.reserved_calls == 1 and audit.usage_status == "pending"
    assert audit.known_cost == Fraction(325, 1_000_000)
    assert audit.unknown_reserve == Fraction(1, 1000)
    assert audit.pending_reserve == audit.unsent_reserve == audit.next_reserve == Fraction(1, 2000)
    assert audit.stop_reason is None
    assert _audit(calls, max_calls=5).stop_reason == "RUN_CALL_LIMIT"
    assert (
        _audit(calls, max_cost="0.00282499999999999999999999999999999999").stop_reason == "RUN_COST_LIMIT"
    )
    assert calls == original


def test_retry_counts_and_run_limit_are_independent_of_single_task_limit():
    calls = [_call("error") for _ in range(9)]
    assert _audit(calls).sent_calls == 9
    assert _audit(calls).stop_reason is None
    assert _audit(calls + [_call("returned", (0, 0))]).stop_reason == "RUN_CALL_LIMIT"
    assert _audit(calls, max_output_tokens=49).stop_reason == "OUTPUT_CAP_UNSUPPORTED"


def test_conservative_policy_retains_margin_without_inflating_known_cost():
    calls = [_call("returned", (70, 30))]
    priced = _audit(calls, max_cost="0.0009")
    held = _audit(calls, max_cost="0.0009", usage_policy="always_reserved")
    assert priced.known_cost == held.known_cost == Fraction(325, 1_000_000)
    assert priced.stop_reason is None and priced.known_reserve_margin == 0
    assert held.known_reserve_margin == Fraction(175, 1_000_000)
    assert held.stop_reason == "RUN_COST_LIMIT"
    assert _audit(calls, max_cost="0.001", usage_policy="always_reserved").stop_reason is None


def test_iterator_reusing_a_row_cannot_overwrite_earlier_usage():
    def rows():
        row = _call("error")
        yield row
        row.update(_call("returned", (0, 0)))
        yield row

    audit = _audit(rows(), max_cost="0.000999")
    assert audit.known_cost == 0 and audit.unknown_reserve == Fraction(1, 2000)
    assert audit.stop_reason == "RUN_COST_LIMIT"


@pytest.mark.parametrize("actual", [(101, 0), (0, 51)])
def test_known_overrun_is_neither_dropped_nor_offset_by_unused_reservations(actual):
    audit = _audit([_call("returned", actual), _call("returned", (0, 0)), _call("abandoned")])
    assert audit.stop_reason == "ESTIMATE_EXCEEDED"
    assert audit.known_cost == Fraction(actual[0] + 2 * actual[1], 400_000)
    assert audit.unknown_reserve == Fraction(1, 2000)


def test_duplicate_or_inconsistent_records_are_not_scored():
    call = _call("returned", (1, 2))
    for invalid in (
        [call, call.copy()],
        [call | {"kind": "tool"}],
        [call | {"outcome": "released"}],
        [call | {"input": -1}],
        [call | {"output": True}],
        [call | {"usage": "unknown"}],
        [_call("reserved") | {"cap": 0}],
        [_call("dispatched") | {"usage": "not_sent"}],
        [{"kind": "model"}],
    ):
        with pytest.raises(ValueError):
            _audit(invalid)
    with pytest.raises(ValueError):
        audit_run(BINDING, [], next_estimate=1, next_cap=False)
