"""独立 PostgreSQL 连接上的任务迁移、授权关系与终态竞争。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from threading import Barrier
from uuid import uuid4

import pytest

from dataagentx.evidence_store import EvidenceError, EvidenceNotFound, EvidenceStore
from dataagentx.scope import BoundaryError
from dataagentx.task_lifecycle import TaskLifecycle
from test_evidence_store import admin, install_control, saved, state_db
from test_stopped_evidence import stopped

pytestmark = pytest.mark.skipif(os.getenv("DAX_G107_TEST") != "1", reason="需要隔离任务库")


@pytest.fixture
def lifecycle(state_db):
    service = TaskLifecycle(EvidenceStore())
    tasks = []

    def create(binding):
        args = dict(scope=binding["scope"], authorization=binding["authorization"])
        task = service.create(**args)
        tasks.append((str(task),))
        return dict(task_id=task, **args)

    yield service, create
    with state_db, state_db.cursor() as cur:
        for table in ("task_events", "evidences", "evidence_scopes"):
            cur.executemany(f"DELETE FROM dax_state.{table} WHERE task_id=%s", tasks)


def test_completed_and_illegal_edges(lifecycle, saved, install_control):
    service, create = lifecycle
    foreign, binding, result = saved
    args = create(binding)
    assert service.read(**args)["phase"] == "queued"
    with pytest.raises(BoundaryError) as invalid:
        service.finish(foreign, **args, expected_version=0)
    assert invalid.value.status_code == 409
    service.start(**args, expected_version=0)
    ids = service.store.save(result, **args)
    with pytest.raises(BoundaryError):
        service.start(**args, expected_version=1)
    with pytest.raises(EvidenceNotFound):
        service.finish(foreign, **args, expected_version=1)
    with pytest.raises(EvidenceError):
        service.finish(ids[:-1], **args, expected_version=1)
    with pytest.raises(EvidenceError):
        service.finish((ids[0], ids[2], ids[1], ids[3]), **args, expected_version=1)
    _, other = stopped("empty", install_control, args["task_id"])
    with pytest.raises(EvidenceNotFound):
        service.finish(ids, **other, expected_version=1)
    with pytest.raises(BoundaryError):
        service.finish(ids, **(args | dict(authorization=replace(args["authorization"], principal_id="stranger"))),
                       expected_version=1)
    assert service.read(**args)["status"] == "running"
    service.finish(ids, **args, expected_version=1)
    final = TaskLifecycle(EvidenceStore()).read(**args)
    assert (final["status"], final["state_version"], final["reason_code"]) == ("completed", 2, None)
    assert final["body"]["task_id"] == str(args["task_id"])
    assert final["body"]["scope_hash"] == args["scope"].scope_hash
    assert final["body"]["evidence_refs"] == list(map(str, ids))
    assert len(final["body"]["claims"]) == 12
    for version in (1, 2):
        with pytest.raises(BoundaryError) as conflict:
            service.finish(ids, **args, expected_version=version)
        assert conflict.value.status_code == 409
    assert service.read(**args) == final


@pytest.mark.parametrize("case", ["duplicate", "partial", "empty", "watermark", "limit"])
def test_stopped_terminal(lifecycle, install_control, case):
    service, create = lifecycle
    result, binding = stopped(case, install_control, uuid4())
    args = create(binding)
    service.start(**args, expected_version=0)
    ids = service.store.save(result, **args)
    if len(ids) > 1:
        with pytest.raises(EvidenceError):
            service.finish(ids[:-1], **args, expected_version=1)
    service.finish(ids, **args, expected_version=1)
    final = service.read(**args)
    assert final["status"] == "insufficient_evidence" and final["reason_code"] == "DATA_NOT_COMPARABLE"
    assert final["body"] == dict(task_id=str(args["task_id"]), scope_hash=args["scope"].scope_hash,
                                 evidence_refs=list(map(str, ids)), claims=[], outcome=result.outcome,
                                 reasons=list(result.reasons))


def test_first_terminal_wins(lifecycle, saved, monkeypatch, state_db):
    service, create = lifecycle
    _, binding, result = saved
    args = create(binding)
    service.start(**args, expected_version=0)
    ids = service.store.save(result, **args)
    barrier = Barrier(2)
    original = service._current

    def read_together(cur, binding):
        value = original(cur, binding)
        barrier.wait(timeout=10)
        return value

    def submit(_):
        try:
            service.finish(ids, **args, expected_version=1)
        except BoundaryError as error:
            return error.status_code
        return 200

    monkeypatch.setattr(service, "_current", read_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, range(2))) == [200, 409]
    with state_db, state_db.cursor() as cur:
        cur.execute("SELECT status FROM dax_state.task_events WHERE task_id=%s ORDER BY state_version",
                    (str(args["task_id"]),))
        assert cur.fetchall() == [("validating",), ("running",), ("completed",)]
