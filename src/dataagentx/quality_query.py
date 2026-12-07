"""读取绑定到授权快照的已登记质量摘要，仅供服务端调查使用。"""

from collections.abc import Mapping
from dataclasses import dataclass

from .postgres_query import authorized_cursor, connect_postgres
from .query_spec import QuerySpec, dispatch_query
from .scope import AuthorizationContext, ScopeSpec, forbidden
from .sql_templates import CompiledQuery, compile_quality_summary


ISSUE_REASONS = {
    "DUPLICATE_ORDER_KEY": "重复订单主键",
    "DUPLICATE_REFUND_KEY": "重复退款事件",
    "DUPLICATE_DIMENSION_KEY": "重复维度主键",
    "DIMENSION_FACT_MISMATCH": "原始维度与规范化目录不一致",
    "INVALID_DIMENSION_VALUE": "原始维度映射或展示字段无效",
    "MISSING_PRODUCT_JOIN": "订单产品复合键关联缺失",
    "ORPHAN_REFUND": "孤立退款",
    "REFUND_BEFORE_PAYMENT": "退款早于支付",
    "INVALID_REFUND_AT": "退款必需时间缺失或无效",
    "INVALID_PAID_AT": "支付必需时间缺失或无效",
    "SCOPE_MISMATCH": "原始记录域或快照不一致",
    "MISSING_SOURCE_ID": "原始记录缺少来源标识",
    "MISSING_BUSINESS_KEY": "原始记录缺少业务键",
    "INVALID_PAYMENT_FLAG": "支付有效性无效",
    "MISSING_REFUND_STATUS": "退款状态缺失",
}

QUALITY_PROFILE_VERSION = "dd02-r0-v2"


@dataclass(frozen=True, slots=True)
class QualitySource:
    relation: str
    position: int
    source_row_id: str | None


@dataclass(frozen=True, slots=True)
class QualityIssue:
    code: str
    relation: str
    business_id: str | None
    order_id: str | None
    sources: tuple[QualitySource, ...]

    @property
    def reason(self) -> str:
        return ISSUE_REASONS[self.code]


@dataclass(frozen=True, slots=True)
class QualitySummary:
    scope_hash: str
    domain_id: str
    snapshot_id: str
    checked_snapshot_hash: str
    rule_version: str
    profile_version: str
    complete: bool
    issues: tuple[QualityIssue, ...]


def read_quality_summary(cursor, compiled: CompiledQuery, scope: ScopeSpec) -> QualitySummary | None:
    if scope.snapshot_rule_version is None:
        return None
    cursor.execute(compiled.statement, compiled.parameters)
    rows = cursor.fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0][:3] != (scope.domain_id, scope.snapshot_id, scope.snapshot_hash):
        raise forbidden()
    _, _, _, rule_version, complete, raw_issues, profile_version = rows[0]
    if (rule_version, profile_version) != (scope.snapshot_rule_version, QUALITY_PROFILE_VERSION):
        return None
    if type(complete) is not bool or not isinstance(raw_issues, list):
        raise ValueError("质量摘要格式无效")
    issues = []
    for issue in raw_issues:
        if issue["code"] not in ISSUE_REASONS or not issue["sources"]:
            raise ValueError("质量摘要缺少已登记规则或来源")
        issues.append(QualityIssue(
            issue["code"], issue["relation"], issue["business_id"], issue["order_id"],
            tuple(QualitySource(*source) for source in issue["sources"]),
        ))
    return QualitySummary(
        scope.scope_hash, scope.domain_id, scope.snapshot_id, scope.snapshot_hash, rule_version, profile_version,
        complete, tuple(issues),
    )


def query_quality_summary(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None, connect=connect_postgres,
) -> QualitySummary | None:
    """按已登记模板读取质量问题及受控来源定位。"""
    def execute(spec: QuerySpec) -> QualitySummary | None:
        compiled = compile_quality_summary(spec)
        with authorized_cursor(spec, compiled, connect) as cursor:
            return read_quality_summary(cursor, compiled, scope)

    return dispatch_query(request, scope=scope, authorization=authorization, execute=execute)
