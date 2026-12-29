"""单进程、单执行槽。调度线程负责到期和撤权，业务连接由工作线程独占。"""

import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event, Lock, Thread
from uuid import UUID

from .cohort_investigation import investigate_dimension, investigate_totals
from .evidence_store import EvidenceNotFound, fingerprint
from .http_contract import directory
from .investigation_tasks import InvestigationTasks, _prompt, active
from .postgres_query import connect_postgres
from .runtime_accounting import (
    LimitReached,
    dispatch,
    elapsed,
    reserve,
    settle,
    timeout,
    utc,
)
from .runtime_events import append, bind, current, permitted, report_view, verified_body
from .runtime_scope import prepare

logger = logging.getLogger(__name__)


class Stopped(Exception):
    """当前任务已经关闭新调用。"""


class InvestigationRuntime(InvestigationTasks):
    def __init__(self, *, connect=connect_postgres, **kwargs):
        super().__init__(**kwargs)
        self.connect = connect
        self.slot = Lock()
        self.stopping = Event()

    def _reader(self, cur, s):
        for r in directory(self.readers):
            if r.auth.principal_id == s["principal_id"]:
                scope = permitted(cur, s, r)
                if fingerprint(self.config(r)) != s["config_hash"]:
                    break
                return r, scope
        raise EvidenceNotFound()

    @contextmanager
    def _gate(self, task):
        with self.lock, self.store._transaction(readonly=False) as cur:
            s = current(cur, task)[0]
            if s["phase"] == "terminal":
                raise Stopped()
            try:
                reader, scope = self._reader(cur, s)
            except EvidenceNotFound:
                append(cur, s, self.clock.now(), status="failed", phase="terminal", reason="AUTH_REVOKED")
            else:
                now = self.clock.now()
                expired = timeout(s, now, self.limits)
                if not expired:
                    yield cur, s, now, reader, scope
                    return
                append(cur, s, now, status=expired[0], phase="terminal", reason=expired[1])
        raise Stopped()

    def _stop(self, task, status, reason):
        with self.lock, self.store._transaction(readonly=False) as cur:
            s = current(cur, task)[0]
            if s["phase"] != "terminal":
                now = self.clock.now()
                status, reason = timeout(s, now, self.limits) or (status, reason)
                append(cur, s, now, status=status, phase="terminal", reason=reason)

    @contextmanager
    def _tool(self, task, name):
        with self._gate(task) as (cur, s, now, _, _):
            if s["status"] != "running" or s["cancel_requested"]:
                raise Stopped()
            call = reserve(s, self.limits, name)
            call.update(logical_operation_id=call["call_id"], attempt=1, scope_version=s["scope_version"])
            append(cur, s, now)
        with self._gate(task) as (cur, s, now, _, _):
            left = self.limits["active_seconds"] - elapsed(s, now)["active"] / 10**9
            if name != "analysis.run":
                left = min(left, self.limits["sql_seconds"])
            dispatch(s["calls"][-1], now, left)
            append(cur, s, now)
        outcome = "error"
        try:
            yield max(1, int(left * 1000))
            outcome = "returned"
        finally:
            with self._gate(task) as (cur, s, now, _, _):
                settle(s["calls"][-1], now, outcome)
                append(cur, s, now)

    def _execute(self, task):
        with self._gate(task) as (cur, s, now, reader, scope):
            if s["phase"] not in ("queued", "pending_requeue"):
                return
            s["first_started_at"] = s["first_started_at"] or utc(now[1])
            append(cur, s, now, phase="executing", status="validating")
            if scope is None:
                scope, missing = prepare(reader, s["request"])
                if missing:
                    now = self.clock.now()
                    _prompt(s, missing, now, self.limits)
                    append(cur, s, now, status="needs_clarification", phase="awaiting_user")
                    return
                bind(cur, self.store, s, reader, scope)
                frozen = scope
            else:
                frozen = None
            append(cur, s, self.clock.now(), status="running", scope=frozen)

        def connect(target):
            connection = self.connect(target)
            with self.lock:
                self.connections[str(task)] = connection
            return connection

        def tool(name):
            return self._tool(task, name)

        chains = []
        for dimension in scope.dimensions or (None,):
            with self._gate(task):
                pass
            options = {"scope": scope, "authorization": reader.auth, "tool": tool}
            if dimension is None:
                spec = {"template_id": "cohort_totals", "scope_hash": scope.scope_hash}
                result = investigate_totals(spec, connect=connect, **options)
            else:
                spec = {
                    "template_id": "cohort_by_dimension",
                    "scope_hash": scope.scope_hash,
                    "dimension": dimension,
                }
                result = investigate_dimension(spec, connect=connect, **options)
            if not result.quality:
                self._stop(task, "insufficient_evidence", "QUALITY_EVIDENCE_MISSING")
                return
            with self._gate(task):
                pass
            keys = self.store.save(result, task_id=task, **options)
            chain = [str(key) for key in keys]
            if result.outcome != "ready":
                chains = [chain]
                break
            chains.append(chain)

        with self._gate(task) as (cur, s, now, reader, scope):
            status, reason, body = verified_body(cur, self.store, reader, scope, task, chains)
            now = self.clock.now()
            expired = timeout(s, now, self.limits)
            if expired:
                append(cur, s, now, status=expired[0], phase="terminal", reason=expired[1])
                return
            s["chains"] = chains
            append(cur, s, now, status=status, phase="terminal", reason=reason, body=body)
            report_view(cur, self.store, reader, scope, current(cur, task), now)

    def sweep(self, *, restart=False):
        """每轮同时检查等待与执行中的任务。重启后不跨进程外推单调时间。"""
        interrupts = []
        ready = []
        with self.lock, self.store._transaction(readonly=False) as cur:
            for s in active(cur):
                now = self.clock.now()
                if restart:
                    # 仅用 UTC 恢复全程观测，进程停机期间不推断排队、执行或人工用量。
                    accepted = datetime.fromisoformat(s["accepted_at"].replace("Z", "+00:00"))
                    wall_us = (now[1] - accepted) // timedelta(microseconds=1)
                    s["elapsed_ns"]["wall"] = max(s["elapsed_ns"]["wall"], wall_us * 1000)
                    for call in s["calls"]:
                        if call["outcome"] == "dispatched":
                            call["tick"] = now[0] - max(0, s["tick"] - call["tick"])
                    s["tick"] = now[0]
                    expired = ("failed", "PROCESS_RESTARTED")
                else:
                    expired = timeout(s, now, self.limits)
                    try:
                        self._reader(cur, s)
                    except EvidenceNotFound:
                        expired = ("failed", "AUTH_REVOKED")
                if expired:
                    append(cur, s, now, status=expired[0], phase="terminal", reason=expired[1])
                    interrupts.append(self.connections.get(s["task_id"]))
                elif s["phase"] in ("queued", "pending_requeue"):
                    ready.append((s["ready_since_at"], s["task_id"]))
        for connection in interrupts:
            self.interrupt(connection)
        return UUID(min(ready)[1]) if ready else None

    def run_once(self, task=None):
        if not self.slot.acquire(blocking=False):
            return False
        try:
            task = task or self.sweep()
            if task is None:
                return False
            try:
                self._execute(task)
            except Stopped:
                pass
            except LimitReached:
                self._stop(task, "budget_exceeded", "CALL_BUDGET_EXCEEDED")
            except Exception as exc:  # noqa: BLE001
                logger.error("调查执行失败 task=%s error=%s", task, type(exc).__name__)
                self._stop(task, "failed", "EXECUTION_FAILED")
            finally:
                with self.lock:
                    self.connections.pop(str(task), None)
            return True
        finally:
            self.slot.release()

    def queue_stats(self):
        """仅供内部调度观察，按累计等待披露尚未进入执行槽的任务。"""
        with self.store._transaction(readonly=True) as cur:
            live = active(cur)
            now = self.clock.now()
            return {
                phase: [elapsed(s, now)["queue"] // 10**6 for s in live if s["phase"] == phase]
                for phase in ("queued", "pending_requeue")
            }

    def _supervise(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = None
            while not self.stopping.wait(0.1):
                try:
                    if running and running.done():
                        finished, running = running, None
                        finished.result()
                    task = self.sweep()
                    if task and not running:
                        running = pool.submit(self.run_once, task)
                except Exception as exc:  # noqa: BLE001
                    logger.error("调查调度失败 error=%s", type(exc).__name__)

    @contextmanager
    def lifespan(self):
        # 进程级互斥，单独连接只持 advisory lock，不占用长事务。
        lease = self.store._connect()
        try:
            lease.autocommit = True
            with lease.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(170011, 121)")
                if not cur.fetchone()[0]:
                    raise RuntimeError("已有调查进程持有执行权")
            self.sweep(restart=True)
            self.stopping.clear()
            supervisor = Thread(target=self._supervise, daemon=True)
            supervisor.start()
            try:
                yield
            finally:
                self.stopping.set()
                supervisor.join()
        finally:
            lease.close()
