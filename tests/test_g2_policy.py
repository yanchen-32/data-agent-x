"""离线校验受信动作、反馈分支、用量估算和服务器配置上限。"""

from hashlib import sha256
from uuid import uuid4

import pytest
from test_scope_query_spec import context, freeze, scope_request  # noqa: F401

from dataagentx.agent_policy import PlanFailure, Repairable, authorize_action
from dataagentx.agent_provider import MockProvider
from dataagentx.evidence_store import canonical
from dataagentx.http_contract import Reader, validate
from dataagentx.investigation_runtime import InvestigationRuntime


@pytest.fixture
def policy(context, scope_request):  # noqa: F811
    scope = freeze(scope_request, context)
    return {
        "scope": scope,
        "auth": context,
        "expected": "sql.query",
        "dimension": "category",
        "query_ids": [],
    }


def _request(policy):
    return {
        "action_type": "tool",
        "contract_version": "1.2",
        "tool_name": "sql.query",
        "arguments": {
            "template_id": "cohort_by_dimension",
            "dimension": "category",
            "scope_hash": policy["scope"].scope_hash,
        },
        "input_evidence_ids": [],
        "decision_summary": "不可信的外部文本",
    }


@pytest.mark.parametrize("text", ["{", "{}", "[]", "null", "NaN", '{"a":1,"a":2}', "x" * 65537])
def test_invalid_decision_is_bounded(policy, text):
    with pytest.raises(Repairable, match="MODEL_INVALID_RESPONSE"):
        authorize_action(text, **policy)


@pytest.mark.parametrize(
    "change",
    [
        {"sql": "unregistered"},
        {"dimension": "region"},
        {"dimension": "channel"},
        {"template_id": "unknown"},
        {"scope_hash": "0" * 64},
        {"filters": {"region_ids": []}},
    ],
)
def test_only_current_query_allowed(policy, change):
    action = _request(policy)
    decision = authorize_action(canonical(action), **policy)
    assert decision.arguments == action["arguments"] and "不可信" not in decision.summary
    action["arguments"].update(change)
    with pytest.raises(PlanFailure, match="ACTION_DENIED"):
        authorize_action(canonical(action), **policy)


@pytest.mark.parametrize(
    "tool,args",
    [
        ("metric_catalog.get", {"metric_id": "refund_rate_order_horizon"}),
        ("knowledge.search", {"query": "定义", "top_k": 1}),
        ("quality.check", {}),
    ],
)
def test_schema_coverage_does_not_enable_a_tool(policy, tool, args):
    request = _request(policy)
    if tool != "metric_catalog.get":
        args = dict(args, scope_hash=policy["scope"].scope_hash)
    request.update(tool_name=tool, arguments=args)
    validate("AgentAction", request)
    with pytest.raises(PlanFailure, match="ACTION_DENIED"):
        authorize_action(canonical(request), **policy)


def test_two_queries_must_be_exactly_the_same_in_both_references(policy):
    ids = [str(uuid4()), str(uuid4())]
    args = {
        "operator": "decompose_rate_change",
        "scope_hash": policy["scope"].scope_hash,
        "query_evidence_ids": ids,
    }
    action = dict(
        _request(policy),
        tool_name="analysis.run",
        input_evidence_ids=ids,
        arguments=args,
    )
    policy.update(query_ids=ids, expected="analysis.run")
    assert authorize_action(canonical(action), **policy).name == "analysis.run"
    for altered in (ids[:1], ids[::-1], [ids[1]] * 2):
        with pytest.raises(PlanFailure, match="ACTION_DENIED"):
            authorize_action(canonical(dict(action, input_evidence_ids=altered)), **policy)
    with pytest.raises(PlanFailure, match="ACTION_DENIED"):
        authorize_action(
            canonical(dict(action, arguments=dict(args, operator="rank_contributors"))),
            **policy,
        )


def test_finish_cannot_add_unverified_content(policy):
    policy.update(expected="finish")
    action = {
        "action_type": "finish",
        "candidate_claims": [],
        "limitations": ["未经核验的数字"],
    }
    with pytest.raises(PlanFailure, match="ACTION_DENIED"):
        authorize_action(canonical(action), **policy)


def test_mock_branches_on_tool_result_alone(policy):
    provider = MockProvider()
    ids = [str(uuid4()), str(uuid4())]
    observations = [
        {
            "name": "sql.query",
            "template_id": template,
            "result": {"evidence_ids": [key], "complete": True, "truncated": False},
        }
        for template, key in zip(("cohort_totals", "cohort_by_dimension"), ids, strict=True)
    ]
    data = {
        "scope": policy["scope"].as_payload(),
        "turn": 1,
        "completed_dimensions": [],
        "observations": observations,
    }
    request = provider.prepare_request(data, 500)
    assert provider.estimate_input(request) == (len(request.encode()) + 2) // 3
    handle = provider.begin(request, str(uuid4()))
    response = provider.normalize_response(provider.await_result(handle, 2))
    assert response.usage[0] == provider.estimate_input(request)
    assert (
        authorize_action(response.text, **dict(policy, query_ids=ids, expected="analysis.run")).name
        == "analysis.run"
    )
    observations[-1]["result"].update(complete=False, truncated=True)
    assert provider.propose(data)["action_type"] == "finish"
    provider.abort_local(handle)
    with pytest.raises(InterruptedError):
        provider.await_result(handle, 2)


@pytest.mark.parametrize(
    "key,value",
    [
        ("model_calls", 9),
        ("tool_calls", 13),
        ("input_tokens", 20001),
        ("output_tokens", 4001),
        ("semantic_repairs_per_task", 3),
        ("transient_retries_per_operation", 3),
        ("active_seconds", 121),
    ],
)
def test_reject_inflated_runtime_limits(context, key, value):  # noqa: F811
    reader = Reader(context, sha256(b"test").hexdigest(), {})
    runtime = InvestigationRuntime(provider=MockProvider(), limits={key: value})
    with pytest.raises(ValueError, match="冻结上限"):
        runtime.config(reader)
