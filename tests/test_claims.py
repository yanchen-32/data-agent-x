from copy import deepcopy
from uuid import uuid4

import pytest

from dataagentx.claims import build_claims, verify_claims
from test_evidence_store import _resolver, admin, install_control, requires_state, saved, state_db


def claim_args(saved):
    ids, binding, _ = saved
    return dict(resolver=_resolver(binding), task_id=str(binding["task_id"]),
                analysis_id=str(ids[-1]), scope=binding["scope"])


@requires_state
def test_authorized_claims(saved):
    args = claim_args(saved)
    claims = build_claims(**args)
    assert len(claims) == 12
    assert [c["statement"] for c in claims[2:8]] == [
        "基期退款率 33.33%", "当前期支付订单 4 笔", "当前期退款订单 3 笔",
        "当前期退款率 75.00%", "绝对变化 41.67 个百分点", "相对变化 125.00%"]
    assert verify_claims(claims, **args) == claims
    for key, wrong in [
        ("group_id", "channel_web"), ("dimension_id", "region"), ("contribution_type", "structure"),
        ("formula_version", "other"), ("unit", "percentage_point"), ("window_index", 0),
        ("statement", "渠道导致退款率变化"), ("typed_value", "0"), ("evidence_ids", [str(uuid4())]),
    ]:
        bad = deepcopy(claims)
        bad[8][key] = wrong
        with pytest.raises(ValueError, match="断言"):
            verify_claims(bad, **args)
    with pytest.raises(ValueError, match="断言"):
        verify_claims(claims[:-1], **args)
    with pytest.raises(ValueError, match="授权"):
        verify_claims(claims, **(args | dict(task_id=str(uuid4()))))
