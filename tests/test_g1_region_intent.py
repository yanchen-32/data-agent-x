"""地区范围优先核对原问题、当前快照目录和结构化输入，复用 A3-11 的独立预期。"""

import json
from dataclasses import replace
from uuid import uuid4

import pytest
from test_g1_postgres_publication import (  # noqa: F401
    CHANNEL_FIXTURE,
    admin,
    install_control,
)
from test_http_investigations import URL, create, pg, setup  # noqa: F401

from dataagentx.http_contract import Reader
from dataagentx.runtime_scope import prepare, region_filter
from dataagentx.scope import (
    AuthorizationContext,
    BoundaryError,
    DatabaseTarget,
    SnapshotAccess,
)

NW = "region_northwest"
SE = "region_southeast"
ALL = {"region_ids": []}
NORTH = {"region_ids": [NW]}
SOUTH = {"region_ids": [SE]}


@pytest.fixture
def region_reader():
    fixture = json.loads(CHANNEL_FIXTURE.read_bytes())
    context = fixture["input"]["context"]
    labels = {row["region_id"]: row["label"] for row in fixture["input"]["dimensions"]["regions"]}
    snapshot = SnapshotAccess(
        context["domain_id"],
        context["snapshot_id"],
        fixture["input_sha256"],
        "test_knowledge",
        "a" * 64,
        **context["watermark"],
        registered_regions=labels,
        allowed_regions=None,
        status="approved",
    )
    auth = AuthorizationContext(
        "test_reader",
        snapshot.domain_id,
        1,
        "v1",
        DatabaseTarget(snapshot.domain_id, "dax_runtime_a", "dax_domain_a"),
        (snapshot,),
        default_all_regions=True,
    )
    registration = {"snapshot_id": snapshot.snapshot_id, "region_labels": labels}
    return Reader(auth, "f" * 64, {"orders": registration}, "orders")


@pytest.mark.parametrize(
    "question,supplied,expected,source",
    [
        ("比较两窗的退款率", None, ALL, "default"),
        ("请比较两窗退款率与各组贡献", None, ALL, "default"),
        ("为什么订单退款率上升", None, ALL, "default"),
        ("核对窗口内有效支付订单退款率", None, ALL, "default"),
        ("最近两个支付窗口的订单退款率", None, ALL, "default"),
        ("按渠道和类别分组", None, ALL, "default"),
        ("2026/09/01 退款率", None, ALL, "default"),
        ("只看两窗退款率", None, ALL, "default"),
        ("按地区分组，退款率如何变化？", None, ALL, "default"),
        ("比较两窗的退款率", NORTH, NORTH, "explicit"),
        ("只看西北地区", None, NORTH, "text"),
        ("只看西北地区（region_northwest）", NORTH, NORTH, "explicit"),
        ("只看西北地区（region_northwest）", None, NORTH, "text"),
        ("只看 region_southeast", None, SOUTH, "text"),
        ("全域按地区分组", None, ALL, "text"),
        ("所有地区的退款率如何？", ALL, ALL, "explicit"),
        ("区域不限", None, ALL, "text"),
        ("只看西北", ALL, None, "pending"),
        ("只看西北", SOUTH, None, "pending"),
        ("region_northwest", SOUTH, None, "pending"),
        ("全域", NORTH, None, "pending"),
        ("只看西北（region_southeast）", None, None, "pending"),
        ("西北地区（region_southeast）", SOUTH, None, "pending"),
        ("只看西北和东南地区", None, None, "pending"),
        ("只查某一个地区且又说全域", None, None, "pending"),
        ("全域且只看北京", ALL, None, "pending"),
        ("仅查看北京/上海/华东的退款率", None, None, "pending"),
        ("仅查看北京的退款率", None, None, "pending"),
        ("上海退款率", None, None, "pending"),
        ("上海", None, None, "pending"),
        ("不只看西北", None, None, "pending"),
        ("只看 __unknown__", None, None, "pending"),
        ("只看西北和北京", None, None, "pending"),
        ("只看西北或东南", None, None, "pending"),
        ("西北和全域", None, None, "pending"),
        ("除西北以外的地区", None, None, "pending"),
        ("只看未登记地区", None, None, "pending"),
        ("只看未登记地区", ALL, None, "pending"),
    ],
)
def test_regions_are_resolved_before_defaults(region_reader, question, supplied, expected, source):
    request = {"question": question}
    if supplied is not None:
        request["filters"] = supplied
    assert region_filter(region_reader, request) == (expected, source)


def test_duplicate_label_missing_label_or_wrong_snapshot(region_reader):
    registration = region_reader.scopes["orders"]
    registration["region_labels"] = {NW: "同名", SE: "同名"}
    assert region_filter(region_reader, {"question": "同名地区"}) == (None, "pending")
    registration["region_labels"] = {NW: "北京", SE: "北京东区"}
    assert region_filter(region_reader, {"question": "只看北京东区"}) == (None, "pending")
    registration["region_labels"] = {NW: "全域"}
    assert region_filter(region_reader, {"question": "全域"}) == (None, "pending")
    del registration["region_labels"]
    assert region_filter(region_reader, {"question": "比较两窗的退款率"}) == (ALL, "default")
    assert region_filter(region_reader, {"question": "只看西北地区"}) == (None, "pending")
    assert region_filter(
        region_reader, {"question": "只看西北地区（region_southeast）", "filters": SOUTH}
    ) == (None, "pending")
    assert region_filter(region_reader, {"question": "只看 region_northwest"}) == (NORTH, "text")
    registration["region_labels"] = {"another_snapshot": "西北"}
    with pytest.raises(ConnectionError):
        region_filter(region_reader, {"question": "只看西北地区"})


def test_default_never_grants_access_or_overrides_explicit_all(region_reader):
    region_reader.scopes["orders"]["defaults"] = {"filters": NORTH}
    assert region_filter(region_reader, {"question": "两窗退款率如何变化"}) == (NORTH, "default")
    assert region_filter(region_reader, {"question": "所有地区"}) == (ALL, "text")
    assert region_filter(region_reader, {"question": "东南"}) == (SOUTH, "text")
    restricted = replace(region_reader.auth.snapshots[0], allowed_regions={SE})
    restricted_reader = replace(region_reader, auth=replace(region_reader.auth, snapshots=(restricted,)))
    assert region_filter(restricted_reader, {"question": "退款率如何变化"}) == (None, "pending")
    for question in ("全域", "西北地区", "region_northwest", "region_unregistered"):
        with pytest.raises(BoundaryError) as exc:
            region_filter(restricted_reader, {"question": question})
        assert exc.value.status_code == 403


def test_scope_and_defaults_are_not_mixed(region_reader):
    context = json.loads(CHANNEL_FIXTURE.read_bytes())["input"]["context"]
    request = {
        "question": "西北地区",
        "as_of": context["as_of"],
        "metric_id": context["metric_id"],
        "windows": [context["windows"][k] for k in ("baseline", "current")],
    }
    scope, missing = prepare(region_reader, request)
    assert not missing and scope.region_ids == (NW,)
    second_registration = {"snapshot_id": scope.snapshot_id, "region_labels": {SE: "西北"}}
    region_reader.scopes["second"] = second_registration
    alternate, _ = prepare(region_reader, {**request, "requested_scope_id": "second"})
    assert alternate.region_ids == (SE,) and alternate.scope_hash != scope.scope_hash
    assert prepare(region_reader, {**request, "filters": SOUTH}) == (None, ["filters"])


def _answer(task, answers):
    return {
        "clarification_id": task["clarification"]["clarification_id"],
        "expected_state_version": task["state_version"],
        "answers": answers,
    }


def _counts(client, path):
    report = client.get(path + "/report").json()
    key = report["evidence_refs"][1]
    rows = client.get(path + "/evidence/" + key).json()["payload"]["rows"]
    return [[r["paid_orders"], r["refunded_orders"]] for r in rows]


def _oracle(name):
    expected = json.loads(CHANNEL_FIXTURE.read_bytes())["expected"][name]
    return [[expected[w]["N"], expected[w]["U"]] for w in ("baseline", "current")]


@pg
def test_single_region_name_and_id_reach_same_approved_orders(setup):  # noqa: F811
    client, runtime, readers, payload = setup
    r = readers[0]
    readers[0] = replace(r, auth=replace(r.auth, default_all_regions=True))
    payload.pop("filters")
    for question in ("只看西北地区", "只看西北地区（region_northwest）", "只看 region_northwest"):
        path, _ = create(client, {**payload, "question": question})
        assert runtime.run_once()
        task = client.get(path).json()
        assert task["scope"]["filters"] == NORTH
        assert _counts(client, path) == _oracle("metrics")
    path, _ = create(client, {**payload, "question": "全域退款率变化"})
    assert runtime.run_once()
    assert client.get(path).json()["scope"]["filters"] == ALL
    assert _counts(client, path) == _oracle("unfiltered_counterexample")


@pg
def test_conflict_requires_explicit_answer_after_partial_reply(setup):  # noqa: F811
    client, runtime, readers, payload = setup
    r = readers[0]
    r.scopes["north"]["defaults"] = {"filters": SOUTH}
    readers[0] = replace(r, auth=replace(r.auth, default_all_regions=True))
    as_of = payload.pop("as_of")
    payload.update(question="只看西北地区", filters=ALL)
    key = {"Idempotency-Key": str(uuid4())}
    path, _ = create(client, payload, headers=key)
    assert client.post(URL, json={**payload, "filters": SOUTH}, headers=key).status_code == 409
    assert runtime.run_once()
    waiting = client.get(path).json()
    assert waiting["status"] == "needs_clarification"
    assert set(waiting["clarification"]["fields"]) == {"filters", "as_of"}
    endpoint = path + "/clarifications"
    partial = client.post(endpoint, json=_answer(waiting, {"as_of": as_of})).json()
    assert partial["scope"] is None and partial["budget"]["tool_calls_sent"] == 0
    assert partial["clarification"]["fields"] == ["filters"]
    assert "filters.region_ids" in partial["clarification"]["question"]
    denied = _answer(partial, {"filters": {"region_ids": ["other_domain"]}})
    assert client.post(endpoint, json=denied).status_code == 403
    assert client.get(path).json() == partial
    answer = _answer(partial, {"filters": NORTH})
    accepted = client.post(endpoint, json=answer).json()
    assert accepted["scope"]["filters"] == NORTH
    assert accepted["phase"] == "pending_requeue" and accepted["budget"]["tool_calls_sent"] == 0
    assert client.post(endpoint, json=answer).json() == accepted
    assert runtime.run_once()
    assert client.get(path).json()["scope"] == accepted["scope"]
    assert create(client, payload, headers=key) == (path, client.get(path).json())
    assert client.post(endpoint, json=_answer(partial, {"filters": ALL})).status_code == 409
    assert _counts(client, path) == _oracle("metrics")
    with runtime.store._transaction(readonly=True) as cur:
        cur.execute(
            "SELECT runtime FROM dax_state.task_events WHERE task_id=%s ORDER BY state_version",
            (accepted["task_id"],),
        )
        records = [row[0] for row in cur.fetchall()]
    assert all(payload["question"] not in json.dumps(item, ensure_ascii=False) for item in records)
    assert records[-1]["clarified_fields"] == ["as_of", "filters"]
    assert records[-1]["region_source"] == "clarified"


@pg
def test_default_is_disclosed_and_does_not_replace_unknown_area(setup):  # noqa: F811
    client, runtime, readers, payload = setup
    r = readers[0]
    r.scopes["north"]["defaults"] = {"filters": NORTH}
    readers[0] = replace(r, auth=replace(r.auth, default_all_regions=True))
    payload.pop("filters")
    path, task = create(client, payload)
    assert any("默认" in text for text in task["limitations"])
    assert runtime.run_once()
    assert _counts(client, path) == _oracle("metrics")
    pending, _ = create(client, {**payload, "question": "请查询未登记地区的退款率"})
    assert runtime.run_once()
    task = client.get(pending).json()
    assert task["phase"] == "awaiting_user" and task["scope"] is None
    answer = _answer(task, {"filters": ALL})
    assert client.post(pending + "/clarifications", json=answer).json()["scope"]["filters"] == ALL
    assert runtime.run_once()
    assert _counts(client, pending) == _oracle("unfiltered_counterexample")
    fresh, new_task = create(client, payload)
    assert fresh not in (pending, path)
    assert runtime.run_once()
    assert client.get(fresh).json()["scope"]["filters"] == NORTH
    assert any("默认" in text for text in new_task["limitations"])
    assert _counts(client, fresh) == _oracle("metrics")


@pg
def test_answer_cannot_replace_confirmed_region_while_completing_business_fields(setup):  # noqa: F811
    client, runtime, _, payload = setup
    as_of = payload.pop("as_of")
    path, _ = create(client, payload)
    assert runtime.run_once()
    prompt = client.get(path).json()
    assert prompt["clarification"]["fields"] == ["as_of"]
    endpoint = path + "/clarifications"
    swap = _answer(prompt, {"as_of": as_of, "filters": ALL})
    assert client.post(endpoint, json=swap).status_code == 400
    assert client.get(path).json() == prompt
    answered = client.post(endpoint, json=_answer(prompt, {"as_of": as_of})).json()
    assert answered["scope"]["filters"] == NORTH
    assert runtime.run_once()
    assert _counts(client, path) == _oracle("metrics")
