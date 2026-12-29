"""报告摘要必须核算全量证据。在线测试沿用隔离 HTTP 调查库。"""

import json
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_g1_postgres_publication import (  # noqa: F401
    CHANNEL_FIXTURE,
    FIXTURES,
    ROOT,
    admin,
    install_channel_probe,
    install_control,
    install_duplicate_orders,
)
from test_http_investigations import create, pg, setup  # noqa: F401
from test_scope_query_spec import context, freeze, scope_request  # noqa: F401
from test_t02_postgres_remaining import _without_missing_product

from dataagentx.claims import build_claims, verify_claims
from dataagentx.evidence_store import EvidenceError, _document, decimal_text
from dataagentx.http_contract import validate
from dataagentx.investigation_report import REPORT_POLICY, stopped_report
from dataagentx.quality_query import QUALITY_PROFILE_VERSION
from dataagentx.runtime_events import report_view, verified_body
from dataagentx.scope import SCOPE_OPTIONAL, SCOPE_REQUIRED
from dataagentx.task_lifecycle import _VerifiedChain


def _chain(task, scope, dim, count):
    """独立的抵消真值。每组两窗各一笔，偶数组由未退变退款，奇数组相反。"""
    assert count % 2 == 0
    quality = _document(
        task,
        scope,
        "quality",
        scope.snapshot_id,
        QUALITY_PROFILE_VERSION,
        {
            "issues": [],
            "comparable": True,
            "checked_snapshot_hash": scope.snapshot_hash,
        },
        {},
    )

    def row(i, n, u, key=None):
        return {
            "window_index": i,
            "paid_orders": n,
            "refunded_orders": u,
            "rate": decimal_text(Fraction(u, n)),
            "group_id": key,
            "group_label": "同" * 256 if key else None,
            "dimension_id": dim if key else None,
        }

    def query(name, rows):
        return _document(
            task,
            scope,
            "query",
            name,
            "test",
            {"template_id": name, "truncated": False, "rows": rows},
            {},
            [quality],
        )

    total = query("cohort_totals", [row(i, count, count // 2) for i in (0, 1)])
    keys = [f"g{i:03d}" + "x" * 252 for i in range(count)]
    grouped = query(
        "cohort_by_dimension",
        [row(i, 1, (i + j) % 2, key) for i in (0, 1) for j, key in enumerate(keys)],
    )
    results = [
        {
            "name": "decomposition_contribution",
            "value": decimal_text(value),
            "unit": "ratio",
            "reason_code": None,
            "dimension_id": dim,
            "group_id": key,
            "group_label": "同" * 256,
            "contribution_type": kind,
            "window_index": None,
        }
        for j, key in enumerate(keys)
        for kind, value in (
            ("within", Fraction((-1) ** j, count)),
            ("structure", Fraction()),
        )
    ]
    analysis = _document(
        task,
        scope,
        "analysis",
        "test",
        "test",
        {
            "formula_version": "symmetric-dd02-v1.2",
            "decomposition_residual": "0",
            "results": results,
        },
        {},
        [total, grouped],
    )
    return [quality, total, grouped, analysis]


def _facts(report, dim):
    return {
        (c["support_rule"], c["window_index"]): c["typed_value"]
        for c in report["claims"]
        if c["kind"] == "fact" and c["dimension_id"] == dim
    }


def test_historical_body_reverified_only_under_original_policy():
    sample = json.loads((ROOT / "reference/regression_checks/G1_06c_A3_11.json").read_bytes())
    body, saved = sample["report"], sample["scope"]
    scope = SimpleNamespace(**saved, **saved["watermark"], **saved["filters"])
    scope.windows = [SimpleNamespace(**w) for w in saved["windows"]]
    docs = {env["evidence_id"]: {"envelope": env} for env in sample["envelopes"]}
    # 仅复核封存的投影。存储与授权另由真实 PG 验证。
    store = Mock()
    store._read_bound.side_effect = lambda cur, binding, key, task, scope: docs[str(key)]
    state = {
        "phase": "terminal",
        "status": "completed",
        "reason_code": None,
        "chains": [body["evidence_refs"]],
        "task_id": body["task_id"],
        "scope_hash": body["scope_hash"],
        "config_hash": "a" * 64,
        "elapsed_ns": {"queue": 0, "active": 0, "human": 0, "wall": 0},
        "calls": [],
        "repairs": 0,
        "accepted_at": "2026-12-29T00:00:00.000000Z",
        "first_started_at": "2026-12-29T00:00:00.000000Z",
    }

    def read(state, body):
        return report_view(
            None,
            store,
            SimpleNamespace(auth=None),
            scope,
            (state, body, uuid4(), 1),
            (0, None),
        )

    old = read(state, body)
    assert old["markdown"].startswith(body["markdown"]) and old["claims"] == body["claims"]
    with pytest.raises(EvidenceError, match="终态与证据不一致"):
        read(state, dict(body, markdown=body["markdown"] + "其他结论"))
    with pytest.raises(EvidenceError, match="终态与证据不一致"):
        read(dict(state, report_policy=REPORT_POLICY), body)


def test_hidden_terms_still_verified_and_offsets_reconciled(scope_request, context):  # noqa: F811
    scope = freeze(dict(scope_request, dimensions=["channel"]), context)
    task = uuid4()
    docs = _chain(task, scope, "channel", 50)
    args = {
        "task_id": str(task),
        "scope": scope,
        "resolver": _VerifiedChain(docs),
        "analysis_id": docs[-1]["envelope"]["evidence_id"],
    }
    claims = build_claims(**args)
    facts = _facts({"claims": claims}, "channel")
    # 同分按完整 ID 升序，展开 0–42 的成对分量，43–49 共三正四负。
    assert facts == {
        ("decomposition_residual", None): "0",
        ("group_count", None): 50,
        ("omitted_group_count", None): 7,
        ("omitted_positive_delta", None): "0.06",
        ("omitted_negative_delta", None): "-0.08",
        ("omitted_net_delta", None): "-0.02",
    }
    assert len(claims) == 100 and claims[-1]["group_id"].startswith("g042")
    assert all(validate("Claim", c) and len(c["evidence_ids"]) == 4 for c in claims[8:])
    bad = deepcopy(claims)
    next(c for c in bad if c["support_rule"] == "omitted_net_delta")["typed_value"] = "0"
    with pytest.raises(ValueError, match="断言"):
        verify_claims(bad, **args)
    docs[-1]["envelope"]["payload"]["results"][-1]["value"] = "1"
    with pytest.raises(ValueError, match="证据"):
        build_claims(**args)


def test_full_dimensions_and_inconsistent_totals(scope_request, context):  # noqa: F811
    scope = freeze(dict(scope_request, dimensions=["channel", "category", "region"]), context)
    task = uuid4()
    store = Mock()
    docs = {}

    def run(counts):
        chains = []
        for dim, n in zip(scope.dimensions, counts, strict=True):
            chain = _chain(task, scope, dim, n)
            ids = [d["envelope"]["evidence_id"] for d in chain]
            docs.update(zip(ids, chain, strict=True))
            chains.append(ids)
        store._read_bound.side_effect = lambda cur, binding, key, task, scope: docs[str(key)]
        return verified_body(None, store, SimpleNamespace(auth=context), scope, task, chains)

    status, reason, report = run([500, 500, 500])
    assert (status, reason) == ("completed", None)
    assert len(report["claims"]) <= 100 and len(report["evidence_refs"]) == 12
    assert len(report["markdown"]) < 200000 - 4096
    assert len(report["quality_summary"]) <= 4096
    for dim in scope.dimensions:
        counts = _facts(report, dim)
        assert counts["decomposition_residual", None] == "0" and counts["group_count", None] == 500
        terms = [c for c in report["claims"] if c["dimension_id"] == dim and c["kind"] == "contribution"]
        assert len(terms) == 2 * (500 - counts["omitted_group_count", None])
        assert (
            sum(Fraction(c["typed_value"]) for c in terms) + Fraction(counts["omitted_net_delta", None]) == 0
        )
    with pytest.raises(EvidenceError, match="总体事实"):
        run([4, 4, 6])


@pytest.mark.parametrize(
    "reason,remedy",
    [
        ("USER_CANCELLED", "重新发起"),
        ("QUEUE_WAIT_TIMEOUT", "执行槽"),
        ("CLARIFICATION_EXPIRED", "澄清时限"),
        ("ACTIVE_DEADLINE_EXCEEDED", "执行超时"),
        ("CALL_BUDGET_EXCEEDED", "调用额度"),
    ],
)
def test_no_scope_recovery_has_no_business_result(reason, remedy):
    state = {
        "reason_code": reason,
        "status": "cancelled" if reason == "USER_CANCELLED" else "failed",
        "chains": [],
    }
    data = stopped_report(state, None, {"reasons": [reason], "evidence_refs": []})
    assert "调查范围未冻结" in data["markdown"] and remedy in data["markdown"]
    assert all(text in data["markdown"] for text in data["limitations"])


def _run(setup, installed):  # noqa: F811
    auth, scope, _ = installed
    client, runtime, readers, _ = setup
    readers[0] = replace(readers[0], auth=auth, scopes={"north": {"snapshot_id": scope.snapshot_id}})
    payload = {k: scope.as_payload()[k] for k in SCOPE_REQUIRED | SCOPE_OPTIONAL}
    path, _ = create(client, dict(payload, question="请比较两窗退款率与各组贡献"))
    assert runtime.run_once()
    task = client.get(path).json()
    assert task["status"] in ("completed", "insufficient_evidence"), task.get("reason_code")
    response = client.get(path + "/report")
    assert response.status_code == 200, response.text
    report = validate("ReportView", response.json())
    assert report["terminal_status"] == task["status"] and report["budget"] == task["budget"]
    assert client.get(path + "/report", headers={"Accept": "text/markdown"}).text == report["markdown"]
    return report, [client.get(path + "/evidence/" + key).json() for key in report["evidence_refs"]]


@pg
@pytest.mark.parametrize(
    "n,dims",
    [
        (46, ["channel"]),
        (47, ["channel"]),
        (500, ["channel", "category", "region"]),
    ],
)
def test_full_evidence_survives_summary(setup, install_control, n, dims):  # noqa: F811
    def shared(data):
        data["dimensions"]["channels"] = [{"channel_id": f"c{i:03}", "label": None} for i in range(n)]
        data["orders"], data["refunds"] = [], []
        for w in ("baseline", "current"):
            at = data["context"]["windows"][w]["start"]
            for i in range(n):
                oid = f"{w}_{i}"
                data["orders"].append(
                    {
                        "order_id": oid,
                        "source_row_id": oid,
                        "paid_at": at,
                        "channel_id": f"c{i:03}",
                        "region_id": "region_northwest",
                        "product_id": "product_book",
                        "is_payment_valid": True,
                    }
                )
                if w == "current" and i == n - 1:
                    data["refunds"].append(
                        {
                            "order_id": oid,
                            "refund_at": at,
                            "refund_id": "r",
                            "source_row_id": "row_r",
                            "status": "success",
                        }
                    )

    report, evidence = _run(
        setup,
        install_control(
            CHANNEL_FIXTURE,
            context_changes={"dimensions": dims},
            input_change=shared,
        ),
    )
    assert report["terminal_status"] == "completed"
    assert len(evidence) == 4 * len(dims)
    assert len(report["claims"]) <= 100 and all(
        c["statement"] in report["markdown"] for c in report["claims"]
    )
    assert all(e["complete"] for e in evidence)
    analysis = [e["payload"] for e in evidence if e["kind"] == "analysis"]
    assert sorted(len(a["results"]) for a in analysis) == [2] * (len(dims) - 1) + [2 * n]
    assert all(a["decomposition_residual"] == "0" for a in analysis)
    facts = _facts(report, "channel")
    assert facts["group_count", None] == n and facts["omitted_net_delta", None] == "0"
    terms = [c for c in report["claims"] if c["dimension_id"] == "channel" and c["kind"] == "contribution"]
    assert len(terms) == 2 * (n - facts["omitted_group_count", None])
    assert terms[0]["group_id"] == f"c{n - 1:03}" and terms[0]["typed_value"] == decimal_text(Fraction(1, n))
    assert "余项" in report["markdown"] and "正、负" in report["markdown"]


@pg
@pytest.mark.parametrize("n", [1000, 1001])
def test_summary_cannot_rescue_truncated_query(setup, install_control, n):  # noqa: F811
    report, evidence = _run(setup, install_channel_probe(install_control, n))
    if n == 1000:
        assert report["terminal_status"] == "completed"
        assert _facts(report, "channel")["group_count", None] == 1000
        assert len(evidence[-1]["payload"]["results"]) == 1000
        assert {c["contribution_type"] for c in report["claims"] if c["kind"] == "contribution"} == {
            "entry",
            "exit",
        }
    else:
        assert report["terminal_status"] == "insufficient_evidence" and not report["claims"]
        assert len(evidence) == 3 and evidence[-1]["payload"]["truncated"]
        assert "缩小" in report["markdown"] and "完整分组" in report["markdown"]


@pg
@pytest.mark.parametrize("entry", [False, True])
def test_unknown_counts_and_residual(setup, install_control, entry):  # noqa: F811
    def change(data):
        if entry:
            for order in data["orders"]:
                if order["order_id"].startswith("U9-B"):
                    order["is_payment_valid"] = False

    report, evidence = _run(
        setup,
        install_control(
            FIXTURES / "09_unknown_category_preserved.json",
            context_changes={"dimensions": ["category"]},
            input_change=change,
        ),
    )
    assert report["terminal_status"] == "completed"
    facts = _facts(report, "category")
    assert facts["decomposition_residual", None] == evidence[-1]["payload"]["decomposition_residual"] == "0"
    assert "未解释残差 0.00 个百分点" in report["markdown"]
    for i, count in enumerate((0 if entry else 2, 2)):
        assert facts["unknown_paid_orders", i] == facts["unknown_refunded_orders", i] == count
    assert "未知组当前期支付订单 2 笔" in report["quality_summary"]
    assert ("该窗无样本，退款率未定义" in report["markdown"]) == entry
    for claim in report["claims"]:
        if claim["group_id"] == "__unknown__":
            assert claim["evidence_ids"] == report["evidence_refs"]


@pg
@pytest.mark.parametrize(
    "case,texts",
    [
        ("duplicate", ("重复订单主键", "核实并修正重复订单")),
        ("product", ("订单产品复合键关联缺失", "补齐同域、同快照的产品关联")),
        ("watermark", ("退款水位不足", "补齐退款数据")),
        ("immature", ("观察期未成熟", "退款水位不足", "等待", "补齐退款数据")),
        ("immature_only", ("观察期未成熟", "等待")),
        ("empty", ("无有效支付的窗口为基期", "可比时间范围")),
    ],
)
def test_stop_explains_impact_and_remedies(setup, install_control, case, texts):  # noqa: F811
    if case == "duplicate":
        installed = install_duplicate_orders(install_control)
    elif case == "product":
        installed = install_control(
            FIXTURES / "10_missing_product_join_blocks.json",
            normalized=_without_missing_product,
        )
    elif case == "watermark":
        installed = install_control(FIXTURES / "01_maturity_watermark.json")
    elif case == "immature":
        installed = install_control(FIXTURES / "01_maturity_watermark.json", variant="A3-01-IMMATURE")
    elif case == "immature_only":
        # 复用 R04 的单项修复，观察截止仍早一个微秒。
        installed = install_control(
            FIXTURES / "01_maturity_watermark.json",
            variant="A3-01-IMMATURE",
            input_change=lambda d: d["context"]["watermark"].update(refunds_through="2026-09-15T00:00:00Z"),
        )
    else:
        installed = install_control(FIXTURES / "04_zero_denominator_window.json")
    report, evidence = _run(setup, installed)
    assert report["terminal_status"] == "insufficient_evidence" and not report["claims"]
    assert evidence and all(e["evidence_id"] in report["markdown"] for e in evidence)
    assert all(text in report["markdown"] for text in (*texts, "恢复条件", "两窗退款率比较", "修复快照"))
    assert "个百分点" not in report["markdown"] and "组内贡献" not in report["markdown"]
    if case == "immature_only":
        assert "退款水位不足" not in report["markdown"] and "补齐退款数据" not in report["markdown"]
