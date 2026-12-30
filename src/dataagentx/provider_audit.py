"""真实小样本的离线费用复核。只读受信运行配置与同一运行各任务的最新调用快照。"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from datetime import date
from fractions import Fraction
from uuid import UUID

from .runtime_accounting import budget


@dataclass(frozen=True, slots=True)
class ProviderBinding:
    provider: str
    model: str
    budget_mode: str
    full_input_estimator: str
    estimator_limitations: str
    max_output_tokens: int
    usage_policy: str
    cancellation_policy: str
    price_config_id: str
    price_date: date
    currency: str
    input_per_million: Fraction
    output_per_million: Fraction
    max_calls: int
    max_cost: Fraction

    def cost(self, inputs: int, outputs: int) -> Fraction:
        return (self.input_per_million * inputs + self.output_per_million * outputs) / 1_000_000


def _integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("调用次数或 Token 数量无效")
    return value


def preflight_provider(real_binding) -> ProviderBinding:
    """仅接收不含凭据的配置。金额用十进制字符串，价格以每百万 Token 计。"""
    if not isinstance(real_binding, Mapping) or set(real_binding) != {
        f.name for f in fields(ProviderBinding)
    }:
        raise ValueError("真实模型配置缺失或含未登记字段")
    values = dict(real_binding)
    for key, value in values.items():
        if key in ("max_calls", "max_output_tokens"):
            _integer(value, 1)
        elif type(value) is not str or not value.strip() or len(value) > 256 or not value.isprintable():
            raise ValueError("真实模型配置字段无效")
    if (
        values["budget_mode"] != "audited"
        or values["usage_policy"] not in ("reported_or_reserved", "always_reserved")
        or values["cancellation_policy"]
        not in ("local_abort_track_residual", "remote_cancel_track_residual")
        or not re.fullmatch("[A-Z]{3}", values["currency"])
    ):
        raise ValueError("未登记的计量、取消策略或币种")
    try:
        effective = date.fromisoformat(values["price_date"])
        if effective.isoformat() != values["price_date"]:
            raise ValueError
    except ValueError:
        raise ValueError("价格日期须为 YYYY-MM-DD") from None
    values["price_date"] = effective
    for key in ("input_per_million", "output_per_million", "max_cost"):
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", values[key]):
            raise ValueError("金额须为非负十进制字符串")
        values[key] = Fraction(values[key])
    if not values["max_cost"]:
        raise ValueError("运行费用停止阈值须为正数")
    return ProviderBinding(**values)


@dataclass(frozen=True, slots=True)
class RunAudit:
    binding: ProviderBinding
    sent_calls: int
    reserved_calls: int
    usage_status: str
    known_cost: Fraction
    known_reserve_margin: Fraction
    unknown_reserve: Fraction
    pending_reserve: Fraction
    unsent_reserve: Fraction
    next_reserve: Fraction
    stop_reason: str | None


def _models(calls):
    """验证运行时调用形态。拒绝将同一调用的多个历史版本叠加。"""
    if not isinstance(calls, Iterable) or isinstance(calls, (str, bytes, Mapping)):
        raise ValueError("需要运行调用列表")  # noqa: TRY004 运行快照校验统一使用 ValueError
    seen = set()
    for record in calls:
        if (
            not isinstance(record, Mapping)
            or not {"call_id", "kind", "usage", "outcome"} <= record.keys()
        ):
            raise ValueError("调用记录格式无效")
        # 输入可能是逐行读游标时复用同一字典的生成器。
        call = dict(record)
        key = call["call_id"]
        if type(key) is not str or str(UUID(key)) != key or key in seen:
            raise ValueError("调用 ID 无效或重复")
        seen.add(key)
        model = call["kind"] == "model"
        if not model and call["kind"] != "tool":
            raise ValueError("调用类型无效")
        for field in ("estimate", "cap"):
            count = _integer(call.get(field), 1 if model else 0)
            if not model and count:
                raise ValueError("工具记录不应包含模型额度")
        outcome, usage = call["outcome"], call["usage"]
        if outcome in ("reserved", "released"):
            allowed = ("not_sent",)
        elif outcome == "dispatched":
            allowed = ("pending",) if model else ("not_applicable",)
        elif outcome in ("returned", "abandoned", "cancelled", "unknown", "error"):
            allowed = ("known", "unknown") if model else ("not_applicable",)
        else:
            raise ValueError("未知的调用结算状态")
        if usage not in allowed:
            raise ValueError("用量与调用状态不匹配")
        if usage == "known":
            _integer(call.get("input"))
            _integer(call.get("output"))
        elif call.get("input") is not None or call.get("output") is not None:
            raise ValueError("未确认用量的记录不能携带实际值")
        if model and outcome != "released":
            yield call


def audit_run(real_binding, calls, *, next_estimate: int, next_cap: int) -> RunAudit:
    """核对下一笔尚未预留的请求。

    calls 应来自同一价格配置下各任务最新的 runtime["calls"]，包括失败和重试。
    金额按登记价估算。结果不能替代调度器的原子预留、授权与发送检查。
    """
    binding = preflight_provider(real_binding)
    candidate = binding.cost(_integer(next_estimate, 1), _integer(next_cap, 1))
    models = list(_models(calls))
    summary = budget({"calls": models, "repairs": 0}, 0)
    reserved = [c for c in models if c["outcome"] == "reserved"]
    unsent = binding.cost(sum(c["estimate"] for c in reserved), sum(c["cap"] for c in reserved))
    known, unknown, pending = (
        binding.cost(summary[f"input_tokens_{suffix}"], summary[f"output_tokens_{suffix}"])
        for suffix in ("known", "unknown_reserved", "pending")
    )
    # 保守策略保留每次发送的余量。已知用量（含迟到回执）仍按实际值单列。
    margin = Fraction(0)
    if binding.usage_policy == "always_reserved":
        for call in models:
            if call["usage"] == "known":
                held = binding.cost(call["estimate"], call["cap"])
                margin += max(0, held - binding.cost(call["input"], call["output"]))
    status = summary["usage_reconciliation_status"]
    reason = None
    if status == "estimate_exceeded":
        reason = "ESTIMATE_EXCEEDED"
    elif next_cap > binding.max_output_tokens or any(
        c["cap"] > binding.max_output_tokens for c in models
    ):
        reason = "OUTPUT_CAP_UNSUPPORTED"
    elif len(models) >= binding.max_calls:
        reason = "RUN_CALL_LIMIT"
    elif known + margin + unknown + pending + unsent + candidate > binding.max_cost:
        reason = "RUN_COST_LIMIT"
    return RunAudit(
        binding,
        summary["model_calls_sent"],
        len(reserved),
        status,
        known,
        margin,
        unknown,
        pending,
        unsent,
        candidate,
        reason,
    )
