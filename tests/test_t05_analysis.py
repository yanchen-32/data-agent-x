"""T05 开发候选的逐订单复核、真实调查观测和归档核验。"""

from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from dataagentx.cohort_investigation import investigate_dimension
from dataagentx.contribution import decompose_rate_change
from reference.category_cohort import calculate_category_reference
from reference.channel_cohort import calculate_channel_reference
from reference.contribution import calculate_contribution_reference
from reference.region_cohort import calculate_region_reference
from reference.t05_cases import DIRECTORY, LABELS, MATRIX, WINDOWS, cases, counts, digest, make_input, packet
from test_g1_postgres_publication import admin, install_control, dimension_request

CASES = cases()
EXPECTED = json.loads(LABELS.read_bytes())
OBSERVATIONS = DIRECTORY / "observations.json"
REFERENCES = dict(category=calculate_category_reference, region=calculate_region_reference,
                  channel=calculate_channel_reference)


def _bindings():
    return {path.name: sha256(path.read_bytes()).hexdigest() for path in (MATRIX, LABELS)}


def _strings(value):
    return json.loads(json.dumps(value, default=str))


def test_registered_inputs_and_independent_oracles():
    assert _bindings() == {
        "matrix.csv": "de70d29cfdb7c51283db7236b66f8a1b70c38693d65905da592f05654c986673",
        "labels.json": "f4ba6432f2a3ec3f82ec73010485ce106d297a49b6d7e4f7a229bb1eace6a756",
    }
    assert EXPECTED == _strings(packet())
    assert [c["case_id"] for c in CASES] == [f"T05-{i:02}" for i in range(1, 31)]
    # 忽略组名、案例 ID 和维度名，仍须有 30 种不同的双窗组计数组合。
    shapes = set()
    for case in CASES:
        b, c = (counts(case, w) for w in WINDOWS)
        shapes.add(tuple(sorted((b.get(k, (0, 0)), c.get(k, (0, 0))) for k in b.keys() | c.keys())))
    assert len(shapes) == len(CASES)


@pytest.mark.parametrize("case,label", list(zip(CASES, EXPECTED["cases"], strict=True)),
                         ids=[c["case_id"] for c in CASES])
def test_order_oracle(case, label):
    dimension = case["dimension"]
    data = make_input(case)
    grouped = REFERENCES[dimension](data)
    reference = calculate_contribution_reference(grouped, dimension_id=dimension)
    expected = label["expected"]
    assert digest(data) == label["input_sha256"]
    assert grouped["outcome"] == "ready" and reference["unit"] == expected["unit"]
    assert _strings(grouped["metrics"]["relative_change"]) == expected["relative_change"]
    for w in WINDOWS:
        assert _strings(reference["totals"][w]) == expected["totals"][w]
    for key in ("absolute_change_ratio", "contribution_sum", "residual"):
        assert str(reference["totals"][key]) == expected[key]
    assert expected["residual"] == "0"
    assert reference["groups"].keys() == expected["groups"].keys()
    for gid, g in expected["groups"].items():
        assert gid in reference["group_lifecycle"][g["lifecycle"]]
        assert _strings(reference["groups"][gid]) == {k: v for k, v in g.items() if k != "lifecycle"}


def _project(result, output):
    totals = {}
    for name in WINDOWS:
        row = getattr(result.comparison, name)
        totals[name] = dict(N=row.paid_orders, U=row.refunded_orders, rate=row.candidate_rate)
    groups = {}
    for group in output.groups:
        windows = {}
        for name in WINDOWS:
            part = getattr(group, name)
            if part is not None:
                windows[name] = dict(N=part.row.paid_orders, U=part.row.refunded_orders, weight=part.weight,
                                     rate=part.rate, weighted_rate=part.weight * part.rate)
        terms = {t: getattr(group, t) for t in ("within", "structure", "entry", "exit")
                 if getattr(group, t) is not None}
        assert all(type(value) is Fraction for value in terms.values())
        groups[group.group_id] = dict(windows=windows, lifecycle=group.lifecycle, contributions=terms,
                                      net_contribution=group.net_contribution)
    assert len(groups) == len(output.groups)
    return _strings(dict(dimension=output.dimension_id, unit=output.unit, totals=totals, groups=groups,
                         absolute_change_ratio=output.absolute_change_ratio,
                         relative_change=result.comparison.relative_change,
                         contribution_sum=output.contribution_sum, residual=output.residual))


def _check(row, label):
    assert row["case_id"] == label["case_id"]
    assert row["input_sha256"] == label["input_sha256"]
    assert row["outcome"] == "ready" and row["quality_complete"] and row["issues"] == []
    assert row["role"] == "dax_runtime_a" and row["domain_id"] == "domain_m02_a"
    assert row["method"] == "symmetric-dd02-v1.2"
    assert row["actual"] == label["expected"]
    assert row["actual"]["residual"] == "0"
    totals, groups = row["queries"]
    assert [totals["template_id"], groups["template_id"]] == ["cohort_totals", "cohort_by_dimension"]
    assert groups["dimension"] == label["expected"]["dimension"]
    assert totals["rows"] == 2 and groups["rows"] == sum(len(g["windows"]) for g in row["actual"]["groups"].values())
    for item in row["queries"]:
        assert item["complete"] and item["quality_profile_version"] == "dd02-r0-v2"
        assert item["scope_hash"] == row["scope_hash"] and item["snapshot_id"] == row["snapshot_id"]
        assert item["quality_checked_snapshot_hash"] == item["snapshot_hash"] == row["snapshot_hash"]
        for key in ("executed_sql_hash", "parameters_sha256", "scope_hash", "snapshot_hash"):
            assert len(bytes.fromhex(item[key])) == 32


def _observe(case, label, install_control, tmp_path, row):
    data = make_input(case)
    row["input_sha256"] = digest(data)
    assert row["input_sha256"] == label["input_sha256"]
    path = tmp_path / (case["case_id"] + ".json")
    # 测试管理员只写入标签的哈希，查询和分析均不接收标签。
    path.write_text(json.dumps(dict(case_id=case["case_id"], input=data, expected=label["expected"])))
    auth, scope, _ = install_control(path)
    row.update(role=auth.database.role, domain_id=scope.domain_id, scope_hash=scope.scope_hash,
               snapshot_id=scope.snapshot_id, snapshot_hash=scope.snapshot_hash, metric_version=scope.metric_version,
               rule_version=scope.snapshot_rule_version)
    row["stage"] = "调查"
    result = investigate_dimension(dimension_request(scope, case["dimension"]), scope=scope, authorization=auth)
    row["outcome"] = result.outcome
    row["reasons"] = list(result.reasons)
    if result.quality:
        row.update(quality_complete=result.quality.complete, issues=[i.code for i in result.quality.issues])
    row["queries"] = [dict(template_id=e.template_id, template_version=e.template_version, dimension=e.dimension,
                           executed_sql_hash=e.executed_sql_hash, parameters_sha256=e.parameters_sha256,
                           scope_hash=e.scope_hash, snapshot_id=e.snapshot_id, snapshot_hash=e.snapshot_hash,
                           quality_checked_snapshot_hash=e.quality_checked_snapshot_hash,
                           quality_profile_version=e.quality_profile_version, rows=e.row_count, complete=e.complete)
                      for e in result.query_evidence]
    row["stage"] = "贡献分解"
    output = decompose_rate_change(result)
    row.update(method=output.method, actual=_project(result, output))
    row["stage"] = "独立真值比对"
    _check(row, label)
    row.update(stage="完成", matched=True)


@pytest.mark.skipif(os.getenv("DAX_G104_R0_TEST") != "1", reason="需要独立 PostgreSQL 合成测试库")
def test_postgres_t05(install_control, tmp_path):
    rows = []
    for case, label in zip(CASES, EXPECTED["cases"], strict=True):
        row = dict(case_id=case["case_id"], stage="装载", matched=False)
        rows.append(row)
        try:
            _observe(case, label, install_control, tmp_path, row)
        except Exception as exc:
            row["error_type"] = type(exc).__name__
            if isinstance(exc, (AssertionError, ValueError)):
                row["reason"] = str(exc)[:300]
    failed = [r["case_id"] for r in rows if not r["matched"]]
    packet = dict(split="development", formal=False, inputs_sha256=_bindings(), observations=rows,
                  executed=len(rows), matched=len(rows)-len(failed), failed=failed)
    if os.getenv("DAX_T05_OUTPUT"):
        with Path(os.environ["DAX_T05_OUTPUT"]).open("x", encoding="utf-8") as stream:
            json.dump(packet, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
    assert not failed, [(r["case_id"], r["stage"], r["error_type"], r.get("reason")) for r in rows if not r["matched"]]


def test_t05_archive():
    archive = json.loads(OBSERVATIONS.read_bytes())
    assert archive["split"] == "development" and archive["formal"] is False
    assert archive["inputs_sha256"] == _bindings() and archive["failed"] == []
    assert archive["executed"] == archive["matched"] == len(CASES)
    assert len({r["snapshot_id"] for r in archive["observations"]}) == len(CASES)
    for row, label in zip(archive["observations"], EXPECTED["cases"], strict=True):
        assert row["matched"] and row["stage"] == "完成"
        _check(row, label)
