"""冻结调查口径，并使用服务端提供的身份与目录校验授权。"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SCHEMA_VERSION = "1.2"
REFUND_RATE_METRIC = "refund_rate_order_horizon"
DIMENSIONS = ("category", "region", "channel")
HASH_PATTERN = re.compile(r"[a-f0-9]{64}")
REGION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
SCOPE_REQUIRED = frozenset({"metric_id", "windows", "horizon_seconds", "as_of", "business_timezone"})
SCOPE_OPTIONAL = frozenset({"metric_version", "dimensions", "filters"})


class BoundaryError(ValueError):
    """保存可用于 ErrorEnvelope 的错误语义，调用层负责 request_id。"""

    def __init__(self, status_code: int, code: str, message: str, *fields: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.fields = fields

    def as_error(self) -> dict:
        return {
            "code": self.code,
            "message": str(self),
            "retryable": False,
            "details": {"fields": list(self.fields)} if self.fields else {},
        }


def invalid(message: str, *fields: str) -> BoundaryError:
    return BoundaryError(400, "INVALID_REQUEST", message, *fields)


def forbidden() -> BoundaryError:
    return BoundaryError(403, "FORBIDDEN", "当前主体未获该调查范围授权")


def checked_fields(value, required, optional=frozenset(), *, field="request") -> dict:
    if not isinstance(value, Mapping):
        raise invalid("必须提供对象", field)
    fields = dict(value)
    if not required <= fields.keys() or fields.keys() - required - optional:
        raise invalid("包含缺失或未登记字段", field)
    return fields


def identifier(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise invalid("标识须为非空字符串且不超过 256 个字符", name)
    return value


def utc_instant(value, name: str) -> str:
    if not isinstance(value, str) or not RFC3339.fullmatch(value) or value.endswith("-00:00"):
        raise invalid("须为带明确偏移且精确至多六位小数的 RFC3339 时间", name)
    try:
        # Python 3.10 的 fromisoformat 仅识别三位或六位小数。
        fmt = "%Y-%m-%dT%H:%M:%S" + (".%f" if "." in value else "") + "%z"
        instant = datetime.strptime(value, fmt).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise invalid("时间或 UTC 转换范围无效", name) from None
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class DatabaseTarget:
    """服务端为当前域绑定的连接角色和授权视图模式。"""

    domain_id: str
    role: str
    view_schema: str

    def __post_init__(self):
        identifier(self.domain_id, "domain_id")
        for value in (self.role, self.view_schema):
            if not isinstance(value, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value):
                raise ValueError("数据库角色和模式须为已配置的 PostgreSQL 标识")


@dataclass(frozen=True, slots=True)
class SnapshotAccess:
    """可信目录中的快照和主体授权。allowed_regions=None 表示全域授权。"""

    domain_id: str
    snapshot_id: str
    snapshot_hash: str
    knowledge_snapshot_id: str
    knowledge_snapshot_hash: str
    payments_through: str
    refunds_through: str
    registered_regions: frozenset[str]
    allowed_regions: frozenset[str] | None
    status: str
    rule_version: str | None = None

    def __post_init__(self):
        identifier(self.domain_id, "domain_id")
        identifier(self.snapshot_id, "snapshot_id")
        identifier(self.knowledge_snapshot_id, "knowledge_snapshot_id")
        for digest in (self.snapshot_hash, self.knowledge_snapshot_hash):
            if not isinstance(digest, str) or not HASH_PATTERN.fullmatch(digest):
                raise ValueError("服务端快照指纹须为小写 SHA-256")
        if self.status not in ("staged", "approved", "quarantined"):
            raise ValueError("服务端快照状态无效")
        if self.rule_version is not None:
            identifier(self.rule_version, "rule_version")
        object.__setattr__(self, "payments_through", utc_instant(self.payments_through, "payments_through"))
        object.__setattr__(self, "refunds_through", utc_instant(self.refunds_through, "refunds_through"))
        if isinstance(self.registered_regions, str) or isinstance(self.allowed_regions, str):
            raise ValueError("服务端地区须为 ID 的集合")
        registered = frozenset(self.registered_regions)
        if any(not isinstance(region, str) or not REGION_PATTERN.fullmatch(region) for region in registered):
            raise ValueError("服务端地区目录含非法 ID")
        object.__setattr__(self, "registered_regions", registered)
        if self.allowed_regions is not None:
            allowed = frozenset(self.allowed_regions)
            if not allowed <= registered:
                raise ValueError("服务端地区授权必须属于当前快照目录")
            object.__setattr__(self, "allowed_regions", allowed)


@dataclass(frozen=True, slots=True)
class AuthorizationContext:
    """只由已认证的服务端配置构造，禁止从用户或模型请求反序列化。"""

    principal_id: str
    domain_id: str
    auth_version: int
    metric_version: str
    database: DatabaseTarget
    snapshots: tuple[SnapshotAccess, ...]
    default_all_regions: bool = False

    def __post_init__(self):
        identifier(self.principal_id, "principal_id")
        identifier(self.domain_id, "domain_id")
        identifier(self.metric_version, "metric_version")
        if type(self.auth_version) is not int or self.auth_version < 1:
            raise ValueError("服务端授权版本须为正整数")
        if type(self.database) is not DatabaseTarget or self.database.domain_id != self.domain_id:
            raise ValueError("服务端数据库目标必须绑定当前域")
        if type(self.default_all_regions) is not bool:
            raise ValueError("服务端数据库目标或地区默认配置无效")
        snapshots = tuple(self.snapshots)
        if any(type(snapshot) is not SnapshotAccess or snapshot.domain_id != self.domain_id for snapshot in snapshots):
            raise ValueError("注册快照须来自当前域的服务端目录")
        if len({snapshot.snapshot_id for snapshot in snapshots}) != len(snapshots):
            raise ValueError("服务端目录包含重复快照")
        object.__setattr__(self, "snapshots", snapshots)


def authenticated(context) -> AuthorizationContext:
    if type(context) is not AuthorizationContext:
        raise BoundaryError(401, "UNAUTHENTICATED", "需要服务端认证上下文")
    return context


def _approved_snapshot(context: AuthorizationContext, domain_id: str, snapshot_id: str) -> SnapshotAccess:
    if domain_id == context.domain_id:
        for snapshot in context.snapshots:
            if snapshot.snapshot_id == snapshot_id and snapshot.status == "approved":
                return snapshot
    raise forbidden()


def _authorize_regions(snapshot: SnapshotAccess, region_ids: tuple[str, ...]) -> None:
    allowed = snapshot.allowed_regions
    if region_ids:
        region = region_ids[0]
        if region in snapshot.registered_regions and (allowed is None or region in allowed):
            return
    elif allowed is None:
        return
    raise forbidden()


@dataclass(frozen=True, slots=True)
class Window:
    start: str
    end: str

    def as_payload(self) -> dict:
        return {"start": self.start, "end": self.end}


def _windows(values) -> tuple[Window, Window]:
    if not isinstance(values, list) or len(values) != 2:
        raise invalid("必须提供基期和当前两个时间窗", "windows")
    windows = []
    for index, value in enumerate(values):
        name = f"windows[{index}]"
        item = checked_fields(value, {"start", "end"}, field=name)
        start, end = (utc_instant(item[key], f"{name}.{key}") for key in ("start", "end"))
        if start >= end:
            raise invalid("时间窗起点必须早于终点", name)
        windows.append(Window(start, end))
    baseline, current = windows
    if baseline.start >= current.start or baseline.end >= current.end:
        raise invalid("基期的起点和终点必须分别早于当前窗", "windows")
    return baseline, current


@dataclass(frozen=True, slots=True, init=False)
class ScopeSpec:
    scope_id: UUID
    scope_version: int
    domain_id: str
    metric_id: str
    metric_version: str
    windows: tuple[Window, Window]
    horizon_seconds: int
    as_of: str
    business_timezone: str
    dimensions: tuple[str, ...]
    snapshot_id: str
    snapshot_hash: str
    knowledge_snapshot_id: str
    knowledge_snapshot_hash: str
    payments_through: str
    refunds_through: str
    region_ids: tuple[str, ...]
    _principal_id: str = field(repr=False)
    _auth_version: int = field(repr=False)
    _rule_version: str | None = field(repr=False)

    def __init__(self):
        raise TypeError("ScopeSpec 须由 freeze_scope 创建")

    @property
    def snapshot_rule_version(self) -> str | None:
        return self._rule_version

    def _business_payload(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "domain_id": self.domain_id,
            "metric_id": self.metric_id,
            "metric_version": self.metric_version,
            "windows": [window.as_payload() for window in self.windows],
            "horizon_seconds": self.horizon_seconds,
            "as_of": self.as_of,
            "business_timezone": self.business_timezone,
            "dimensions": list(self.dimensions),
            "snapshot_id": self.snapshot_id,
            "snapshot_hash": self.snapshot_hash,
            "knowledge_snapshot_id": self.knowledge_snapshot_id,
            "knowledge_snapshot_hash": self.knowledge_snapshot_hash,
            "watermark": {
                "payments_through": self.payments_through,
                "refunds_through": self.refunds_through,
            },
            "filters": {"region_ids": list(self.region_ids)},
        }

    @property
    def scope_hash(self) -> str:
        canonical = json.dumps(
            self._business_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        return sha256(canonical.encode("utf-8")).hexdigest()

    def as_payload(self) -> dict:
        return {
            **self._business_payload(),
            "scope_id": str(self.scope_id),
            "scope_version": self.scope_version,
            "scope_hash": self.scope_hash,
        }


def freeze_scope(
    request: Mapping, *, authorization: AuthorizationContext | None, domain_id: str,
    snapshot_id: str, scope_id: UUID | None = None, scope_version: int = 1,
) -> ScopeSpec:
    """将已解析的口径和目标选择绑定到可信授权，水位仅记录给后续 DQ。"""
    context = authenticated(authorization)
    values = checked_fields(request, SCOPE_REQUIRED, SCOPE_OPTIONAL)
    snapshot_id = identifier(snapshot_id, "snapshot_id")
    domain_id = identifier(domain_id, "domain_id")
    snapshot = _approved_snapshot(context, domain_id, snapshot_id)
    if values["metric_id"] != REFUND_RATE_METRIC:
        raise invalid("指标未登记", "metric_id")
    if values.get("metric_version", context.metric_version) != context.metric_version:
        raise invalid("指标版本与当前目录不符", "metric_version")
    horizon = values["horizon_seconds"]
    if type(horizon) is not int or horizon < 1:
        raise invalid("观察期秒数须为正整数", "horizon_seconds")
    business_timezone = identifier(values["business_timezone"], "business_timezone")
    try:
        ZoneInfo(business_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise invalid("须提供有效 IANA 时区", "business_timezone") from None
    dimensions = values.get("dimensions", [])
    if (
        not isinstance(dimensions, list)
        or any(value not in DIMENSIONS for value in dimensions)
        or len(set(dimensions)) != len(dimensions)
    ):
        raise invalid("须提供无重复的已登记维度数组", "dimensions")
    if "filters" in values:
        filters = checked_fields(values["filters"], {"region_ids"}, field="filters")
        regions = filters["region_ids"]
        if (
            not isinstance(regions, list) or len(regions) > 1
            or any(not isinstance(region, str) or not REGION_PATTERN.fullmatch(region) for region in regions)
        ):
            raise invalid("须提供零个或一个合法地区 ID", "filters.region_ids")
    elif context.default_all_regions:
        regions = []
    else:
        raise invalid("未设置全域默认，须明确地区过滤", "filters")
    region_ids = tuple(regions)
    _authorize_regions(snapshot, region_ids)
    if (scope_id is not None and type(scope_id) is not UUID) or type(scope_version) is not int or scope_version < 1:
        raise ValueError("服务端 Scope ID 或版本无效")

    scope = object.__new__(ScopeSpec)
    fields = {
        "scope_id": scope_id if scope_id is not None else uuid4(),
        "scope_version": scope_version,
        "domain_id": context.domain_id,
        "metric_id": REFUND_RATE_METRIC,
        "metric_version": context.metric_version,
        "windows": _windows(values["windows"]),
        "horizon_seconds": horizon,
        "as_of": utc_instant(values["as_of"], "as_of"),
        "business_timezone": business_timezone,
        "dimensions": tuple(sorted(dimensions)),
        "snapshot_id": snapshot.snapshot_id,
        "snapshot_hash": snapshot.snapshot_hash,
        "knowledge_snapshot_id": snapshot.knowledge_snapshot_id,
        "knowledge_snapshot_hash": snapshot.knowledge_snapshot_hash,
        "payments_through": snapshot.payments_through,
        "refunds_through": snapshot.refunds_through,
        "region_ids": region_ids,
        "_principal_id": context.principal_id,
        "_auth_version": context.auth_version,
        "_rule_version": snapshot.rule_version,
    }
    for name, value in fields.items():
        object.__setattr__(scope, name, value)
    return scope


def authorize_scope(scope: ScopeSpec, authorization: AuthorizationContext | None) -> DatabaseTarget:
    """在构造查询前重检当前身份、授权和冻结的目录版本。"""
    context = authenticated(authorization)
    if type(scope) is not ScopeSpec:
        raise invalid("需要可信冻结 Scope", "scope")
    if (scope._principal_id, scope._auth_version) != (context.principal_id, context.auth_version):
        raise forbidden()
    snapshot = _approved_snapshot(context, scope.domain_id, scope.snapshot_id)
    _authorize_regions(snapshot, scope.region_ids)
    if scope.snapshot_rule_version != snapshot.rule_version:
        raise forbidden()
    if scope.metric_id != REFUND_RATE_METRIC or scope.metric_version != context.metric_version:
        raise forbidden()
    for name in ("snapshot_hash", "knowledge_snapshot_id", "knowledge_snapshot_hash", "payments_through", "refunds_through"):
        if getattr(scope, name) != getattr(snapshot, name):
            raise forbidden()
    return context.database
