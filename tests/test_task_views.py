"""使用真实任务事件目录，所有读取端均重新实例化。"""

from dataclasses import replace
from datetime import datetime
import os
from uuid import UUID, uuid4

import pytest

from dataagentx.evidence_resolver import EvidenceResolver
from dataagentx.evidence_store import EvidenceStore
from dataagentx.task_views import TaskViews
from test_evidence_store import admin, install_control, saved, state_db
from test_stopped_evidence import stopped
from test_task_lifecycle import lifecycle

pytestmark = pytest.mark.skipif(os.getenv("DAX_G107_TEST") != "1", reason="需要隔离任务库")
TASK_FIELDS = set("schema_version task_id status phase state_version reason_code updated_at scope "
                  "clarification limitations terminal_at".split())
REPORT_FIELDS = set("schema_version report_id report_version task_id scope_hash terminal_status claims "
                    "evidence_refs limitations quality_summary markdown".split())


def test_persisted_projections(lifecycle, saved, state_db):
    service, create = lifecycle
    foreign, binding, result = saved
    args = create(binding)
    task = str(args["task_id"])
    reader = lambda: args["authorization"]
    views = TaskViews(EvidenceStore(), current_reader=reader)
    resolver = EvidenceResolver(EvidenceStore(), current_reader=reader)
    for version, status in enumerate(("validating", "running", "completed")):
        code, data = views.task(task)
        assert code == 200 and set(data) == TASK_FIELDS
        assert data["scope"] == args["scope"].as_payload()
        assert (data["status"], data["state_version"]) == (status, version)
        datetime.strptime(data["updated_at"], "%Y-%m-%dT%H:%M:%S.%fZ")
        assert data["terminal_at"] == (data["updated_at"] if version == 2 else None)
        if version < 2:
            assert views.report(task)[0] == 409
        if version == 0:
            service.start(**args, expected_version=0)
        if version == 1:
            ids = service.store.save(result, **args)
            assert resolver.resolve(task, str(ids[1]))[0] == 200
            service.finish(ids, **args, expected_version=1)
    status, report = views.report(task)
    assert status == 200 and set(report) == REPORT_FIELDS
    assert UUID(report["report_id"]).version == 4 and report["report_version"] == 1
    assert report["terminal_status"] == "completed" and len(report["claims"]) == 12
    assert report["markdown"] == service.read(**args)["body"]["markdown"]
    assert TaskViews(EvidenceStore(), current_reader=reader).report(task) == (200, report)
    for key in report["evidence_refs"]:
        assert resolver.resolve(task, key) == (200, service.store.read(UUID(key), **args)["envelope"])
    assert resolver.resolve(str(binding["task_id"]), str(foreign[1]))[0] == 404
    other = create(binding)
    assert resolver.resolve(str(other["task_id"]), str(ids[1]))[0] == 404
    assert resolver.resolve(task, str(uuid4()))[0] == 404
    with state_db, state_db.cursor() as cur:
        cur.execute("""UPDATE dax_state.task_events SET body=jsonb_set(body,'{markdown}','"forged"')
                       WHERE task_id=%s AND state_version=2""", (task,))
    code, error = views.report(task)
    assert code == 500 and "forged" not in str(error)


@pytest.mark.parametrize("case", ["duplicate", "empty", "limit"])
def test_insufficient_projection(lifecycle, install_control, case):
    service, create = lifecycle
    result, binding = stopped(case, install_control, uuid4())
    args = create(binding)
    service.start(**args, expected_version=0)
    ids = service.store.save(result, **args)
    service.finish(ids, **args, expected_version=1)
    task = str(args["task_id"])
    views = TaskViews(EvidenceStore(), current_reader=lambda: binding["authorization"])
    assert views.task(task)[1]["reason_code"] == "DATA_NOT_COMPARABLE"
    status, report = views.report(task)
    assert status == 200 and set(report) == REPORT_FIELDS
    assert report["terminal_status"] == "insufficient_evidence" and report["claims"] == []
    assert report["evidence_refs"] == list(map(str, ids))
    assert all(reason in report["markdown"] for reason in result.reasons)
    assert "%" not in report["markdown"] and "outcome" not in report


def test_all_reads_reauthorize(lifecycle, saved, state_db):
    service, create = lifecycle
    _, binding, result = saved
    args = create(binding)
    service.start(**args, expected_version=0)
    ids = service.store.save(result, **args)
    service.finish(ids, **args, expected_version=1)
    task, key = str(args["task_id"]), str(ids[0])
    auth = current = args["authorization"]
    reader = lambda: current
    views = TaskViews(EvidenceStore(), current_reader=reader)
    resolver = EvidenceResolver(EvidenceStore(), current_reader=reader)

    def check(path, expected):
        for code, data in (views.task(path), views.report(path), resolver.resolve(path, key)):
            assert code == expected
            if code != 200:
                assert set(data) == {"request_id", "error"}
                assert all(x not in str(data) for x in (task, key, args["scope"].scope_hash))
                if code == 404:
                    assert data["error"]["code"] == "NOT_FOUND"

    check(task, 200)
    check(str(uuid4()), 404)
    check("invalid", 400)
    for current in (replace(auth, principal_id="someone_else"), replace(auth, auth_version=2),
                    replace(auth, snapshots=()), replace(auth, metric_version="changed")):
        check(task, 404)
    for field in (dict(allowed_regions=frozenset()), dict(status="staged"), dict(rule_version="new"),
                  dict(snapshot_hash="0" * 64)):
        current = replace(auth, snapshots=(replace(auth.snapshots[0], **field),))
        check(task, 404)
    current = None
    check("invalid", 401)
    current = auth
    with state_db, state_db.cursor() as cur:
        cur.execute("UPDATE dax_state.task_events SET frozen_scope=NULL WHERE task_id=%s AND state_version=0",
                    (task,))
    check(task, 404)
