"""登记策略独立于自然语言问题、HTTP 入参和模型提议。"""

from types import SimpleNamespace

import pytest

from dataagentx.knowledge_policy import registered_plans

TARGET = {"document_id": "refund", "document_version": "v1", "start": 0}
PLAN = {"query": "退款规则", "top_k": 5, "required": [TARGET]}


def test_only_explicit_scopes_can_search():
    entry = {"knowledge": PLAN}
    assert registered_plans(SimpleNamespace(scopes={"old": {}, "new": entry})) == {"new": PLAN}


@pytest.mark.parametrize(
    "change",
    [
        {"query": " "},
        {"query": "甲" * 4097},
        {"top_k": True},
        {"top_k": 6},
        {"required": []},
        {"required": [TARGET, TARGET.copy()]},
        {"required": [dict(TARGET, start=1)]},
        {"required": [dict(TARGET, start=False)]},
        {"required": [dict(TARGET, document_version="")]},
        {"top_k": 1, "required": [TARGET, dict(TARGET, start=700)]},
        {"domain_id": "foreign"},
    ],
)
def test_broken_registration_never_falls_back_to_optional_knowledge(change):
    reader = SimpleNamespace(scopes={"north": {"knowledge": PLAN | change}})
    with pytest.raises(ConnectionError):
        registered_plans(reader)
