"""同一审计运行的模型请求与费用准入。沿用单进程执行锁和任务事件事务。"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from types import MappingProxyType
from uuid import UUID

from .evidence_store import EvidenceError, canonical, fingerprint
from .provider_audit import audit_run, preflight_provider
from .runtime_accounting import LimitReached


class RunLimitReached(LimitReached):
    """尚未发起本次请求，运行级额度已不足。"""


@dataclass(frozen=True, slots=True)
class ProviderRun:
    """由服务端登记，不接受 HTTP 入参。冻结字段为无凭据、仅含标量的运行配置。"""

    run_id: UUID
    binding: Mapping

    def __post_init__(self):
        if type(self.run_id) is not UUID:
            raise ValueError("模型运行需要服务端 UUID")
        preflight_provider(self.binding)
        object.__setattr__(self, "binding", MappingProxyType(dict(self.binding)))

    def configuration(self, provider, cap):
        b = self.binding
        if provider.get("mode") == "mock":
            identity = "mock", provider.get("version")
        else:
            identity = provider.get("provider"), provider.get("model")
        if (
            provider.get("mode") not in ("mock", "real")
            or identity != (b["provider"], b["model"])
            or provider.get("estimator") != b["full_input_estimator"]
            or cap > b["max_output_tokens"]
        ):
            raise ConnectionError("登记运行与规划器能力不一致")
        capabilities = {"usage_policy", "cancellation_policy", "max_output_tokens"}
        if provider["mode"] == "real" and (
            b["provider"] == "mock"
            or set(provider) != {"mode", "provider", "model", "estimator"} | capabilities
            or any(provider.get(k) != b[k] for k in capabilities)
        ):
            raise ConnectionError("模型用量、取消策略及额度须与登记配置一致")
        return {"run_id": str(self.run_id), "binding": dict(b)}

    def _history(self, cur, task):
        # 只取每个任务最新事件。历史版本包含先前所有调用，直接相加会重复计费。
        cur.execute(
            """SELECT i.task_id::text, i.config, i.config_hash, e.runtime->>'config_hash',
                      e.runtime->'calls'
               FROM dax_state.investigations i LEFT JOIN LATERAL (
                  SELECT runtime FROM dax_state.task_events
                  WHERE managed_task=i.task_id ORDER BY state_version DESC LIMIT 1
               ) e ON true
               WHERE i.config->'provider_run'->>'run_id'=%s""",
            (str(self.run_id),),
        )
        calls, present = [], False
        for key, config, digest, actual, history in cur.fetchall():
            if (
                config["provider_run"]["binding"] != self.binding
                or fingerprint(config) != digest
                or actual != digest
                or not isinstance(history, list)
            ):
                raise EvidenceError("模型运行配置或调用历史不完整")
            present |= key == str(task)
            calls.extend(history)
        if not present:
            raise EvidenceError("当前任务未登记到模型运行")

        # 迟到用量只用于后续准入，不能重写原任务终态或再次收取同一调用。
        models = {c["call_id"]: c for c in calls if c["kind"] == "model"}
        if models:
            cur.execute(
                """SELECT call_id::text,input_tokens,output_tokens FROM dax_state.late_model_results
                   WHERE call_id=ANY(%s::uuid[]) AND input_tokens IS NOT NULL""",
                (list(models),),
            )
            for call_id, inputs, outputs in cur.fetchall():
                call = models[call_id]
                if call["usage"] != "unknown":
                    raise EvidenceError("迟到用量与原结算冲突")
                call.update(usage="known", input=inputs, output=outputs)
        return calls

    def admit(self, cur, task, candidate):
        """必须在预留事务内执行。失败会和任务内的候选预留一起回滚。"""
        audit = audit_run(
            self.binding,
            self._history(cur, task),
            next_estimate=candidate["estimate"],
            next_cap=candidate["cap"],
        )
        if audit.stop_reason:
            raise RunLimitReached(audit.stop_reason)
        candidate["pricing"] = {
            key: self.binding[key]
            for key in ("price_config_id", "currency", "input_per_million", "output_per_million")
        }


def require_same_run(cur, run):
    """在任务受理锁内防止同一运行沿用旧 ID 更换价目或提高上限。"""
    cur.execute(
        """SELECT 1 FROM dax_state.investigations
           WHERE config->'provider_run'->>'run_id'=%s AND config->'provider_run'<>%s::jsonb LIMIT 1""",
        (run["run_id"], canonical(run)),
    )
    if cur.fetchone():
        raise ConnectionError("同一运行已绑定其他计量策略")


def priced_usage(call):
    """已知用量按登记价估计，未知用量按输入估算与输出上限保留，均非供应商账单。"""
    price = call["pricing"]
    inputs, outputs = (
        (call["input"], call["output"]) if call["usage"] == "known" else (call["estimate"], call["cap"])
    )
    cost = (
        inputs * Fraction(price["input_per_million"]) + outputs * Fraction(price["output_per_million"])
    ) / 1_000_000
    # 单价仅允许有限十进制，保留全部位数，避免浮点运算和科学记数法。
    with localcontext() as ctx:
        ctx.prec = len(str(cost.numerator)) + len(str(cost.denominator)) * 4 + 1
        text = format(Decimal(cost.numerator) / Decimal(cost.denominator), "f")
    return {
        "price_config_id": price["price_config_id"],
        "currency": price["currency"],
        "estimated_cost": text,
    }
