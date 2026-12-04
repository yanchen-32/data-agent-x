"""R0 退款率口径及候选支付队列的可比前提。"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from .scope import REFUND_RATE_METRIC, ScopeSpec, invalid


R0_HORIZON_SECONDS = 604800


def check_r0_scope(scope: ScopeSpec) -> None:
    if type(scope) is not ScopeSpec or scope.metric_id != REFUND_RATE_METRIC:
        raise invalid("需要 R0 已冻结的退款率口径", "scope")
    if scope.horizon_seconds != R0_HORIZON_SECONDS:
        raise invalid("R0 观察期固定为 604800 秒", "horizon_seconds")
    if len(scope.region_ids) > 1:
        raise invalid("R0 支持全域或单个授权地区", "filters.region_ids")


def scope_instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(frozen=True, slots=True)
class CohortReadiness:
    all_orders_mature: bool
    payments_watermark_covered: bool
    refunds_watermark_covered: bool
    empty_windows: tuple[int, ...]

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(reason for passed, reason in (
            (self.all_orders_mature, "观察期未成熟"),
            (self.payments_watermark_covered, "支付水位不足"),
            (self.refunds_watermark_covered, "退款水位不足"),
            (not self.empty_windows, "支付窗口无有效样本"),
        ) if not passed)


def check_readiness(scope: ScopeSpec, latest_payments: tuple[datetime | None, datetime | None]) -> CohortReadiness:
    """同一 Scope 的实际有效支付决定截止时刻，空窗单独记为样本不足。"""
    check_r0_scope(scope)
    horizon = timedelta(seconds=R0_HORIZON_SECONDS)
    as_of = scope_instant(scope.as_of)
    payments_through = scope_instant(scope.payments_through)
    refunds_through = scope_instant(scope.refunds_through)
    latest = tuple(paid_at for paid_at in latest_payments if paid_at is not None)
    return CohortReadiness(
        all_orders_mature=all(as_of - paid_at >= horizon for paid_at in latest),
        payments_watermark_covered=all(scope_instant(window.end) <= payments_through for window in scope.windows),
        refunds_watermark_covered=all(refunds_through - paid_at >= horizon for paid_at in latest),
        empty_windows=tuple(index for index, paid_at in enumerate(latest_payments) if paid_at is None),
    )
