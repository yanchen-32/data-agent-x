"""分段只读查询和持久化分析输入的独立核对。"""

from contextlib import contextmanager
from dataclasses import replace
from fractions import Fraction
from uuid import UUID, uuid4

import pytest
from test_evidence_store import state_db  # noqa: F401
from test_g1_postgres_publication import (  # noqa: F401
    CHANNEL_FIXTURE,
    admin,
    install_channel_probe,
    install_control,
)
from test_http_investigations import Clock, pg
from test_task_lifecycle import lifecycle  # noqa: F401

from dataagentx.agent_evidence import analysis_inputs, archive_analysis, archive_queries
from dataagentx.cohort_investigation import continue_dimension, investigate_totals
from dataagentx.evidence_store import EvidenceError, EvidenceStore, _analysis_document
from dataagentx.http_contract import BASELINE
from dataagentx.postgres_query import connect_postgres
from dataagentx.runtime_accounting import (
    LimitReached,
    budget,
    dispatch,
    reserve,
    settle,
)
from dataagentx.scope import BoundaryError


def _state(scope=None):
    return {
        "task_id": str(uuid4()),
        "calls": [],
        "repairs": 0,
        "scope_hash": scope.scope_hash if scope else "a" * 64,
        "scope_version": 1,
    }


@contextmanager
def _meter(state, name, *, model=False):
    now = Clock().now()
    call = reserve(
        state,
        BASELINE["limits"],
        name,
        kind="model" if model else "tool",
        estimate=2500 if model else 0,
        cap=500 if model else 0,
    )
    call.update(logical_operation_id=call["call_id"], attempt=1, scope_version=1)
    dispatch(call, now, 10)
    yield call["call_id"] if name == "analysis.run" else None
    settle(call, now, "returned")


def test_three_dimension_budget_before_scheduling():
    state = _state()
    for _ in range(3):
        for name in (
            "quality.check",
            "sql.query",
            "plan",
            "sql.query",
            "plan",
            "analysis.run",
        ):
            with _meter(state, name, model=name == "plan"):
                pass
    with _meter(state, "finish", model=True):
        pass
    ledger = budget(state, 0)
    assert (ledger["tool_calls_sent"], ledger["model_calls_sent"]) == (12, 7)
    with pytest.raises(LimitReached):
        reserve(state, BASELINE["limits"], "sql.query")
    with _meter(state, "retry", model=True):
        pass
    with pytest.raises(LimitReached), _meter(state, "retry", model=True):
        pass


def _install(install, *, truncated=False):
    if truncated:
        return install_channel_probe(install, 1001)[:2]
    return install(CHANNEL_FIXTURE, context_changes={"dimensions": ["channel"]})[:2]


def _split(scope, auth, state):
    args = {
        "scope": scope,
        "authorization": auth,
        "tool": lambda name: _meter(state, name),
    }
    base = investigate_totals({"template_id": "cohort_totals", "scope_hash": scope.scope_hash}, **args)
    request = {
        "template_id": "cohort_by_dimension",
        "scope_hash": scope.scope_hash,
        "dimension": "channel",
    }
    return base, request, dict(args, connect=connect_postgres)


@pg
@pytest.mark.parametrize("fault", ["none", "swapped", "different", "changed", "missing", "truncated"])
def test_bound_inputs_after_reopen(install_control, lifecycle, state_db, fault):  # noqa: F811
    auth, scope = _install(install_control, truncated=fault == "truncated")
    tasks, new = lifecycle
    binding = new({"scope": scope, "authorization": auth})
    tasks.start(**binding, expected_version=0)
    task = binding["task_id"]
    state = dict(_state(scope), task_id=str(task))
    base, request, args = _split(scope, auth, state)
    result = continue_dimension(request, base, **args)
    with tasks.store._transaction(readonly=False) as cur:
        keys = archive_queries(tasks.store, cur, state, scope, auth, result)
    assert len(keys) == 3
    store = EvidenceStore()
    ids = keys[1:]
    if fault == "swapped":
        ids.reverse()
    elif fault == "different":
        ids[0] = str(uuid4())
    elif fault in ("changed", "missing"):
        with state_db, state_db.cursor() as cur:
            if fault == "changed":
                cur.execute(
                    """UPDATE dax_state.evidences SET document=replace(document,'channel','other')
                               WHERE evidence_id=%s""",
                    (ids[1],),
                )
            else:
                cur.execute("DELETE FROM dax_state.evidences WHERE evidence_id=%s", (keys[0],))
    with store._transaction(readonly=True) as cur:
        if fault != "none":
            with pytest.raises(EvidenceError):
                analysis_inputs(store, cur, state, scope, auth, ids, "channel")
            assert len(state["calls"]) == 3
            return
        hydrated, docs = analysis_inputs(store, cur, state, scope, auth, ids, "channel")
    assert hydrated.comparison.absolute_change_ratio == Fraction(5, 12)
    assert hydrated.query_evidence == result.query_evidence
    with _meter(state, "analysis.run") as call_id:
        analysis = _analysis_document(task, scope, hydrated, docs[1:], call_id=call_id)
    with store._transaction(readonly=False) as cur:
        keys.append(archive_analysis(store, cur, state, scope, auth, docs, analysis))
    assert store.read(UUID(keys[-1]), **binding)["envelope"]["upstream_ids"] == ids
    tasks.finish(tuple(map(UUID, keys)), expected_version=1, **binding)
    assert tasks.read(**binding)["status"] == "completed"


@pg
@pytest.mark.parametrize("fault", ["reconstructed", "hash", "rule", "status", "refund_watermark"])
def test_recheck_before_group(install_control, admin, fault):  # noqa: F811
    auth, scope = _install(install_control)
    state = _state(scope)
    base, request, args = _split(scope, auth, state)
    if fault == "reconstructed":
        base = replace(base)
    else:
        update = {
            "hash": "input_sha256=repeat('c',64)",
            "rule": "rule_version='other'",
            "status": "status='quarantined'",
            "refund_watermark": "refunds_through=refunds_through + interval '1 second'",
        }[fault]
        with admin, admin.cursor() as cur:
            cur.execute(
                "UPDATE dax_raw.snapshots SET " + update + " WHERE snapshot_id=%s",
                (scope.snapshot_id,),
            )
            assert cur.rowcount == 1
    with pytest.raises((ValueError, BoundaryError)):
        continue_dimension(request, base, **args)
    assert [c["name"] for c in state["calls"]] == ["quality.check", "sql.query"]
