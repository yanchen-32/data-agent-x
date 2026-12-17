"""生产算子的独立数值对照、拒绝条件和真实查询衔接。"""

from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
import json
import os

import pytest

from dataagentx.business_admission import CohortReadiness
from dataagentx.cohort_investigation import (
    CategoryTotal, CohortComparison, CohortInvestigation, investigate_dimension,
)
from dataagentx.contribution import decompose_rate_change
from dataagentx.postgres_query import CohortTotal
from dataagentx.quality_query import QualitySummary
from dataagentx.query_evidence import QueryEvidence
from dataagentx.scope import REFUND_RATE_METRIC
from test_g1_postgres_publication import FIXTURES, ROOT, admin, install_control, dimension_request


@pytest.fixture
def investigation():
    # 单元测试用合成证据，仅承载冻结聚合行。实际 SQL 由集成测试验证。
    data = json.loads((FIXTURES / "08_category_entry_exit.json").read_bytes())["expected"]
    groups = tuple(CategoryTotal(r["window_index"], r["paid_orders"], r["refunded_orders"],
                                 r["group_id"], r["group_label"])
                   for r in data["aggregate_rows"] if r["dimension_id"])
    quality = QualitySummary("d" * 64, "a", "snapshot", "e" * 64, "rules", "dd02-r0-v2", True, ())
    total = QueryEvidence(
        domain_id="a", scope_hash="d" * 64, scope_version=1, snapshot_id="snapshot", snapshot_hash="e" * 64,
        snapshot_rule_version="rules", payments_through="pay", refunds_through="refund",
        metric_id=REFUND_RATE_METRIC, metric_version="v1", template_id="cohort_totals", template_version="v1",
        dimension=None, quality_profile_version=quality.profile_version, quality_checked_snapshot_hash="e" * 64,
        executed_sql_hash="a" * 64, parameter_names=(), parameters_sha256="b" * 64, columns=(),
        probed_row_count=2, row_count=2, elapsed_ms=1,
    )
    grouped = replace(total, template_id="cohort_by_dimension", dimension="category",
                      probed_row_count=4, row_count=4, executed_sql_hash="c" * 64)
    comparison = CohortComparison(CohortTotal(0, 4, 2), CohortTotal(1, 4, 4), Fraction(1, 2), Fraction(1))
    return CohortInvestigation("d" * 64, "ready", (), quality, CohortReadiness(True, True, True, ()),
                               comparison, groups, query_evidence=(total, grouped))


def _check_frozen(result):
    raw = (ROOT / "reference/manual_checks/G0_M03_A3-08_v2_contribution_expected.json").read_bytes()
    assert sha256(raw).hexdigest() == "8a583a41f4bb557c016fd1c548345d9f824ed1450911f6bf262252e0cf271a0d"
    expected = json.loads(raw)["expected"]
    assert result.dimension_id == "category" and result.unit == "ratio"
    assert [g.group_id for g in result.groups] == sorted(expected["groups"])
    for group in result.groups:
        frozen = expected["groups"][group.group_id]
        assert group.group_id in expected["group_lifecycle"][group.lifecycle]
        for term in ("within", "structure", "entry", "exit"):
            value = getattr(group, term)
            if term in frozen["contributions"]:
                assert type(value) is Fraction and value == Fraction(frozen["contributions"][term])
            else:
                assert value is None
        assert group.net_contribution == Fraction(frozen["net_contribution"])
        for window in ("baseline", "current"):
            item = getattr(group, window)
            if window not in frozen["windows"]:
                assert item is None
                continue
            source = frozen["windows"][window]
            assert (item.row.paid_orders, item.row.refunded_orders) == (source["N"], source["U"])
            assert (item.weight, item.rate) == (Fraction(source["weight"]), Fraction(source["rate"]))
    assert result.residual == 0
    assert result.contribution_sum == result.absolute_change_ratio == Fraction(expected["totals"]["contribution_sum"])


def test_frozen_and_order_independent(investigation):
    actual = decompose_rate_change(investigation)
    _check_frozen(actual)
    assert decompose_rate_change(replace(investigation, category_rows=investigation.category_rows[::-1])) == actual


def test_srs_structure_only_with_duplicate_labels(investigation):
    rows = tuple(CategoryTotal(i, n, u, gid, "同名") for i, n, u, gid in (
        (0, 80, 8, "a"), (0, 20, 8, "b"), (1, 60, 6, "a"), (1, 40, 16, "b")))
    comparison = CohortComparison(CohortTotal(0, 100, 16), CohortTotal(1, 100, 22), Fraction(3, 50), Fraction(3, 8))
    result = decompose_rate_change(replace(investigation, comparison=comparison, category_rows=rows))
    assert all(g.within == 0 for g in result.groups)
    assert [g.structure for g in result.groups] == [Fraction(-1, 50), Fraction(2, 25)]
    assert result.contribution_sum == Fraction(3, 50)


def test_zero_baseline_full_turnover(investigation):
    a, b, c, d = investigation.category_rows
    comparison = CohortComparison(CohortTotal(0, 4, 0), CohortTotal(1, 4, 4), Fraction(1), None)
    rows = (a, replace(b, refunded_orders=0), replace(c, group_id="__unknown__"), d)
    result = decompose_rate_change(replace(investigation, comparison=comparison, category_rows=rows))
    assert result.groups[0].group_id == "__unknown__" and result.groups[0].entry == Fraction(1, 4)
    assert {g.lifecycle for g in result.groups} == {"entry", "exit"}
    assert result.contribution_sum == 1


@pytest.mark.parametrize("changes", [
    dict(outcome="insufficient_evidence"), dict(reasons=("异常",)), dict(quality=None),
    dict(readiness=CohortReadiness(False, True, True, ())), dict(comparison=None),
    dict(category_rows=()), dict(query_evidence=()),
])
def test_rejects_unpublishable(investigation, changes):
    with pytest.raises(ValueError):
        decompose_rate_change(replace(investigation, **changes))


@pytest.mark.parametrize("changes", [
    dict(scope_hash="other"), dict(snapshot_id="other"), dict(domain_id="other"), dict(dimension="channel"),
    dict(probed_row_count=1001), dict(quality_checked_snapshot_hash=None), dict(row_count=3),
    dict(metric_version="other"), dict(refunds_through="other"), dict(quality_profile_version=None),
])
def test_rejects_unbound_evidence(investigation, changes):
    total, grouped = investigation.query_evidence
    with pytest.raises(ValueError):
        decompose_rate_change(replace(investigation, query_evidence=(total, replace(grouped, **changes))))


@pytest.mark.parametrize("changes", [
    dict(paid_orders=3), dict(refunded_orders=1), dict(group_id="category_b"), dict(group_id=" "),
    dict(paid_orders=True), dict(window_index=False), dict(paid_orders=0), dict(refunded_orders=-1),
])
def test_rejects_bad_rows(investigation, changes):
    first, *rest = investigation.category_rows
    with pytest.raises(ValueError):
        decompose_rate_change(replace(investigation, category_rows=(replace(first, **changes), *rest)))


@pytest.mark.skipif(os.getenv("DAX_G104_R0_TEST") != "1", reason="需要隔离 PostgreSQL 测试库")
@pytest.mark.parametrize("dimension", ["category", "region", "channel"])
def test_postgres_contribution(install_control, dimension):
    auth, scope, _ = install_control(FIXTURES / "08_category_entry_exit.json",
                                     context_changes={"dimensions": [dimension]})
    source = investigate_dimension(dimension_request(scope, dimension), scope=scope, authorization=auth)
    result = decompose_rate_change(source)
    assert result.query_evidence == source.query_evidence
    assert result.dimension_id == dimension and result.contribution_sum == Fraction(1, 2)
    if dimension == "category":
        _check_frozen(result)


@pytest.mark.parametrize("changes", [
    dict(absolute_change_ratio=0.5), dict(absolute_change_ratio=Fraction(0)), dict(relative_change=None),
    dict(baseline=CohortTotal(0, 0, 0)), dict(current=CohortTotal(0, 4, 4)),
])
def test_rejects_invalid_comparison(investigation, changes):
    with pytest.raises(ValueError):
        decompose_rate_change(replace(investigation, comparison=replace(investigation.comparison, **changes)))


def test_refuses_incomplete_quality(investigation):
    with pytest.raises(ValueError):
        decompose_rate_change(replace(investigation, quality=replace(investigation.quality, complete=False)))
