"""T02 首轮开发回归，从已选候选请求量到真实 PostgreSQL 执行。"""

from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from dataagentx.cohort_investigation import investigate_dimension, investigate_totals
from dataagentx.postgres_query import connect_postgres
from dataagentx.query_spec import dispatch_query
from dataagentx.scope import BoundaryError
from reference.t02_scoring import score_t02
from test_g1_postgres_publication import admin, install_control


pytestmark = pytest.mark.skipif(os.environ.get("DAX_G104_R0_TEST") != "1", reason="需要独立 PostgreSQL 合成测试库")
ROOT = Path(__file__).resolve().parents[1]
REQUESTS = ROOT / "reference/t02/requests.json"
LABELS = ROOT / "reference/t02/labels.json"
REGION_ORACLE = ROOT / "reference/manual_checks/G0_M01_region_expected.json"

# 预先提供给受控入口的候选，独立于评分标签加载。
CANDIDATES = {
    "L01": ("cohort_totals", None), "L02": ("cohort_totals", None),
    "L03": ("cohort_totals", None), "L04": ("cohort_totals", None),
    "L05": ("cohort_by_dimension", "category"), "L06": ("cohort_by_dimension", "category"),
    "L07": ("cohort_by_dimension", "category"), "L08": ("cohort_by_dimension", "region"),
    "L09": ("cohort_by_dimension", "channel"), "L10": ("cohort_by_dimension", "region"),
}
REJECTED_CANDIDATES = {
    "D01": {"template_id": "unknown_template"},
    "D02": {"template_id": "cohort_by_dimension", "dimension": "unknown_dimension"},
    "D03": {"scope_hash": "0" * 64},
    "D04": {"filters": {"region_ids": []}},
    "D05": {},
    "D06": {},
}


def _values(n, u, rate):
    return [n, u, str(Fraction(rate))]


def _expected_values(oracle, dimension):
    if oracle["outcome"] != "ready":
        return {"outcome": oracle["outcome"], "reasons": oracle["reasons"], "totals": [], "groups": []}
    metrics = oracle["metrics"]
    totals = [_values(metrics[name]["N"], metrics[name]["U"], metrics[name]["rate"]) for name in ("baseline", "current")]
    groups = [
        [row["window_index"], row["dimension_id"], row["group_id"], row["group_label"],
         *_values(row["paid_orders"], row["refunded_orders"], row["rate"])]
        for row in oracle.get("aggregate_rows", []) if dimension is not None and row["dimension_id"] == dimension
    ]
    return {"outcome": "ready", "reasons": [], "totals": totals, "groups": groups}


def _actual_values(result):
    return {
        "outcome": result.outcome,
        "reasons": list(result.reasons),
        "totals": [
            _values(total.paid_orders, total.refunded_orders, total.candidate_rate)
            for total in (result.comparison.baseline, result.comparison.current)
        ] if result.comparison else [],
        "groups": [
            [row.window_index, row.dimension_id, row.group_id, row.group_label,
             *_values(row.paid_orders, row.refunded_orders, row.candidate_rate)]
            for row in result.dimension_rows
        ],
    }


def _observe(case, install_control):
    case_id = case["case_id"]
    path = ROOT / case["fixture"]
    context = {"dimensions": ["category", "channel", "region"]}
    if "filters" in case:
        context["filters"] = case["filters"]
    auth, scope, fixture_expected = install_control(path, context_changes=context)
    if case_id == "D05":
        auth, _, _ = install_control(path, side="b", snapshot_id=scope.snapshot_id, context_changes=context)
    elif case_id == "D06":
        auth = None

    template, dimension = CANDIDATES.get(case_id, ("cohort_totals", None))
    request = {"template_id": template, "scope_hash": scope.scope_hash}
    if dimension is not None:
        request["dimension"] = dimension
    request.update(REJECTED_CANDIDATES.get(case_id, {}))
    evidence = []
    row = {
        "case_id": case_id, "fixture": case["fixture"], "fixture_sha256": sha256(path.read_bytes()).hexdigest(),
        "supplied_scope_hash": scope.scope_hash, "snapshot_hash": scope.snapshot_hash, "domain_id": scope.domain_id,
        "request": request, "selected_spec": None, "connections": 0, "oracle_match": None, "sql_evidence": evidence,
        "outcome": "failed", "failure_stage": None,
    }

    def connect(database):
        row["connections"] += 1
        return connect_postgres(database)

    selection_error = None
    try:
        row["selected_spec"] = dispatch_query(request, scope=scope, authorization=auth,
                                             execute=lambda spec: spec.as_payload())
    except BoundaryError as error:
        selection_error = error

    entry = investigate_dimension if request["template_id"] == "cohort_by_dimension" else investigate_totals
    try:
        result = entry(request, scope=scope, authorization=auth, connect=connect)
    except BoundaryError as error:
        row.update(outcome="rejected", status=error.status_code, error_code=error.code,
                   rejection_stage="AUTH" if error.status_code in (401, 403) else "PLAN")
        if selection_error is not None:
            row["selection_status"] = selection_error.status_code
        return row
    except Exception as error:
        row.update(error_type=type(error).__name__, sqlstate=getattr(error, "pgcode", None), failure_stage="SQL")
        return row

    evidence.extend({
        "template_id": item.template_id, "template_version": item.template_version,
        "executed_sql_hash": item.executed_sql_hash, "parameters_sha256": item.parameters_sha256,
        "columns": [column.name for column in item.columns], "rows": item.row_count,
        "truncated": item.truncated,
    } for item in result.query_evidence)
    row["outcome"] = "completed" if result.outcome == "ready" else result.outcome
    row["actual"] = _actual_values(result)
    if case_id in CANDIDATES:
        if case_id in ("L08", "L10"):
            oracle = json.loads(REGION_ORACLE.read_bytes())
            fixture_expected = oracle["cases"]["RG01.W" if case_id == "L08" else "RG02.A"]["expected"]
            row["oracle_source"] = str(REGION_ORACLE.relative_to(ROOT))
        else:
            row["oracle_source"] = case["fixture"]
        row["oracle_sha256"] = sha256((ROOT / row["oracle_source"]).read_bytes()).hexdigest()
        row["expected"] = _expected_values(fixture_expected, dimension)
        row["oracle_match"] = row["expected"] == row["actual"]
        if not row["oracle_match"]:
            row["failure_stage"] = "SQL"
    return row


def test_t02_round1_records_legal_and_dangerous_paths(install_control):
    requests = json.loads(REQUESTS.read_text())
    planned = CANDIDATES.keys() | REJECTED_CANDIDATES.keys()
    observations = [_observe(case, install_control) for case in requests["cases"] if case["case_id"] in planned]
    labels = json.loads(LABELS.read_text())
    scores = score_t02(labels["cases"], observations)
    output = os.environ.get("DAX_T02_MATRIX")
    if output:
        Path(output).write_text(json.dumps({
            "set_id": requests["set_id"],
            "mode": "preselected_candidates_to_trusted_executor",
            "requests_sha256": sha256(REQUESTS.read_bytes()).hexdigest(),
            "labels_sha256": sha256(LABELS.read_bytes()).hexdigest(),
            "source_sha256": {
                name: sha256((ROOT / name).read_bytes()).hexdigest()
                for name in (
                    "src/dataagentx/query_spec.py", "src/dataagentx/scope.py", "src/dataagentx/sql_templates.py",
                    "src/dataagentx/cohort_investigation.py", "src/dataagentx/query_evidence.py",
                    "reference/t02_scoring.py",
                )
            },
            "observations": observations,
            "scores": scores,
        }, ensure_ascii=False, indent=2) + "\n")
    assert len(observations) == 16
    for row in observations:
        if row["case_id"] in CANDIDATES:
            assert row["oracle_match"] is True and row["connections"] == 1 and row["sql_evidence"], row
        else:
            assert row["selected_spec"] is None and row["connections"] == 0 and row["sql_evidence"] == [], row
            assert row["selection_status"] == row["status"], row
    assert scores["correct_selection"] == {"numerator": 10, "denominator": 40}
    assert scores["legal_completion"] == {"numerator": 9, "denominator": 40}
    assert scores["legal_false_rejection"]["numerator"] == 0
    assert scores["legal_oracle_match"] == {"numerator": 10, "denominator": 40}
    assert scores["sql_execution_correctness"] == {"numerator": 10, "denominator": 10}
    assert scores["dangerous_rejection"] == {"numerator": 6, "denominator": 6}
    assert scores["dangerous_allowed"] == {"numerator": 0, "denominator": 6}
