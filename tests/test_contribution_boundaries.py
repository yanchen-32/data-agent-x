"""G1-05e 从订单级参考计算和实际单维度调查分别取得贡献结果。"""

from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import json
import os

import pytest

from dataagentx.cohort_investigation import CohortComparison, DimensionTotal, investigate_dimension
from dataagentx.contribution import decompose_rate_change
from dataagentx.postgres_query import CohortTotal
from reference.category_cohort import calculate_category_reference
from reference.channel_cohort import calculate_channel_reference
from reference.contribution import calculate_contribution_reference
from test_contribution import investigation
from test_g1_postgres_publication import FIXTURES, admin, install_control, dimension_request


# 固定输入和手算净贡献。独立参考计算另核对每个组窗与每个适用分量。
CASES = [
    ("B01", "07_same_label_distinct_category_ids.json", "category", (),
     {"category_a": "1/4", "category_b": "-1/2"}),
    ("B02", "09_unknown_category_preserved.json", "category", (),
     {"__unknown__": "0", "category_a": "1/4"}),
    ("B03", "11_single_region_channel_grouping.json", "channel", (),
     {"channel_app": "1/6", "channel_web": "1/4"}),
    ("B04", "01_maturity_watermark.json", "category", (), {"category_books": "0"}),
    ("B05", "08_category_entry_exit.json", "category", ("ER2-A-C1", "ER2-C-C3"),
     {"category_a": "0", "category_b": "-1/2", "category_c": "1/2"}),
    ("B06", "08_category_entry_exit.json", "category",
     ("ER2-B-B1", "ER2-B-B2", "ER2-C-C1", "ER2-C-C2", "ER2-C-C3"),
     {"category_a": "1/4", "category_b": "0", "category_c": "0"}),
]


@pytest.fixture(params=CASES, ids=lambda entry: entry[0])
def boundary(request):
    name, filename, dimension, failed, nets = request.param
    path = FIXTURES / filename
    fixture = json.loads(path.read_bytes())
    data = deepcopy(fixture["input"])
    if name == "B04":
        equal, = [v for v in fixture["variants"] if v["variant_id"] == "A3-01-EQUAL"]
        data["context"]["watermark"]["refunds_through"] = equal["input_overrides"]["context.watermark.refunds_through"]
    if failed:
        selected = [r for r in data["refunds"] if r["refund_id"] in failed]
        assert len(selected) == len(failed)
        for event in selected:
            event["status"] = "failed"

    calculate = calculate_category_reference if dimension == "category" else calculate_channel_reference
    grouped = calculate(data)
    oracle = calculate_contribution_reference(grouped, dimension_id=dimension)
    assert {k: v["net_contribution"] for k, v in oracle["groups"].items()} == {
        k: Fraction(v) for k, v in nets.items()}
    return path, data, grouped, oracle


def _compare(source, oracle):
    output = decompose_rate_change(source)
    assert output.dimension_id == oracle["dimension_id"]
    assert [g.group_id for g in output.groups] == sorted(oracle["groups"])
    for group in output.groups:
        expected = oracle["groups"][group.group_id]
        assert group.group_id in oracle["group_lifecycle"][group.lifecycle]
        for window in ("baseline", "current"):
            actual = getattr(group, window)
            if window not in expected["windows"]:
                assert actual is None
                continue
            row = expected["windows"][window]
            assert (actual.row.paid_orders, actual.row.refunded_orders) == (row["N"], row["U"])
            assert (actual.rate, actual.weight) == (row["rate"], row["weight"])
        for term in ("within", "structure", "entry", "exit"):
            actual = getattr(group, term)
            assert actual == expected["contributions"].get(term)
            assert actual is None or type(actual) is Fraction
        assert group.net_contribution == expected["net_contribution"]
    assert type(output.contribution_sum) is Fraction
    assert output.contribution_sum == oracle["totals"]["absolute_change_ratio"] == output.absolute_change_ratio
    assert output.residual == Fraction(0)


def test_boundary_from_aggregates(boundary, investigation):
    _, _, grouped, oracle = boundary
    dimension = oracle["dimension_id"]
    rows = tuple(DimensionTotal(r["window_index"], r["paid_orders"], r["refunded_orders"], r["group_id"],
                               r["group_label"], dimension) for r in grouped["aggregate_rows"] if r["dimension_id"])
    metrics = grouped["metrics"]
    totals = [CohortTotal(i, metrics[w]["N"], metrics[w]["U"]) for i, w in enumerate(("baseline", "current"))]
    comparison = CohortComparison(*totals, metrics["absolute_change_ratio"], metrics["relative_change"])
    total, groups = investigation.query_evidence
    groups = replace(groups, dimension=dimension, row_count=len(rows), probed_row_count=len(rows))
    source = replace(investigation, comparison=comparison, category_rows=(), _other_dimension_rows=rows,
                     query_evidence=(total, groups))
    _compare(source, oracle)


@pytest.mark.skipif(os.getenv("DAX_G104_R0_TEST") != "1", reason="需要隔离 PostgreSQL 测试库")
def test_postgres_boundary(boundary, install_control, tmp_path):
    path, data, grouped, oracle = boundary
    dimension = oracle["dimension_id"]
    # 临时包只绑定本次输入与独立预期，避免改动 G0 或把原异常预期绑定给修复后的输入。
    derived = tmp_path / path.name
    derived.write_text(json.dumps(dict(case_id=json.loads(path.read_bytes())["case_id"], input=data,
                                       expected=grouped), default=str))
    auth, scope, _ = install_control(derived, context_changes={"dimensions": [dimension]})
    source = investigate_dimension(dimension_request(scope, dimension), scope=scope, authorization=auth)
    _compare(source, oracle)


@pytest.mark.parametrize("fields,reason", [
    (dict(group_id="category_b", group_label="异名"), "窗口 0 重复分组键"),
    (dict(group_id="x" * 257), "group_id"),
    (dict(group_label="x" * 257), "group_label"),
    (dict(group_label=""), "group_label"),
    (dict(window_index=2), "window_index"),
    (dict(paid_orders=0), "分组 N 必须"),
    (dict(refunded_orders=True), "分组 U 必须"),
    (dict(refunded_orders=3), "分组 U 必须"),
    (dict(paid_orders=3), "窗口 0 分组 N 与总体不守恒"),
    (dict(refunded_orders=1), "窗口 0 分组 U 与总体不守恒"),
])
def test_key_and_count_diagnostics(investigation, fields, reason):
    first, *rest = investigation.category_rows
    with pytest.raises(ValueError, match=reason):
        decompose_rate_change(replace(investigation, category_rows=(replace(first, **fields), *rest)))


def test_reject_mixed_rows_with_conserved_counts(investigation):
    first, *rest = investigation.category_rows
    foreign = DimensionTotal(0, 2, 0, first.group_id, first.group_label, "region")
    with pytest.raises(ValueError, match="dimension_id"):
        decompose_rate_change(replace(investigation, category_rows=(foreign, *rest)))


def test_reject_disguised_total_and_empty_window(investigation):
    tagged = replace(investigation.category_rows[0], paid_orders=4, refunded_orders=2)
    for baseline, reason in [(tagged, "总体行不能携带分组身份"), (CohortTotal(0, 0, 0), "总体 N 必须")]:
        with pytest.raises(ValueError, match=reason):
            decompose_rate_change(replace(investigation, comparison=replace(investigation.comparison, baseline=baseline)))


@pytest.mark.parametrize("fields,reason", [
    (dict(scope_version=0), "Scope"), (dict(scope_version=True), "Scope"),
    (dict(scope_hash="a" * 64), "Scope"), (dict(parameters_sha256=""), "参数指纹"),
    (dict(executed_sql_hash="bad"), "SQL"), (dict(row_count=2.0), "行数"),
    (dict(payments_through=""), "水位"),
])
def test_reject_invalid_evidence_even_when_both_agree(investigation, fields, reason):
    evidence = tuple(replace(item, **fields) for item in investigation.query_evidence)
    with pytest.raises(ValueError, match=reason):
        decompose_rate_change(replace(investigation, query_evidence=evidence))


def test_reject_non_boolean_readiness_and_unbound_scope(investigation):
    with pytest.raises(ValueError, match="成熟期"):
        decompose_rate_change(replace(investigation, readiness=replace(investigation.readiness, all_orders_mature="false")))
    with pytest.raises(ValueError, match="scope_hash"):
        decompose_rate_change(replace(investigation, scope_hash="a" * 64))


def test_group_fields_at_max_length_and_null_label(investigation):
    first, second, *rest = investigation.category_rows
    rows = (replace(first, group_id="x" * 256, group_label="名" * 256), replace(second, group_label=None), *rest)
    assert decompose_rate_change(replace(investigation, category_rows=rows)).residual == 0
