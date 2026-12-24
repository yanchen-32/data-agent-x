from dataclasses import replace
from fractions import Fraction
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from dataagentx.claims import build_claims, display_percent
from dataagentx.cohort_investigation import investigate_dimension
from dataagentx.evidence_store import EvidenceStore, decimal_text
from dataagentx.investigation_report import render_report
from reference.category_cohort import calculate_category_reference
from test_claims import claim_args
from test_contribution_boundaries import CASES
from test_evidence_store import admin, install_control, requires_state, saved, state_db
from test_g1_postgres_publication import FIXTURES, dimension_request


@pytest.mark.parametrize("value,text", [
    (Fraction(1, 20000), "0.01"), (Fraction(-1, 20000), "-0.01"),
    (Fraction(-1, 20001), "0.00"), (Fraction(1, 3), "33.33"),
    (Fraction(1, 20000) - Fraction(1, 10**70), "0.00"),
])
def test_display_exact_rounding(value, text):
    assert display_percent(value) == text


@requires_state
def test_report_from_authorized_channel(saved):
    args = claim_args(saved)
    claims = build_claims(**args)
    report = render_report(claims, **args)
    assert report == render_report(claims, **args)
    assert report["evidence_refs"] == list(map(str, saved[0]))
    assert claims[6]["unit"] == "percentage_point" and claims[6]["typed_value"] == decimal_text(Fraction(125, 3))
    assert claims[7]["unit"] == "relative_change" and claims[7]["typed_value"] == "1.25"
    assert [c["typed_value"] for c in claims[8:]] == [
        decimal_text(x) for x in (Fraction(-13, 72), Fraction(25, 72), Fraction(11, 24), Fraction(-5, 24))]
    assert all(c["statement"] in report["markdown"] for c in claims)
    assert "不能据此推断因果" in report["markdown"]
    envelopes = []
    for key in report["evidence_refs"]:
        status, body = args["resolver"].resolve(args["task_id"], key)
        assert status == 200 and key in report["markdown"]
        envelopes.append(body)
    if os.getenv("DAX_REPORT_SAMPLE"):
        Path(os.environ["DAX_REPORT_SAMPLE"]).write_text(json.dumps(
            dict(report=report, envelopes=envelopes, scope=args["scope"].as_payload()), ensure_ascii=False, indent=2
        ) + "\n")
    claims[8]["statement"] = "移动应用导致退款率上升"
    with pytest.raises(ValueError, match="断言"):
        render_report(claims, **args)
    binding = saved[1]
    binding["authorization"] = replace(binding["authorization"], auth_version=2)
    with pytest.raises(ValueError, match="授权"):
        render_report(report["claims"], **args)


@requires_state
@pytest.mark.parametrize("case", ["B05", "B06"])
def test_report_boundary(case, state_db, install_control, tmp_path):
    _, filename, dimension, failed, _ = next(row for row in CASES if row[0] == case)
    fixture = json.loads((FIXTURES / filename).read_bytes())
    for event in fixture["input"]["refunds"]:
        if event["refund_id"] in failed:
            event["status"] = "failed"
    fixture["expected"] = calculate_category_reference(fixture["input"])
    derived = tmp_path / filename
    derived.write_text(json.dumps(fixture, default=str))
    auth, scope, _ = install_control(derived, context_changes={"dimensions": [dimension]})
    source = investigate_dimension(dimension_request(scope, dimension), scope=scope, authorization=auth)
    binding = dict(authorization=auth, scope=scope, task_id=uuid4())
    ids = EvidenceStore().save(source, **binding)
    try:
        args = claim_args((ids, binding, source))
        report = render_report(build_claims(**args), **args)
        claims = report["claims"]
        if case == "B05":
            assert claims[6]["typed_value"] == "0"
            assert {(c["contribution_type"], c["typed_value"]) for c in claims[8:] if c["typed_value"] != "0"} == {
                ("entry", "0.5"), ("exit", "-0.5")}
            assert "退出贡献 -50.00" in report["markdown"] and "新增贡献 50.00" in report["markdown"]
        else:
            assert claims[6]["typed_value"] == "25" and claims[7]["typed_value"] is None
            assert "相对变化未定义" in report["markdown"]
    finally:
        with state_db, state_db.cursor() as cur:
            for table in ("evidences", "evidence_scopes"):
                cur.execute(f"DELETE FROM dax_state.{table} WHERE task_id=%s", (str(binding["task_id"]),))
