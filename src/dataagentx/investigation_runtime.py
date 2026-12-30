"""单进程、单执行槽。调度线程负责到期和撤权，业务连接由工作线程独占。"""

import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event, Lock, Thread
from time import monotonic
from uuid import UUID, uuid4

from .agent_dispatch import KNOWLEDGE_POLICY, OUTPUT_CAP, POLICY, recover_dispatch
from .agent_policy import PlanFailure
from .agent_provider import PlanningProvider
from .cohort_investigation import investigate_dimension, investigate_totals
from .evidence_store import EvidenceError, EvidenceNotFound, fingerprint
from .http_contract import BASELINE, directory
from .investigation_agent import run_agent
from .investigation_tasks import InvestigationTasks, _prompt, active
from .knowledge_policy import POLICY_VERSION, RETRIEVAL, registered_plans
from .provider_run import ProviderRun, RunLimitReached
from .runtime_accounting import (
    LimitReached,
    Stopped,
    budget,
    dispatch,
    elapsed,
    reserve,
    settle,
    timeout,
    utc,
)
from .runtime_events import append, bind, current, permitted, report_view, verified_body
from .runtime_postgres import (
    ReadSession,
    RuntimeSession,
    SqlReservation,
    StatementTimeout,
    connect_runtime,
)
from .runtime_scope import prepare

logger = logging.getLogger(__name__)


class InvestigationRuntime(InvestigationTasks):
    def __init__(self, *, connect=connect_runtime, provider: PlanningProvider | None = None,
                 provider_run: ProviderRun | None = None, **kwargs):
        super().__init__(**kwargs)
        self.connect = connect
        self.provider = provider
        self.provider_run = provider_run
        self.slot = Lock()
        self.stopping = Event()

    def config(self, reader):
        config = super().config(reader)
        plans = registered_plans(reader)
        if plans:
            config.update(knowledge_plans=plans, retrieval_policy=POLICY_VERSION,
                          retrieval=RETRIEVAL, knowledge_action_hash=fingerprint(KNOWLEDGE_POLICY))
        if self.provider_run is not None and self.provider is None:
            raise ConnectionError("审计运行缺少规划器")
        if self.provider is not None:
            for name, maximum in BASELINE["limits"].items():
                limit = self.limits[name]
                if type(maximum) is int and (type(limit) is not int or not 0 <= limit <= maximum):
                    raise ValueError("规划额度不能超过冻结上限")
            provider = self.provider.configuration()
            if self.provider_run is not None:
                config["provider_run"] = self.provider_run.configuration(provider, OUTPUT_CAP)
            elif provider.get("mode") != "mock":
                raise ConnectionError("真实模型调用须先登记运行和计量策略")
            config.update(policy="bounded-feedback-v1", provider=provider,
                          action_policy_hash=fingerprint(POLICY), output_cap=OUTPUT_CAP)
        return config

    def _reader(self, cur, s):
        for r in directory(self.readers):
            if r.auth.principal_id == s["principal_id"]:
                scope = permitted(cur, s, r)
                if fingerprint(self.config(r)) != s["config_hash"]:
                    break
                return r, scope
        raise EvidenceNotFound()

    def _check(self, cur, s):
        """到界结算不依赖目录。查授权期间也会消耗当前阶段的时间。"""
        now = self.clock.now()
        expired = timeout(s, now, self.limits)
        if expired:
            return now, expired, None
        access = failure = None
        try:
            access = self._reader(cur, s)
        except EvidenceNotFound:
            failure = ("failed", "AUTH_REVOKED")
        except ConnectionError:
            failure = ("failed", "DEPENDENCY_UNAVAILABLE")
        now = self.clock.now()
        return now, timeout(s, now, self.limits) or failure, access

    @contextmanager
    def _gate(self, task):
        with self.lock, self.store._transaction(readonly=False) as cur:
            s = current(cur, task)[0]
            if s["phase"] == "terminal":
                raise Stopped()
            self._sync_dispatch(s)
            now, failure, access = self._check(cur, s)
            if failure is None:
                reader, scope = access
                yield cur, s, now, reader, scope
                return
            append(cur, s, now, status=failure[0], phase="terminal", reason=failure[1])
        raise Stopped()

    def _stop(self, task, status, reason):
        with self.lock, self.store._transaction(readonly=False) as cur:
            s = current(cur, task)[0]
            if s["phase"] != "terminal":
                self._sync_dispatch(s)
                now = self.clock.now()
                status, reason = timeout(s, now, self.limits) or (status, reason)
                append(cur, s, now, status=status, phase="terminal", reason=reason)

    def _remaining(self, s, now):
        return self.limits["active_seconds"] - elapsed(s, now)["active"] / 10**9

    @staticmethod
    def _reservation(s, call_id):
        call = s["calls"][-1]
        if (
            call["call_id"] != call_id
            or call["scope_hash"] != s["scope_hash"]
            or call["scope_version"] != s["scope_version"]
            or call["outcome"] != "reserved"
        ):
            raise EvidenceError("工具预留与当前调查不匹配")
        return call

    @contextmanager
    def _sql_gate(self, task, session, reservation):
        with self._gate(task) as (cur, s, now, _, _):
            if (s["status"] != "running" or s["cancel_requested"]
                    or self.connections.get(str(task)) is not session or session.cancelled.is_set()):
                raise Stopped()
            left = min(10, self.limits["sql_seconds"], self._remaining(s, now))
            if left <= 0:
                raise LimitReached()
            call = self._reservation(s, reservation.call_id) if reservation is not None else None
            yield cur, s, now, call, left

    def _send_sql(self, task, session, reservation, begin):
        """业务库启动和应用库记账无法原子提交。仅对计量 SQL 预先持久化派发窗口。"""
        if reservation is not None:
            with self._sql_gate(task, session, reservation) as (cur, s, now, call, left):
                call["sql_dispatch_window"] = {
                    "opened_at": utc(now[1]),
                    "deadline": utc(now[1] + timedelta(seconds=left)),
                }
                append(cur, s, now)
        # 提交窗口期间可能已取消、撤权或到期。持锁重新裁决并启动，锁外等结果。
        with self._sql_gate(task, session, reservation) as (cur, s, now, call, left):
            deadline = monotonic() + left
            if call is None:
                begin()
                return deadline
            del call["sql_dispatch_window"]
            dispatch(call, now, left)
            try:
                begin()
            except Exception:
                # 驱动异常不能证明未发。保留本次调用身份，禁止重试或释放。
                settle(call, self.clock.now(), "unknown")
                call["reason_code"] = "SQL_DISPATCH_UNKNOWN"
                raise
            finally:
                # 同进程内，回执追加或提交失败仍可由 _sync_dispatch 补回。
                session.sent_call = call.copy()
            append(cur, s, now)
        return deadline

    @contextmanager
    def _tool(self, task, name, *, session=None):
        with self._gate(task) as (cur, s, now, _, _):
            if s["status"] != "running" or s["cancel_requested"]:
                raise Stopped()
            call = reserve(s, self.limits, name)
            call.update(logical_operation_id=call["call_id"], attempt=1, scope_version=s["scope_version"])
            append(cur, s, now)
            call_id = call["call_id"]
            left = min(10, self.limits["sql_seconds"], self._remaining(s, now))
        outcome = "error"
        try:
            if name == "analysis.run":
                # 本地确定性算术没有网络等待。登记后不允许取消先于算子启动。
                with self.lock:
                    with self._gate(task) as (cur, s, now, _, _):
                        dispatch(self._reservation(s, call_id), now, self._remaining(s, now))
                        append(cur, s, now)
                    yield call_id
            elif name == "knowledge.search":
                # 本地工具由应用库接收。计量提交后再读获批清单，排名期间不持事务和锁。
                with self._gate(task) as (cur, s, now, _, _):
                    if (session is None or not s.get("knowledge")
                            or s["status"] != "running" or s["cancel_requested"]):
                        raise PlanFailure("ACTION_DENIED")
                    dispatch(self._reservation(s, call_id), now, self._remaining(s, now))
                    self.connections[str(task)] = session
                    append(cur, s, now)
                yield call_id
            else:
                yield SqlReservation(call_id, max(1, int(left * 1000)))
            outcome = "returned"
        finally:
            with self._gate(task) as (cur, s, now, _, _):
                call = s["calls"][-1]
                if call["call_id"] != call_id:
                    raise EvidenceError("不能结算其他调用")
                if call["outcome"] == "reserved":
                    call["outcome"] = "released"
                elif call["outcome"] != "unknown":
                    settle(call, now, outcome)
                append(cur, s, now)

    def _execute(self, task):
        with self._gate(task) as (cur, s, now, reader, scope):
            if s["phase"] not in ("queued", "pending_requeue"):
                return
            if s["phase"] == "pending_requeue":
                # 充分答复已在澄清事务中冻结口径。重入只切换计时阶段，不再发 validating。
                if scope is None or not s["first_started_at"] or s["status"] != "needs_clarification":
                    raise EvidenceError("重入任务缺少首次执行记录或已冻结口径")
                append(cur, s, now, phase="executing", status="running")
            else:
                s["first_started_at"] = utc(now[1])
                append(cur, s, now, phase="executing", status="validating")
                scope, missing = prepare(reader, s["request"])
                now = self.clock.now()
                expired = timeout(s, now, self.limits)
                if expired:
                    append(cur, s, now, status=expired[0], phase="terminal", reason=expired[1])
                    return
                if missing:
                    _prompt(s, missing, now, self.limits)
                    append(cur, s, now, status="needs_clarification", phase="awaiting_user")
                    return
                bind(cur, self.store, s, reader, scope)
                append(cur, s, self.clock.now(), status="running", scope=scope)

        def connect(target):
            def send(session, reservation, begin):
                return self._send_sql(task, session, reservation, begin)

            with self._gate(task) as (_, state, _, current_reader, _):
                if state["status"] != "running" or current_reader.auth.database != target:
                    raise Stopped()
                ledger = budget(state, 0)
                if (ledger["tool_calls_sent"] >= self.limits["tool_calls"]
                        or ledger["usage_reconciliation_status"] == "estimate_exceeded"):
                    raise LimitReached()
                connection = RuntimeSession(self.connect(target), send)
                self.connections[str(task)] = connection
                return connection

        def tool(name):
            return self._tool(task, name)

        if self.provider is not None or s.get("knowledge"):
            run_agent(self, task, scope, reader, connect, tool, knowledge=s.get("knowledge"))
            return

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

        self._finish(task, chains)

    def _evidence_snapshot(self, cur, task, reader, scope, chains):
        """批量比对两次事务看到的完整原文及绑定，不依赖文档自报的摘要。"""
        binding = self.store._binding(task, scope, reader.auth)
        self.store._require_binding(cur, binding)
        # 在同一任务内，多个维度可以共用已签发的质量与总体证据。
        keys = list(dict.fromkeys(key for chain in chains for key in chain))
        cur.execute(
            """SELECT evidence_id::text, encode(sha256(convert_to(document, 'UTF8')), 'hex')
               FROM dax_state.evidences
               WHERE (task_id,domain_id,scope_id,scope_version,scope_hash)=(%s,%s,%s,%s,%s)
                 AND evidence_id=ANY(%s::uuid[])
               ORDER BY evidence_id""",
            (*binding[:5], keys),
        )
        rows = cur.fetchall()
        if not keys or len(rows) != len(keys):
            raise EvidenceError("终态证据缺失或重复")
        return binding, rows

    @contextmanager
    def _verification_cursor(self, task):
        # 先交接中断句柄，再获取只读快照。交接前发生的取消由 current 读回终态。
        session = ReadSession()
        with self.lock:
            self.connections[str(task)] = session
        try:
            with self.store._transaction(readonly=True) as cur, session.reading(cur, self.limits["sql_seconds"]):
                yield cur
        finally:
            session.close()

    def _finish(self, task, chains):
        # 在同一只读快照内生成候选正文并二次核验，不占用取消和超时结算的锁。
        with self._verification_cursor(task) as cur:
            initial = current(cur, task)[0]
            if initial["phase"] == "terminal":
                return
            now, failure, access = self._check(cur, initial)
            if failure is None:
                reader, scope = access
                snapshot = self._evidence_snapshot(cur, task, reader, scope, chains)
                status, reason, body = verified_body(
                    cur, self.store, reader, scope, task, chains, state=initial,
                    _legacy="report_policy" not in initial
                )
                report_id = uuid4()
                draft = dict(initial, phase="terminal", status=status, reason_code=reason, chains=chains,
                             elapsed_ns=elapsed(initial, now), terminal_at=utc(now[1]))
                report_view(cur, self.store, reader, scope, (draft, body, report_id, 1), now)
        if failure:
            self._stop(task, *failure)
            return

        # 重新裁决当前授权、版本和证据。核验期间若其他终态先提交，_gate 阻止覆盖。
        with self._gate(task) as (cur, s, _, reader, scope):
            if (s["state_version"] != initial["state_version"]
                    or self._evidence_snapshot(cur, task, reader, scope, chains) != snapshot):
                raise EvidenceError("核验期间任务或证据发生变化")
            now = self.clock.now()
            expired = timeout(s, now, self.limits)
            if expired:
                append(cur, s, now, status=expired[0], phase="terminal", reason=expired[1])
                return
            s["chains"] = chains
            append(cur, s, now, status=status, phase="terminal", reason=reason, body=body, report_id=report_id)

    def sweep(self, *, restart=False):
        """每轮同时检查等待与执行中的任务。重启后不跨进程外推单调时间。"""
        interrupts = []
        ready = []
        with self.lock, self.store._transaction(readonly=False) as cur:
            for s in active(cur):
                self._sync_dispatch(s)
                if restart:
                    now = self.clock.now()
                    # 仅用 UTC 恢复全程观测，进程停机期间不推断排队、执行或人工用量。
                    accepted = datetime.fromisoformat(s["accepted_at"].replace("Z", "+00:00"))
                    wall_us = (now[1] - accepted) // timedelta(microseconds=1)
                    s["elapsed_ns"]["wall"] = max(s["elapsed_ns"]["wall"], wall_us * 1000)
                    for call in s["calls"]:
                        recover_dispatch(call)
                        if call["outcome"] == "dispatched":
                            call["tick"] = now[0] - max(0, s["tick"] - call["tick"])
                    s["tick"] = now[0]
                    expired = ("failed", "PROCESS_RESTARTED")
                else:
                    now, expired, _ = self._check(cur, s)
                    # 目录暂不可读时不调度该任务，继续处理其他任务及累计到期。
                    if expired and expired[1] == "DEPENDENCY_UNAVAILABLE":
                        continue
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
            except RunLimitReached as exc:
                self._stop(task, "budget_exceeded", str(exc))
            except LimitReached:
                self._stop(task, "budget_exceeded", "CALL_BUDGET_EXCEEDED")
            except PlanFailure as exc:
                self._stop(task, "failed", str(exc))
            except StatementTimeout:
                self._stop(task, "failed", "DB_TIMEOUT")
            except Exception as exc:  # noqa: BLE001
                logger.error("调查执行失败 task=%s error=%s", task, type(exc).__name__)
                self._stop(task, "failed", "EXECUTION_FAILED")
            finally:
                with self.lock:
                    session = self.connections.pop(str(task), None)
                    if session is not None and not session.closed:
                        session.close()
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
