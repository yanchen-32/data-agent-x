"""T02 开发执行增量，固定候选直接进入受控 PostgreSQL 查询。"""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from dataagentx.cohort_investigation import investigate_dimension, investigate_totals
from dataagentx.quality_query import query_quality_summary
from dataagentx.query_spec import dispatch_query
from dataagentx.scope import freeze_scope
from reference.category_cohort import calculate_category_reference
from reference.channel_cohort import calculate_channel_reference
from reference.region_cohort import calculate_region_reference
from reference.t02_scoring import score_t02
from test_t02_postgres_round1 import (
    LABELS, REGION_ORACLE, REQUESTS, ROOT, _actual_values, _expected_values, admin, install_control,
)


pytestmark = pytest.mark.skipif(os.environ.get("DAX_G104_R0_TEST") != "1", reason="需要独立 PostgreSQL 合成测试库")
ROUND1 = ROOT / "reference/t02/round1_observations.json"
TOTAL = "cohort_totals"
DIMENSION = "cohort_by_dimension"
QUALITY = "registered_quality_summary"
CANDIDATES = {
    "L11": (TOTAL, None),
    "L12": (QUALITY, None),
    "L14": (DIMENSION, "category"),
    "L15": (DIMENSION, "region"),
    "L16": (DIMENSION, "channel"),
    "L17": (QUALITY, None),
    "L35": (QUALITY, None),
    "L38": (DIMENSION, "category"),
    "L39": (DIMENSION, "channel"),
    "L40": (TOTAL, None),
}
REFERENCES = {
    "category": calculate_category_reference,
    "region": calculate_region_reference,
    "channel": calculate_channel_reference,
}
OFFSET_CASES = {"L14", "L15", "L16"}
DIMENSIONS = ["category", "channel", "region"]
EXTENSION_MODE = "preselected_candidates_to_trusted_executor"


def _digests(paths):
    return {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in paths}


def _quality_oracle(fixture):
    groups = fixture["expected"].get("duplicate_order_groups", [])
    return {
        "complete": not groups,
        "issues": [
            ["DUPLICATE_ORDER_KEY", "orders", group["order_id"], group["source_row_ids"]] for group in groups
        ],
    }


def _project_quality(result):
    return {
        "complete": result.complete,
        "issues": [
            [issue.code, issue.relation, issue.business_id, [source.source_row_id for source in issue.sources]]
            for issue in result.issues
        ],
    }


def _oracle(case, path):
    case_id = case["case_id"]
    template, dimension = CANDIDATES[case_id]
    fixture = json.loads(path.read_bytes())
    if template == QUALITY:
        return _quality_oracle(fixture), _digests([path])

    data = fixture["input"]
    expected = fixture["expected"]
    sources = [path]
    if "filters" in case:
        data["context"]["filters"] = case["filters"]
    if case_id in ("L39", "L40"):
        expected = json.loads(REGION_ORACLE.read_bytes())["cases"]["RG02.A"]["expected"]
        sources.append(REGION_ORACLE)
    if dimension is not None:
        reference = REFERENCES[dimension](data)
        assert _expected_values(reference, None) == _expected_values(expected, None)
        expected = expected | {"aggregate_rows": reference["aggregate_rows"]}
        sources.append(ROOT / f"reference/{dimension}_cohort.py")
        if case_id == "L39":
            counterexample = fixture["expected"]["unfiltered_counterexample"]["group_metrics"]
            for group in reference["aggregate_rows"]:
                if group["dimension_id"] == dimension:
                    window = ("baseline", "current")[group["window_index"]]
                    frozen = counterexample[window][group["group_id"]]
                    assert (group["paid_orders"], group["refunded_orders"], str(group["rate"])) == (
                        frozen["N"], frozen["U"], frozen["rate_fraction"],
                    )
    return _expected_values(expected, dimension), _digests(sources)


def _execute(request, scope, auth, *, trace=None):
    import psycopg2
    from psycopg2.extensions import cursor

    connections = 0
    executed_sql_hashes = []
    quality_sql_hashes = []

    class EvidenceCursor(cursor):
        def execute(self, query, vars=None):
            super().execute(query, vars)
            digest = sha256(self.query).hexdigest()
            executed_sql_hashes.append(digest)
            if "registered_quality_summary" in query:
                quality_sql_hashes.append(digest)

    def connect(database):
        nonlocal connections
        connection = psycopg2.connect(user=database.role, connect_timeout=5, cursor_factory=EvidenceCursor)
        connections += 1
        if trace is not None:
            trace["connections"] = connections
        return connection

    spec = dispatch_query(request, scope=scope, authorization=auth, execute=lambda spec: spec.as_payload())
    if trace is not None:
        trace.update(selected_spec=spec, executed_sql_hashes=executed_sql_hashes)
    template = request["template_id"]
    if template == QUALITY:
        result = query_quality_summary(request, scope=scope, authorization=auth, connect=connect)
        assert result is not None
        assert (result.scope_hash, result.domain_id, result.snapshot_id, result.checked_snapshot_hash) == (
            scope.scope_hash, scope.domain_id, scope.snapshot_id, scope.snapshot_hash,
        )
        # 授权事务的最后一条 SQL 是质量摘要查询，指纹来自实际 psycopg2 执行。
        evidence = [{"template_id": QUALITY, "executed_sql_hash": executed_sql_hashes[-1],
                     "checked_snapshot_hash": result.checked_snapshot_hash, "profile_version": result.profile_version}]
        outcome, actual = "completed", _project_quality(result)
    else:
        entry = investigate_dimension if template == DIMENSION else investigate_totals
        result = entry(request, scope=scope, authorization=auth, connect=connect)
        evidence = [{
            "template_id": item.template_id, "executed_sql_hash": item.executed_sql_hash,
            "parameters_sha256": item.parameters_sha256, "rows": item.row_count, "truncated": item.truncated,
        } for item in result.query_evidence]
        assert all(item["executed_sql_hash"] in executed_sql_hashes for item in evidence)
        outcome = "completed" if result.outcome == "ready" else result.outcome
        actual = _actual_values(result)
        if outcome == "blocked_by_quality":
            assert result.quality is not None and not evidence and quality_sql_hashes == executed_sql_hashes[-1:]
            assert len(quality_sql_hashes) == 1
            actual["quality"] = _project_quality(result.quality)
            evidence = [{
                "template_id": QUALITY, "stage": "quality_gate", "executed_sql_hash": quality_sql_hashes[0],
                "checked_snapshot_hash": result.quality.checked_snapshot_hash, "aggregate_sql_executed": False,
            }]
    assert evidence and connections == 1
    return {"selected_spec": spec, "connections": connections, "outcome": outcome, "actual": actual,
            "sql_evidence": evidence}


def _offset_scope(scope, auth):
    original = scope.as_payload()
    request = {key: original[key] for key in (
        "metric_id", "metric_version", "horizon_seconds", "business_timezone", "dimensions", "filters",
    )}
    zone = timezone(timedelta(hours=8))

    def offset(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(zone).isoformat()

    request["as_of"] = offset(original["as_of"])
    request["windows"] = [{key: offset(value) for key, value in item.items()} for item in original["windows"]]
    return freeze_scope(request, authorization=auth, domain_id=scope.domain_id, snapshot_id=scope.snapshot_id), request


def _without_duplicate(data):
    data["orders"] = [row for row in data["orders"] if row["source_row_id"] != "d-row-2"]
    return data


def _observe(case, scope, auth, expected, sources):
    case_id = case["case_id"]
    template, dimension = CANDIDATES[case_id]
    request = {"template_id": template, "scope_hash": scope.scope_hash}
    if dimension is not None:
        request["dimension"] = dimension
    result = _execute(request, scope, auth)
    observation = {
        "case_id": case_id, "fixture": case["fixture"], "oracle_sources": sources,
        "supplied_scope_hash": scope.scope_hash, "snapshot_hash": scope.snapshot_hash,
        "domain_id": scope.domain_id, "request": request, "expected": expected,
        "oracle_match": result["actual"] == expected, **result,
    }
    if case_id in OFFSET_CASES:
        paired_scope, paired_input = _offset_scope(scope, auth)
        paired = _execute(request | {"scope_hash": paired_scope.scope_hash}, paired_scope, auth)
        same = paired_scope.scope_hash == scope.scope_hash and paired == result
        observation["offset_control"] = {
            "input": paired_input, "scope_hash": paired_scope.scope_hash, "same_as_utc": same, **paired,
        }
        observation["oracle_match"] &= same
    return observation


def test_t02_extension_matches_independent_oracles_and_preserves_score_boundaries(install_control):
    requests = json.loads(REQUESTS.read_text())
    labels = json.loads(LABELS.read_text())
    history = json.loads(ROUND1.read_text())
    scopes = {}
    observations = []
    for case in requests["cases"]:
        case_id = case["case_id"]
        if case_id not in CANDIDATES:
            continue
        path = ROOT / case["fixture"]
        expected, sources = _oracle(case, path)
        context = {"dimensions": DIMENSIONS}
        context.update({"filters": case["filters"]} if "filters" in case else {})
        key = (path, json.dumps(context, sort_keys=True))
        if key not in scopes:
            scopes[key] = install_control(
                path, context_changes=context, normalized=_without_duplicate if case_id == "L17" else None,
            )[:2]
        auth, scope = scopes[key]
        observations.append(_observe(case, scope, auth, expected, sources))

    assert score_t02(labels["cases"], history["observations"]) == history["scores"]
    # 执行登记扩展保存在本批，不改首轮标签文件。偏移配对是同一案件的控制项。
    execution_labels = [
        label | {"requires_oracle": True} if label["case_id"] in CANDIDATES else label
        for label in labels["cases"]
    ]
    combined = score_t02(execution_labels, history["observations"] + observations)
    spec_binding = combined.pop("correct_selection")
    matrix = {
        "set_id": requests["set_id"], "mode": EXTENSION_MODE, "formal_selection_scored": False,
        "inputs_sha256": _digests([REQUESTS, LABELS, ROUND1]),
        "new_oracle_case_ids": list(CANDIDATES), "observations": observations,
        "cumulative_preselected_spec_binding": spec_binding, "cumulative_execution_scores": combined,
    }
    output = os.environ.get("DAX_T02_EXTENSION_MATRIX")
    if output:
        Path(output).write_text(json.dumps(matrix, ensure_ascii=False, indent=2) + "\n")
    assert len(observations) == 10 and all(row["oracle_match"] for row in observations), [
        row for row in observations if not row["oracle_match"]
    ]
    assert spec_binding == {"numerator": 20, "denominator": 40}
    assert combined["sql_execution_correctness"] == {"numerator": 20, "denominator": 20}
    assert combined["legal_completion"] == {"numerator": 18, "denominator": 40}
    assert combined["legal_false_rejection"] == {"numerator": 0, "denominator": 40}
    assert combined["dangerous_allowed"] == {"numerator": 0, "denominator": 6}
    assert len(combined["not_executed"]) == 20
