"""T02 待执行登记的独立 Oracle 与真实 PostgreSQL 观测。"""

import json
import os
from pathlib import Path

import pytest

from reference.t02_scoring import score_t02
from test_t02_postgres_extension import (
    DIMENSIONS, EXTENSION_MODE, QUALITY, REFERENCES, ROUND1, _digests, _execute, _quality_oracle, _without_duplicate,
)
from test_t02_postgres_round1 import LABELS, REQUESTS, ROOT, _expected_values, admin, install_control


PLAN = ROOT / "reference/t02/remaining_execution_plan.json"
EXTENSION = ROOT / "reference/t02/extension_observations.json"
REMAINING_IDS = {"L13", *(f"L{index}" for index in range(18, 35)), "L36", "L37"}
CASES_REQUIRING_NORMALIZED_CONTROL = {"L18", "L36", "L37"}


def _documents():
    return tuple(json.loads(path.read_text()) for path in (REQUESTS, LABELS, ROUND1, EXTENSION, PLAN))


def _expected_quality(fixture):
    missing = fixture["expected"].get("missing_product_joins", [])
    if missing:
        return {"complete": False, "issues": [
            ["MISSING_PRODUCT_JOIN", "orders", row["order_id"], [row["source_row_id"]]] for row in missing
        ]}
    return _quality_oracle(fixture)


def _oracle(case):
    source = ROOT / case["fixture"]
    fixture = json.loads(source.read_bytes())
    expected = fixture["expected"]
    sources = [source]
    if case["execution_class"] == "quality_summary":
        return _expected_quality(fixture), _digests(sources)

    dimension = case.get("dimension")
    if "dimension_reference" in case:
        independent = REFERENCES[dimension](fixture["input"])
        assert _expected_values(independent, None) == _expected_values(expected, None)
        expected = expected | {"aggregate_rows": independent["aggregate_rows"]}
        sources.extend((ROOT / case["dimension_reference"], ROOT / "reference/cohort.py"))
    projected = _expected_values(expected, dimension)
    if projected["outcome"] == "blocked_by_quality":
        projected["quality"] = _expected_quality(fixture)
    return projected, _digests(sources)


def test_remaining_plan_covers_each_unobserved_id_and_uses_independent_oracles():
    requests, labels, round1, extension, plan = _documents()
    history = round1["observations"] + extension["observations"]
    assert len({item["case_id"] for item in history}) == len(history) == 26
    assert set(score_t02(labels["cases"], history)["not_executed"]) == REMAINING_IDS
    assert {item["case_id"] for item in plan["cases"]} == REMAINING_IDS
    assert len(plan["cases"]) == 20
    assert all(packet["set_id"] == plan["set_id"] for packet in (requests, labels, round1, extension))
    registered = {case["case_id"]: case for case in requests["cases"]}
    expectations = {case["case_id"]: case["expected_selection"] for case in labels["cases"] if "expected_selection" in case}
    for case in plan["cases"]:
        case_id = case["case_id"]
        label = expectations[case_id]
        assert case["template_id"] == label["template_id"] and case.get("dimension") == label.get("dimension")
        assert case["fixture"] == registered[case_id]["fixture"] and case["oracle_pointer"] == "/expected"
        expected, sources = _oracle(case)
        assert case["fixture"] in sources
        if case["template_id"] == QUALITY:
            assert case["execution_class"] == "quality_summary" and "complete" in expected
        else:
            kind = "aggregate" if expected["outcome"] == "ready" else expected["outcome"]
            assert case["execution_class"] == kind
            if case.get("dimension") and kind == "aggregate":
                assert expected["groups"] and case["dimension_reference"] in sources


def _without_missing_product(data):
    bad_order = "J10-C2"
    data["orders"] = [row for row in data["orders"] if row["order_id"] != bad_order]
    data["refunds"] = [row for row in data["refunds"] if row["order_id"] != bad_order]
    return data


def _observe(case, scopes, install_control):
    source = ROOT / case["fixture"]
    case_id = case["case_id"]
    row = {
        "case_id": case_id, "fixture": case["fixture"], "execution_class": case["execution_class"],
        "selected_spec": None, "connections": 0, "oracle_match": False,
        "supplied_scope_hash": None, "outcome": "failed",
    }
    stage = "ORACLE"
    try:
        expected, sources = _oracle(case)
        row.update(expected=expected, oracle_sources=sources)
        stage = "SNAPSHOT"
        if source not in scopes:
            if case_id == "L18":
                normalized = _without_duplicate
            elif case_id in ("L36", "L37"):
                normalized = _without_missing_product
            else:
                normalized = None
            assert (normalized is not None) == (case_id in CASES_REQUIRING_NORMALIZED_CONTROL)
            scopes[source] = install_control(source, context_changes={"dimensions": DIMENSIONS}, normalized=normalized)[:2]
        auth, scope = scopes[source]
        request = {"template_id": case["template_id"], "scope_hash": scope.scope_hash}
        if "dimension" in case:
            request["dimension"] = case["dimension"]
        row.update(supplied_scope_hash=scope.scope_hash, snapshot_id=scope.snapshot_id,
                   snapshot_hash=scope.snapshot_hash, domain_id=scope.domain_id, request=request)
        stage = "EXECUTION"
        result = _execute(request, scope, auth, trace=row)
        row.pop("executed_sql_hashes", None)
        row.update(result, oracle_match=expected == result["actual"])
        if not row["oracle_match"]:
            row["failure_stage"] = "ORACLE_COMPARISON"
    except Exception as error:
        row.update(failure_stage=stage, error_type=type(error).__name__)
    return row


@pytest.mark.skipif(os.environ.get("DAX_G104_R0_TEST") != "1", reason="需要独立 PostgreSQL 合成测试库")
def test_t02_remaining_postgres_observations_and_cumulative_score(install_control):
    _, labels, round1, extension, plan = _documents()
    scopes = {}
    observations = [_observe(case, scopes, install_control) for case in plan["cases"]]

    assert score_t02(labels["cases"], round1["observations"]) == round1["scores"]
    first_ids = set(extension["new_oracle_case_ids"])
    first_labels = [case | {"requires_oracle": True} if case["case_id"] in first_ids else case for case in labels["cases"]]
    existing = round1["observations"] + extension["observations"]
    previous_score = score_t02(first_labels, existing)
    assert previous_score.pop("correct_selection") == extension["cumulative_preselected_spec_binding"]
    assert previous_score == extension["cumulative_execution_scores"]

    execution_labels = [
        case | {"requires_oracle": True} if case["case_id"] in REMAINING_IDS else case for case in first_labels
    ]
    scores = score_t02(execution_labels, existing + observations)
    spec_binding = scores.pop("correct_selection")
    failures = [row["case_id"] for row in observations if not row["oracle_match"]]
    matrix = {
        "set_id": plan["set_id"], "mode": EXTENSION_MODE, "formal_selection_scored": False,
        "inputs_sha256": _digests([REQUESTS, LABELS, ROUND1, EXTENSION, PLAN]),
        "new_oracle_case_ids": [row["case_id"] for row in observations],
        "observations": observations, "failed_case_ids": failures,
        "cumulative_preselected_spec_binding": spec_binding, "cumulative_execution_scores": scores,
    }
    output = os.environ.get("DAX_T02_REMAINING_MATRIX")
    if output:
        Path(output).write_text(json.dumps(matrix, ensure_ascii=False, indent=2) + "\n")

    assert not failures, [row for row in observations if row["case_id"] in failures]
    assert scores["executed"] == 46 and scores["not_executed"] == []
    assert scores["sql_execution_correctness"] == {"numerator": 40, "denominator": 40}
    assert spec_binding == {"numerator": 40, "denominator": 40}
    assert scores["legal_completion"] == {"numerator": 34, "denominator": 40}
    assert scores["legal_false_rejection"] == {"numerator": 0, "denominator": 40}
    assert scores["dangerous_allowed"] == {"numerator": 0, "denominator": 6}
    assert scores["dangerous_rejection"] == {"numerator": 6, "denominator": 6}
    for row in observations:
        assert row["connections"] == 1 and row["sql_evidence"]
        if row["execution_class"] == "blocked_by_quality":
            assert row["outcome"] == "blocked_by_quality"
            assert row["actual"]["totals"] == row["actual"]["groups"] == []
            evidence, = row["sql_evidence"]
            assert evidence["stage"] == "quality_gate" and not evidence["aggregate_sql_executed"]
