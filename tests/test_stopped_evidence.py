"""真实调查提前停止时，存储执行事实且禁止发布正式指标。"""

from dataclasses import replace
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from dataagentx.claims import build_claims
from dataagentx.cohort_investigation import investigate_dimension, investigate_totals
from dataagentx.evidence_store import EvidenceError, EvidenceStore, canonical
from test_evidence_store import _resolver, requires_state, saved, state_db
from test_g1_postgres_publication import (
    FIXTURES, admin, dimension_request, install_channel_probe, install_control, install_duplicate_orders, request_for,
)

pytestmark = requires_state


def stopped(case, install_control, task):
    if case == "limit":
        auth, scope, _ = install_channel_probe(install_control, 1001)
        result = investigate_dimension(dimension_request(scope, "channel"), scope=scope, authorization=auth)
    elif case == "duplicate":
        auth, scope, _ = install_duplicate_orders(install_control)
    else:
        filename, options = {
            "empty": ("04_zero_denominator_window.json", {}),
            "partial": ("04_zero_denominator_window.json", dict(drop_raw_relation="all")),
            "watermark": ("01_maturity_watermark.json", {}),
            "missing": ("04_zero_denominator_window.json", dict(catalog_rule_version=None)),
        }[case]
        auth, scope, _ = install_control(FIXTURES / filename, **options)
    if case != "limit":
        result = investigate_totals(request_for(scope), scope=scope, authorization=auth)
    return result, dict(task_id=task, scope=scope, authorization=auth)


@pytest.fixture
def task(state_db):
    key = uuid4()
    yield key
    with state_db, state_db.cursor() as cur:
        for table in ("evidences", "evidence_scopes"):
            cur.execute(f"DELETE FROM dax_state.{table} WHERE task_id=%s", (str(key),))


@pytest.mark.parametrize("case,count", [
    ("duplicate", 1), ("partial", 1), ("watermark", 2), ("empty", 2), ("limit", 3),
])
def test_stopped_readback(case, count, install_control, task):
    result, binding = stopped(case, install_control, task)
    ids = EvidenceStore().save(result, **binding)
    assert len(ids) == count
    docs = [EvidenceStore().read(key, **binding) for key in ids]
    envelopes = [doc["envelope"] for doc in docs]
    assert [e["kind"] for e in envelopes] == ["quality"] + ["query"] * (count - 1)
    quality = envelopes[0]
    assert quality["payload"]["comparable"] is False
    assert quality["complete"] is result.quality.complete
    detail = docs[0]["private"]["details"]
    assert detail["outcome"] == ("blocked_by_quality" if case == "duplicate" else "insufficient_evidence")
    assert detail["reasons"] == list(result.reasons) and result.reasons
    if case == "duplicate":
        assert quality["payload"]["issues"] == [
            dict(code="DUPLICATE_ORDER_KEY", count=1, severity="critical", disposition="block")]
        sources = detail["summary"]["issues"][0]["sources"]
        assert [s["source_row_id"] for s in sources] == ["d-row-1", "d-row-2"]
    if case == "partial":
        assert not quality["complete"]
    for doc, item in zip(docs[1:], result.query_evidence, strict=True):
        env = doc["envelope"]
        assert not env["complete"] and env["upstream_ids"] == [str(ids[0])]
        assert env["payload"]["rows"] == []
        assert env["payload"]["truncated"] is item.truncated
        assert doc["private"]["details"] == json.loads(canonical(item.as_record()))
    if case == "limit":
        assert envelopes[-1]["payload"]["truncated"] is True
    resolver = _resolver(binding)
    for key, env in zip(ids, envelopes, strict=True):
        assert resolver.resolve(str(task), str(key)) == (200, env)
        assert resolver.resolve(str(uuid4()), str(key))[0] == 404
        with pytest.raises(ValueError):
            build_claims(resolver, task_id=str(task), analysis_id=str(key), scope=binding["scope"])
    if os.getenv("DAX_STOPPED_DIR"):
        (Path(os.environ["DAX_STOPPED_DIR"]) / f"{case}.json").write_text(canonical(envelopes))


def test_reject_invalid_stopped_records(install_control, task, saved, state_db):
    _, _, good = saved
    duplicate, dq = stopped("duplicate", install_control, task)
    empty, args = stopped("empty", install_control, task)
    missing, no_quality = stopped("missing", install_control, task)
    assert missing.quality is None
    query, = empty.query_evidence
    for forged, binding in (
        (missing, no_quality), (duplicate, args), (empty, dq),
        (replace(duplicate, comparison=good.comparison), dq),
        (replace(empty, _other_dimension_rows=good.dimension_rows), args),
        (replace(duplicate, query_evidence=(query,)), dq),
        (replace(empty, query_evidence=()), args),
        (replace(empty, query_evidence=(replace(query, executed_sql_hash="0" * 64),)), args),
        (replace(empty, query_evidence=good.query_evidence[:1]), args),
        (replace(empty, reasons=("其他",)), args),
        (replace(duplicate, outcome="insufficient_evidence"), dq),
        (replace(empty, outcome="blocked_by_quality"), args),
        (replace(empty, outcome="unknown"), args),
    ):
        with pytest.raises(EvidenceError):
            EvidenceStore().save(forged, **binding)
    with state_db, state_db.cursor() as cur:
        for table in ("evidence_scopes", "evidences"):
            cur.execute(f"SELECT count(*) FROM dax_state.{table} WHERE task_id=%s", (str(task),))
            assert cur.fetchone() == (0,)
