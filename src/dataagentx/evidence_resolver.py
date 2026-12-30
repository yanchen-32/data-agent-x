"""getEvidence 的服务端边界，认证和任务目录由服务端装配。"""

from collections.abc import Callable
from uuid import UUID, uuid4

from .evidence_store import EvidenceNotFound, EvidenceStore
from .scope import (
    AuthorizationContext,
    BoundaryError,
    ScopeSpec,
    authenticated,
    invalid,
)
from .task_directory import load_task_scope


def _path_uuid(value: str, field: str) -> UUID:
    if type(value) is str and len(value) == 36:
        try:
            parsed = UUID(value)
        except ValueError:
            pass
        else:
            if str(parsed) == value.lower():
                return parsed
    raise invalid("路径参数须为 UUID", field)


def _error(status, code, message, *, retryable=False, details=None):
    return status, {"request_id": str(uuid4()), "error": {
        "code": code, "message": message, "retryable": retryable, "details": details or {},
    }}


def _authorized_read(current_reader, task_id, operation):
    try:
        auth = authenticated(current_reader())
        task = _path_uuid(task_id, "task_id")
        return operation(task, auth)
    except BoundaryError as exc:
        if exc.status_code == 401:
            return _error(401, "UNAUTHENTICATED", "需要有效身份")
        if exc.status_code == 400:
            fields = [f for f in exc.fields if f in ("task_id", "evidence_id")]
            return _error(400, "INVALID_REQUEST", "请求格式无效", details={"fields": fields})
        # 此入口不接收显式域或地区，授权失效与对象不存在对外一致。
    except EvidenceNotFound:
        pass
    except ConnectionError:
        return _error(503, "DEPENDENCY_UNAVAILABLE", "证据服务暂不可用", retryable=True)
    except Exception:  # noqa: BLE001
        # 不能把损坏的 JSON、驱动错误或内部依赖关系传给请求方。
        return _error(500, "INTERNAL_ERROR", "证据读取失败")
    return _error(404, "NOT_FOUND", "未找到证据")



class EvidenceResolver:
    """每次解析重新获取有本人证据读取能力的身份及其可见任务的冻结 Scope。"""

    def __init__(self, store: EvidenceStore, *,
                 current_reader: Callable[[], AuthorizationContext | None],
                 task_scope: Callable[[UUID, AuthorizationContext], ScopeSpec | None] | None = None):
        self._store = store
        self._current_reader = current_reader
        self._task_scope = task_scope

    def resolve(self, task_id: str, evidence_id: str) -> tuple[int, dict]:
        def read(task, auth):
            key = _path_uuid(evidence_id, "evidence_id")
            if self._task_scope is not None:
                # 兼容尚未接入任务事件的内部证据测试。
                scope = self._task_scope(task, auth)
                if scope is None:
                    raise EvidenceNotFound()
                document = self._store.read(key, task_id=task, scope=scope, authorization=auth)
            else:
                with self._store._transaction(readonly=True) as cur:
                    scope = load_task_scope(cur, task, auth)
                    binding = self._store._binding(task, scope, auth)
                    self._store._require_binding(cur, binding)
                    # 兼容早期没有 runtime 列的独立生命周期。受管任务只能公开已提交的引用。
                    cur.execute("""SELECT phase, jsonb_typeof(to_jsonb(e)->'runtime'), to_jsonb(e)->'runtime'->'chains'
                                   FROM dax_state.task_events e WHERE task_id=%s
                                   ORDER BY state_version DESC LIMIT 1""", (str(task),))
                    phase, managed, chains = cur.fetchone()
                    if managed not in (None, "null") and (
                        phase != "terminal" or not chains or not any(str(key) in chain for chain in chains)
                    ):
                        raise EvidenceNotFound()
                    document = self._store._read_bound(cur, binding, key, task, scope)
                    if document["envelope"]["kind"] == "knowledge":
                        from .knowledge_evidence import verify_reference
                        from .runtime_events import current

                        state = current(cur, task)[0]
                        plan = state.get("knowledge")
                        if (state["status"] != "completed" or not plan or not chains
                                or len(chains[-1]) != len(plan["required"])
                                or str(key) not in chains[-1]):
                            raise EvidenceNotFound()
                        verify_reference(state, scope, document, chains[-1].index(str(key)))
            return 200, document["envelope"]

        return _authorized_read(self._current_reader, task_id, read)
