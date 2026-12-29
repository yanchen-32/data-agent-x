"""从创建事件恢复冻结口径，只按当前主体的有效授权查找。"""

from uuid import UUID

from .evidence_store import EvidenceNotFound, canonical
from .scope import SCOPE_OPTIONAL, SCOPE_REQUIRED, BoundaryError, freeze_scope


def load_task_scope(cur, task_id, auth):
    cur.execute("""SELECT e.frozen_scope,e.snapshot_rule_version,s.scope_id,s.scope_version,s.scope_hash
                   FROM dax_state.task_events e JOIN dax_state.evidence_scopes s USING(task_id)
                   WHERE e.task_id=%s AND e.frozen_scope IS NOT NULL AND s.principal_id=%s
                     AND s.domain_id=%s AND s.auth_version=%s ORDER BY e.state_version LIMIT 1""",
                (str(task_id), auth.principal_id, auth.domain_id, auth.auth_version))
    row = cur.fetchone()
    if not row or row[0] is None:
        raise EvidenceNotFound("任务或冻结口径不可用")
    payload, rule, scope_id, version, digest = row
    try:
        scope = freeze_scope(
            {k: payload[k] for k in SCOPE_REQUIRED | SCOPE_OPTIONAL},
            authorization=auth, domain_id=auth.domain_id, snapshot_id=payload["snapshot_id"],
            scope_id=UUID(str(scope_id)), scope_version=version,
        )
    except BoundaryError:
        raise EvidenceNotFound("当前目录不允许读取该口径") from None
    if (scope.scope_hash != digest or scope.snapshot_rule_version != rule
            or canonical(scope.as_payload()) != canonical(payload)):
        raise EvidenceNotFound("冻结口径与当前授权不一致")
    return scope
