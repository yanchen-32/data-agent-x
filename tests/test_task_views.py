"""使用真实任务事件目录，所有读取端均重新实例化。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
import os
from threading import Event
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


@pytest.mark.parametrize("case", ["duplicate", "partial", "watermark", "empty", "limit"])
def test_insufficient_projection(lifecycle, install_control, case):
    service, create = lifecycle
    result, binding = stopped(case, install_control, uuid4())
    args = create(binding)
    service.start(**args, expected_version=0)
    ids = service.store.save(result, **args)
    service.finish(ids, **args, expected_version=1)
    task = str(args["task_id"])
    views = TaskViews(EvidenceStore(), current_reader=lambda: binding["authorization"])
    code, view = views.task(task)
    assert code == 200 and set(view) == TASK_FIELDS
    assert view["reason_code"] == "DATA_NOT_COMPARABLE" and view["status"] == "insufficient_evidence"
    status, report = views.report(task)
    assert status == 200 and set(report) == REPORT_FIELDS
    assert report["terminal_status"] == "insufficient_evidence" and report["claims"] == []
    assert report["evidence_refs"] == list(map(str, ids))
    assert all(reason in report["markdown"] for reason in result.reasons)
    summary = "；".join(result.reasons)
    assert report["quality_summary"] == summary
    assert report["markdown"] == f"# 调查证据不足\n\n{summary}。\n\n未发布退款率比较或贡献分解。\n"
    assert report["limitations"] == ["证据不足，未发布退款率比较或贡献分解。"]
    resolver = EvidenceResolver(EvidenceStore(), current_reader=lambda: binding["authorization"])
    for i, key in enumerate(report["evidence_refs"]):
        code, envelope = resolver.resolve(task, key)
        assert code == 200 and "private" not in envelope
        if i == 0:
            assert envelope["kind"] == "quality" and envelope["payload"]["comparable"] is False
        else:
            assert envelope["kind"] == "query" and envelope["complete"] is False
            assert envelope["payload"]["rows"] == []
            assert envelope["payload"]["truncated"] is (case == "limit" and i == 2)
    assert views.task(task) == (200, view) and views.report(task) == (200, report)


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


def _events(conn, task):
    # 每次使用新的只读观察快照，比对整行及 xmin，防止同值覆盖被遗漏。
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT xmin::text, to_jsonb(e) FROM dax_state.task_events e
                       WHERE task_id=%s ORDER BY state_version""", (task,))
        return cur.fetchall()


@pytest.mark.parametrize("rollback", [False, True], ids=["commit", "rollback"])
def test_terminal_visibility(lifecycle, saved, state_db, monkeypatch, rollback):
    service, create = lifecycle
    _, binding, result = saved
    args = create(binding)
    task = str(args["task_id"])
    service.start(**args, expected_version=0)
    ids = service.store.save(result, **args)
    reader = lambda: args["authorization"]
    views = TaskViews(EvidenceStore(), current_reader=reader)
    resolver = EvidenceResolver(EvidenceStore(), current_reader=reader)
    before = _events(state_db, task)
    assert [row["status"] for _, row in before] == ["validating", "running"]
    inserted, release = Event(), Event()
    transaction = service.store._transaction

    class AbortCommit(Exception):
        pass

    @contextmanager
    def pause_before_commit(*, readonly):
        with transaction(readonly=readonly) as cur:
            yield cur
            # 生产 finish 已完成 INSERT，当前事务可见报告，尚未离开连接上下文。
            cur.execute("""SELECT status,report_id,body FROM dax_state.task_events
                           WHERE task_id=%s AND state_version=2""", (task,))
            status, report_id, body = cur.fetchone()
            assert status == "completed" and report_id and len(body["claims"]) == 12
            inserted.set()
            assert release.wait(timeout=20)
            if rollback:
                raise AbortCommit()

    def assert_running():
        code, view = views.task(task)
        assert code == 200 and view["status"] == "running" and view["state_version"] == 1
        assert view["terminal_at"] is None and set(view) == TASK_FIELDS
        code, error = views.report(task)
        assert code == 409 and set(error) == {"request_id", "error"}
        assert error["error"] == dict(code="REPORT_NOT_READY", message="调查报告尚未就绪",
                                      retryable=False, details={})
        assert _events(state_db, task) == before

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(service.store, "_transaction", pause_before_commit)
        writer = pool.submit(service.finish, ids, **args, expected_version=1)
        try:
            assert inserted.wait(timeout=20)
            assert_running()
            # 证据已由更早的独立事务提交，可见不代表终态报告已经提交。
            assert resolver.resolve(task, str(ids[-1]))[0] == 200
        finally:
            release.set()
        if rollback:
            with pytest.raises(AbortCommit):
                writer.result(timeout=20)
        else:
            writer.result(timeout=20)

    if rollback:
        assert_running()
        service.finish(ids, **args, expected_version=1)
    committed = _events(state_db, task)
    assert len(committed) == 3 and committed[:2] == before
    event = committed[-1][1]
    assert event["state_version"] == 2 and event["status"] == "completed"
    code, view = views.task(task)
    assert code == 200 and view["status"] == event["status"] and view["state_version"] == 2
    # PostgreSQL 的 JSON 时间会省略微秒末尾的零，Python 3.10 不能直接解析四位小数。
    fmt = "%Y-%m-%dT%H:%M:%S" + (".%f" if "." in event["recorded_at"] else "") + "%z"
    assert datetime.fromisoformat(view["terminal_at"].replace("Z", "+00:00")) == datetime.strptime(
        event["recorded_at"], fmt)
    code, report = views.report(task)
    assert code == 200 and report["report_id"] == event["report_id"]
    assert report["report_version"] == event["report_version"] and report["terminal_status"] == view["status"]
    assert all(report[key] == value for key, value in event["body"].items())
    for _ in range(3):
        fresh = TaskViews(EvidenceStore(), current_reader=reader)
        assert fresh.task(task) == (200, view)
        assert fresh.report(task) == (200, report)
    assert _events(state_db, task) == committed
