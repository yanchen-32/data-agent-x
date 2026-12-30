"""受理、澄清、取消和读取。短事务提交后才把响应交给 HTTP 层。"""

import logging
from datetime import timedelta
from threading import RLock
from uuid import UUID, uuid4

from .evidence_resolver import EvidenceResolver
from .evidence_store import (
    EvidenceError,
    EvidenceNotFound,
    EvidenceStore,
    canonical,
    fingerprint,
)
from .http_contract import BASELINE, environment_readers, validate
from .investigation_report import REPORT_POLICY
from .provider_run import require_same_run
from .quality_query import QUALITY_PROFILE_VERSION
from .runtime_accounting import Clock, elapsed, timeout, utc
from .runtime_events import append, bind, current, permitted, report_view, task_view
from .runtime_scope import normalize, prepare, region_filter
from .scope import BoundaryError, invalid
from .task_lifecycle import _conflict


def active(cur):
    cur.execute("""SELECT runtime FROM (
                   SELECT DISTINCT ON (managed_task) runtime,phase FROM dax_state.task_events
                   WHERE managed_task IS NOT NULL ORDER BY managed_task,state_version DESC
                   ) recent WHERE phase <> 'terminal'""")
    return [r[0] for r in cur.fetchall()]


def _request_key(cur, now, reader, operation, key, digest, task=None):
    if key is None:
        return None
    lookup = reader.auth.principal_id, operation, fingerprint(key)
    if task is not None:
        cur.execute(
            """INSERT INTO dax_state.request_keys
                       (principal_id,operation,key_hash,request_hash,task_id,accepted_at)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
            (*lookup, digest, str(task), now[1]),
        )
        return None
    cur.execute(
        """SELECT request_hash,task_id FROM dax_state.request_keys WHERE
                   (principal_id,operation,key_hash)=(%s,%s,%s) AND accepted_at>%s
                   ORDER BY accepted_at DESC LIMIT 1""",
        (*lookup, now[1] - timedelta(hours=24)),
    )
    row = cur.fetchone()
    if row:
        if row[0] != digest:
            raise BoundaryError(409, "IDEMPOTENCY_CONFLICT", "该幂等键已用于其他请求")
        return UUID(str(row[1]))
    return None


def _prompt(s, missing, now, limits):
    left = limits["clarification_seconds"] - elapsed(s, now)["human"] / 10**9
    question = "请补充尚缺的调查字段 " + "、".join(missing) + "。"
    if "filters" in missing:
        question += "请在 filters.region_ids 中确认一个获授权的地区 ID。拥有全域权限时可用空数组确认全域。"
    s["clarification"] = {
        "clarification_id": str(uuid4()),
        "fields": missing,
        "question": question,
        "expires_at": utc(now[1] + timedelta(seconds=left)),
    }


class InvestigationTasks:
    def __init__(self, *, readers=environment_readers, store=None, clock=None, limits=None, capacity=None):
        self.readers = readers
        self.clock = clock or Clock()
        self.store = store or EvidenceStore()
        self.lock = RLock()
        self.connections = {}
        self.limits = {**BASELINE["limits"], **(limits or {})}
        self.capacity = {**BASELINE["capacity_design_candidates"], **(capacity or {})}

    def config(self, reader):
        auth = reader.auth
        return {
            "baseline": BASELINE["baseline"],
            "canonicalization_version": "1.2.1",
            "policy": "structured-r0-v1",
            "region_policy": "registered-region-confirmation-v2",
            "report_policy": REPORT_POLICY,
            "accounting_mode": "audited",
            "limits": self.limits,
            "contract": "1.2",
            "sql": "r0-v2",
            "decomposition": "symmetric-dd02-v1.2",
            "target_hash": fingerprint([auth.database.role, auth.database.view_schema]),
            "capacity": self.capacity,
            "metric_version": auth.metric_version,
            "quality": QUALITY_PROFILE_VERSION,
            "domain_id": auth.domain_id,
            "auth_version": auth.auth_version,
            "default_scope": reader.default_scope,
            "default_all_regions": auth.default_all_regions,
            "scope_directory_hash": fingerprint(reader.scopes),
            "snapshots": sorted(
                (x.snapshot_id, x.snapshot_hash, x.knowledge_snapshot_hash, x.rule_version)
                for x in auth.snapshots
                if x.status == "approved"
            ),
        }

    def create(self, reader, request, key=None):
        values = normalize(validate("CreateRequest", request))
        values.setdefault("control_mode", "explicit_cancel")
        if reader.default_scope:
            values.setdefault("requested_scope_id", reader.default_scope)
        filters, region_source = region_filter(reader, values)
        if filters is not None:
            values["filters"] = filters
        config = self.config(reader)
        owner = {
            "principal_id": reader.auth.principal_id,
            "domain_id": reader.auth.domain_id,
            "auth_version": reader.auth.auth_version,
        }
        digest = fingerprint([owner, values, config["canonicalization_version"]])
        del values["question"]
        if filters is None:
            # 冲突的显式输入参与幂等核对，但不能带入后续执行。
            values.pop("filters", None)
        prepare(reader, values)
        with self.lock, self.store._transaction(readonly=False) as cur:
            now = self.clock.now()
            prior = _request_key(cur, now, reader, "create", key, digest)
            if prior:
                s = current(cur, prior)[0]
                return task_view(s, permitted(cur, s, reader), now)
            if "provider_run" in config:
                require_same_run(cur, config["provider_run"])
            live = active(cur)
            if (
                sum(s["phase"] == "queued" for s in live) >= self.capacity["queued_tasks"]
                or sum(s["principal_id"] == reader.auth.principal_id for s in live)
                >= self.capacity["nonterminal_per_principal"]
            ):
                raise BoundaryError(429, "CAPACITY_EXCEEDED", "调查容量已满")
            task = uuid4()
            now = self.clock.now()
            stamp = utc(now[1])
            s = dict(
                **owner,
                task_id=str(task),
                status="validating",
                phase="queued",
                state_version=-1,
                request=values,
                config_hash=fingerprint(config),
                report_policy=config["report_policy"],
                region_source=region_source,
                clarified_fields=[],
                accepted_at=stamp,
                ready_since_at=stamp,
                first_started_at=None,
                terminal_at=None,
                cancel_requested=False,
                answers={},
                chains=[],
                tick=now[0],
                elapsed_ns={"queue": 0, "active": 0, "human": 0, "wall": 0},
                calls=[],
                repairs=0,
                scope_hash=None,
            )
            if "provider" in config:
                s["planner_mode"] = config["provider"]["mode"]
            cur.execute(
                """INSERT INTO dax_state.investigations
                           (task_id,principal_id,domain_id,auth_version,accepted_at,config_hash,config,request_hash)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    str(task),
                    reader.auth.principal_id,
                    reader.auth.domain_id,
                    reader.auth.auth_version,
                    stamp,
                    s["config_hash"],
                    canonical(config),
                    digest,
                ),
            )
            append(cur, s, now)
            _request_key(cur, now, reader, "create", key, digest, task)
            return task_view(s, None, now)

    def clarify(self, reader, task, request, key=None):
        validate("ClarificationRequest", request)
        cid = str(UUID(request["clarification_id"]))
        answers = normalize(request["answers"])
        digest = fingerprint([str(task), cid, answers, reader.auth.auth_version])
        with self.lock, self.store._transaction(readonly=False) as cur:
            s = current(cur, task)[0]
            scope = permitted(cur, s, reader)
            now = self.clock.now()
            old = _request_key(cur, now, reader, "clarify", key, digest)
            if old or cid in s["answers"]:
                if s["answers"].get(cid) != digest or (old and old != task):
                    raise _conflict()
                if not old:
                    _request_key(cur, now, reader, "clarify", key, digest, task)
                return task_view(s, scope, now)
            if (
                s["phase"] != "awaiting_user"
                or fingerprint(self.config(reader)) != s["config_hash"]
                or s["clarification"]["clarification_id"] != cid
                or type(request["expected_state_version"]) is not int
                or request["expected_state_version"] != s["state_version"]
            ):
                raise _conflict()
            if not set(answers).intersection(s["clarification"]["fields"]):
                raise invalid("答案没有补充所需字段")
            for field in ("filters", "requested_scope_id"):
                if field in answers and field in s["request"] and answers[field] != s["request"][field]:
                    raise invalid("补答其他字段时不能更换已确认的调查范围", field)
            proposed = {**s["request"], **answers}
            scope, missing = prepare(reader, proposed)
            now = self.clock.now()
            expired = timeout(s, now, self.limits)
            if expired:
                append(cur, s, now, status=expired[0], phase="terminal", reason=expired[1])
            else:
                s["request"] = proposed
                s["answers"][cid] = digest
                s["clarified_fields"] = sorted(set(s.get("clarified_fields", ())).union(answers))
                if "filters" in answers:
                    s["region_source"] = "clarified"
                if missing:
                    _prompt(s, missing, now, self.limits)
                    append(cur, s, now)
                else:
                    bind(cur, self.store, s, reader, scope)
                    s["ready_since_at"] = utc(now[1])
                    append(cur, s, now, phase="pending_requeue", scope=scope)
                _request_key(cur, now, reader, "clarify", key, digest, task)
                return task_view(s, scope, now)
        raise _conflict()

    def _sync_dispatch(self, s):
        """持锁补记同一调用的派发或用量回执。已结算的调用以持久化记录为准。"""
        session = self.connections.get(s["task_id"])
        sent = session.sent_call if session is not None else None
        if not sent or not s["calls"] or s["phase"] == "terminal":
            return
        call = s["calls"][-1]
        if call["call_id"] != sent["call_id"]:
            return
        if sent["kind"] == "model" and sent["usage"] == "known":
            if call["kind"] != "model" or call["outcome"] != "dispatched":
                return
        elif call["outcome"] != "reserved":
            return
        if (sent["scope_hash"], sent["scope_version"]) != (s["scope_hash"], s["scope_version"]):
            raise EvidenceError("调用与当前口径不一致")
        call.pop("dispatch_window" if sent["kind"] == "model" else "sql_dispatch_window", None)
        call.update(sent)

    def cancel(self, reader, task):
        with self.lock, self.store._transaction(readonly=False) as cur:
            s = current(cur, task)[0]
            scope = permitted(cur, s, reader)
            now = self.clock.now()
            if s["phase"] == "terminal":
                return 200, task_view(s, scope, now)
            self._sync_dispatch(s)
            expired = timeout(s, now, self.limits)
            if expired:
                append(cur, s, now, status=expired[0], phase="terminal", reason=expired[1])
            else:
                s.update(cancel_requested=True, cancel_requested_at=utc(now[1]))
                # 取消只变更阶段。已经接受澄清的任务不得退回 validating。
                append(cur, s, now, phase="cancelling")
                append(cur, s, self.clock.now(), phase="terminal", status="cancelled", reason="USER_CANCELLED")
            connection = self.connections.get(str(task))
        self.interrupt(connection)
        return (200 if expired else 202), task_view(s, scope, now)

    @staticmethod
    def interrupt(connection):
        if connection is not None and not connection.closed:
            try:
                connection.cancel()
            except Exception as exc:  # noqa: BLE001
                # 连接可能已在另一线程关闭，服务器仍有独立 statement_timeout。
                logging.getLogger(__name__).warning("业务连接取消失败 error=%s", type(exc).__name__)

    def read(self, reader, task, *, report=False):
        with self.store._transaction(readonly=True) as cur:
            row = current(cur, task)
            scope = permitted(cur, row[0], reader)
            now = self.clock.now()
            if report:
                return report_view(cur, self.store, reader, scope, row, now)
            return task_view(row[0], scope, now)

    def evidence(self, reader, task, key):
        with self.store._transaction(readonly=True) as cur:
            s = current(cur, task)[0]
            permitted(cur, s, reader)
            if not any(str(key) in chain for chain in s["chains"]):
                raise EvidenceNotFound()
        return EvidenceResolver(self.store, current_reader=lambda: reader.auth).resolve(str(task), str(key))

    def events(self, reader, task, last):
        with self.store._transaction(readonly=True) as cur:
            s = current(cur, task)[0]
            permitted(cur, s, reader)
            if last > s["state_version"] + 1:
                raise BoundaryError(409, "EVENT_CURSOR_EXPIRED", "事件游标不可用")
            cur.execute(
                """SELECT state_version,status,phase,reason_code,runtime->>'updated_at',
                                  runtime->'cancel_requested' FROM dax_state.task_events
                           WHERE managed_task=%s AND state_version>=%s ORDER BY state_version""",
                (str(task), last),
            )
            items = [
                {
                    "event_seq": v + 1,
                    "task_id": str(task),
                    "state_version": v,
                    "status": status,
                    "phase": phase,
                    "reason_code": reason,
                    "updated_at": stamp,
                    "cancel_requested": cancel,
                }
                for v, status, phase, reason, stamp, cancel in cur.fetchall()
            ]
            if len(items) != s["state_version"] + 1 - last:
                raise BoundaryError(409, "EVENT_CURSOR_EXPIRED", "事件游标不可用")
            return items, s["phase"] == "terminal"
