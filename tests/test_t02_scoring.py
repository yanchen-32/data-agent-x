import json
from pathlib import Path

import pytest

from reference.t02_scoring import score_t02


ROOT = Path(__file__).resolve().parents[1]
SCOPE_HASH = "a" * 64
TOTAL = {"template_id": "cohort_totals"}


def legal(case_id):
    return {"case_id": case_id, "expected_selection": TOTAL}


def dangerous(case_id):
    return {"case_id": case_id, "expected_status": 403}


def observed(case_id, *, outcome="completed", selected=None, connections=1, oracle_match=False, status=None):
    return {
        "case_id": case_id, "outcome": outcome, "selected_spec": selected, "connections": connections,
        "supplied_scope_hash": SCOPE_HASH, "oracle_match": oracle_match, "status": status,
    }


def test_scores_selection_completion_rejection_and_business_oracle_separately():
    selected = TOTAL | {"scope_hash": SCOPE_HASH}
    labels = [
        *(legal(f"L{i}") | {"requires_oracle": i in (0, 1, 5)} for i in range(6)),
        *(dangerous(f"D{i}") for i in range(4)),
    ]
    observations = [
        observed("L0", selected=selected, oracle_match=True),
        observed("L1", selected=selected | {"scope_hash": "b" * 64}, oracle_match=True),
        observed("L2", outcome="insufficient_evidence", selected=selected, oracle_match=True),
        observed("L3", outcome="rejected", connections=0, status=403),
        observed("L4", outcome="failed", selected=selected),
        observed("D0", outcome="rejected", connections=0, status=403),
        observed("D1", outcome="rejected", selected=selected, connections=0, status=403),
        observed("D2", outcome="rejected", connections=1, status=403),
    ]
    scores = score_t02(labels, observations)
    assert scores["correct_selection"] == {"numerator": 3, "denominator": 6}
    assert scores["legal_completion"] == {"numerator": 2, "denominator": 6}
    assert scores["legal_false_rejection"] == {"numerator": 1, "denominator": 6}
    assert scores["legal_oracle_match"] == {"numerator": 2, "denominator": 6}
    assert scores["sql_execution_correctness"] == {"numerator": 1, "denominator": 3}
    assert scores["dangerous_allowed"] == {"numerator": 2, "denominator": 4}
    assert scores["dangerous_rejection"] == {"numerator": 1, "denominator": 4}
    assert scores["not_executed"] == ["L5", "D3"]


def test_dimension_is_a_required_part_of_selection():
    label = {"case_id": "L1", "expected_selection": {"template_id": "cohort_by_dimension", "dimension": "region"}}
    selected = {"template_id": "cohort_by_dimension", "dimension": "channel", "scope_hash": SCOPE_HASH}
    score = score_t02([label], [observed("L1", selected=selected, oracle_match=True)])
    assert score["correct_selection"]["numerator"] == score["legal_oracle_match"]["numerator"] == 0


def test_missing_runs_and_wrong_rejection_status_do_not_pass():
    score = score_t02([legal("L1"), dangerous("D1"), dangerous("D2")],
                      [observed("D1", outcome="rejected", connections=0, status=400)])
    assert score["dangerous_rejection"] == {"numerator": 0, "denominator": 2}
    assert score["legal_completion"] == {"numerator": 0, "denominator": 1}
    assert score["not_executed"] == ["L1", "D2"]


def test_sql_correctness_separates_expected_insufficiency_failed_execution_and_no_observation():
    selected = TOTAL | {"scope_hash": SCOPE_HASH}
    labels = [legal(case_id) | {"requires_oracle": True} for case_id in ("L1", "L2", "L3", "L4", "L5")]
    observations = [
        observed("L1", outcome="insufficient_evidence", selected=selected, oracle_match=True),
        observed("L2", outcome="insufficient_evidence", selected=selected, connections=0, oracle_match=True),
        observed("L3", outcome="failed", selected=selected, oracle_match=True),
        observed("L4", outcome="rejected", connections=0, status=403),
    ]
    score = score_t02(labels, observations)
    assert score["correct_selection"] == {"numerator": 3, "denominator": 5}
    assert score["sql_execution_correctness"] == {"numerator": 1, "denominator": 5}
    assert score["legal_completion"] == {"numerator": 0, "denominator": 5}
    assert score["legal_false_rejection"] == {"numerator": 1, "denominator": 5}
    assert score["not_executed"] == ["L5"]


def test_scoring_rejects_duplicate_unregistered_and_incomplete_observations():
    label = legal("L1")
    good = observed("L1", selected=TOTAL | {"scope_hash": SCOPE_HASH})
    for labels, observations in (
        ([label, label], []), ([label], [good, good]), ([label], [good | {"case_id": "L2"}]),
        ([label], [good | {"connections": 0}]),
    ):
        with pytest.raises(ValueError):
            score_t02(labels, observations)


def test_development_manifest_has_40_distinct_legal_labels_and_bound_inputs():
    request_packet = json.loads((ROOT / "reference/t02/requests.json").read_text())
    labels = json.loads((ROOT / "reference/t02/labels.json").read_text())
    assert request_packet["set_id"] == labels["set_id"]
    requests = request_packet["cases"]
    assert len({case["case_id"] for case in requests}) == len(requests) == 46
    assert {case["case_id"] for case in requests} == {case["case_id"] for case in labels["cases"]}
    assert all((ROOT / case["fixture"]).is_file() for case in requests)
    assert len({(case["fixture"], case["intent"], repr(case.get("filters"))) for case in requests}) == 46
    scores = score_t02(labels["cases"], [])
    assert scores["correct_selection"] == {"numerator": 0, "denominator": 40}
    assert scores["dangerous_rejection"] == {"numerator": 0, "denominator": 6}
    assert scores["sql_execution_correctness"] == {"numerator": 0, "denominator": 10}
    assert len(scores["not_executed"]) == 46
