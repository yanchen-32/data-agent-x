"""核对三条联调链路与隔离的初验失败记录。只使用归档，不派发新请求。"""

import json

import pytest

from dataagentx.evidence_store import fingerprint
from reference.g3.luna.verify_flows import load, verify


def test_only_ten_agent_turns_and_one_injection_in_final_set():
    flows = [load(key) for key in ("C01", "C02", "C03")]
    ids = [c["call_id"] for row in flows for c in row["calls"]]
    assert len(set(ids)) == len(ids) == 24
    assert [sum(t["source"] == "gpt-6-luna" for t in row["turns"]) for row in flows] == [6, 2, 2]
    assert [r["budget"]["model_calls_sent"] for r in flows] == [6, 3, 2]
    assert [r["claims"] for r in flows] == [25, 9, 0]
    old = load("C03_initial")
    assert old["task_id"] != flows[-1]["task_id"] and "verification" not in old
    with pytest.raises(ValueError, match="初验"):
        verify(old)
    with pytest.raises(ValueError, match="初验"):
        verify(flows[-1], initial=True)


@pytest.mark.parametrize(
    "case,change,reason",
    [
        ("C01", lambda r: r["calls"][2].update(call_id=r["task_id"]), "本轮调用"),
        ("C01", lambda r: r["turns"][1].update(request_hash="a" * 64), "本轮调用"),
        ("C01", lambda r: r["turns"][0]["context"]["scope"].update(horizon_seconds=1), "口径"),
        ("C01", lambda r: r["turns"].pop(), "轮次"),
        ("C01", lambda r: r["refs"].reverse(), "引用"),
        ("C01", lambda r: r["verification"]["oracle"].update(delta="0"), "业务对照"),
        ("C02", lambda r: r["turns"][0].update(source="gpt-6-luna"), "注入"),
        ("C02", lambda r: r["turns"][1]["context"].update(feedback=None), "修正反馈"),
        ("C02", lambda r: r["budget"].update(input_tokens_unknown_reserved=0), "账本"),
        ("C02", lambda r: r["calls"][2].update(usage="known"), "本轮调用"),
        ("C02", lambda r: r.update(task_id=r["refs"][0]), "原始观测"),
        ("C03", lambda r: r.update(claims=1), "截断"),
        ("C03", lambda r: r["verification"].update(probe_rows=1000), "探针"),
    ],
)
def test_reject_changed_observation(case, change, reason):
    row = load(case)
    change(row)
    with pytest.raises(ValueError, match=reason):
        verify(row)


def test_reject_wrong_group_reference_even_with_recomputed_reply_hash():
    row = load("C01")
    turn = row["turns"][3]
    action = json.loads(turn["text"])
    action["input_evidence_ids"][1] = row["refs"][2]
    action["arguments"]["query_evidence_ids"][1] = row["refs"][2]
    turn["text"] = json.dumps(action)
    turn["reply_hash"] = fingerprint(turn["text"])
    with pytest.raises(ValueError, match="分析引用"):
        verify(row)
