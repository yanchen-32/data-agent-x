"""公开字段的最小服务层投影。缺少账本和时钟，不能直接充当完整 HTTP 响应。"""

from datetime import timezone
from uuid import UUID

from .evidence_resolver import _authorized_read, _error
from .evidence_store import EvidenceError, EvidenceStore, canonical
from .scope import SCHEMA_VERSION
from .task_directory import load_task_scope
from .task_lifecycle import TaskLifecycle, _terminal


def _task_projection(task, scope, event):
    stamp = event["recorded_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dict(schema_version=SCHEMA_VERSION, task_id=str(task), scope=scope.as_payload(),
                status=event["status"], phase=event["phase"], state_version=event["state_version"],
                reason_code=event["reason_code"], updated_at=stamp,
                terminal_at=stamp if event["phase"] == "terminal" else None,
                clarification=None, limitations=["当前仅支持已冻结口径的调查，未提供预算与计时账目。"])


def _report_projection(store, cur, task, binding, scope, event):
    body = event["body"]
    refs = body["evidence_refs"]
    if (not event["report_id"] or event["report_version"] != 1
            or not 1 <= len(refs) <= 4 or len(set(refs)) != len(refs)):
        raise EvidenceError("报告身份或引用无效")
    docs = [store._read_bound(cur, binding, UUID(key), task, scope) for key in refs]
    status, reason, verified = _terminal(task, scope, docs)
    if (status != event["status"] or reason != event["reason_code"]
            or canonical(verified) != canonical(body)):
        raise EvidenceError("终态正文与证据不一致")
    report = dict(schema_version=SCHEMA_VERSION, report_id=str(UUID(str(event["report_id"]))),
                  report_version=event["report_version"], task_id=str(task), terminal_status=status,
                  scope_hash=scope.scope_hash, claims=body["claims"], evidence_refs=refs)
    if status == "completed":
        report.update({k: body[k] for k in ("quality_summary", "limitations", "markdown")})
    else:
        summary = "；".join(body["reasons"])
        report.update(quality_summary=summary, limitations=["证据不足，未发布退款率比较或贡献分解。"],
                      markdown=f"# 调查证据不足\n\n{summary}。\n\n未发布退款率比较或贡献分解。\n")
    return report


class TaskViews:
    """认证读取者由服务端提供，调用者只提交任务路径 ID。"""

    def __init__(self, store: EvidenceStore, *, current_reader):
        self._tasks = TaskLifecycle(store)
        self._current_reader = current_reader

    def task(self, task_id: str):
        return self._read(task_id, report=False)

    def report(self, task_id: str):
        return self._read(task_id, report=True)

    def _read(self, task_id, *, report):
        def read(task, auth):
            store = self._tasks.store
            with store._transaction(readonly=True) as cur:
                scope = load_task_scope(cur, task, auth)
                binding = store._binding(task, scope, auth)
                event = self._tasks._current(cur, binding)
                if not report:
                    return 200, _task_projection(task, scope, event)
                if event["phase"] != "terminal":
                    return _error(409, "REPORT_NOT_READY", "调查报告尚未就绪")
                return 200, _report_projection(store, cur, task, binding, scope, event)

        return _authorized_read(self._current_reader, task_id, read)
