"""将模型的模板选择绑定到已冻结并重授权的 Scope。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TypeVar

from .scope import (
    DIMENSIONS,
    HASH_PATTERN,
    AuthorizationContext,
    DatabaseTarget,
    ScopeSpec,
    authorize_scope,
    checked_fields,
    invalid,
)


TEMPLATES = ("cohort_totals", "cohort_by_dimension", "registered_quality_summary")
Result = TypeVar("Result")


@dataclass(frozen=True, slots=True, init=False)
class QuerySpec:
    template_id: str
    dimension: str | None
    scope: ScopeSpec = field(repr=False)
    database: DatabaseTarget = field(repr=False)

    def __init__(self):
        raise TypeError("QuerySpec 须由 build_query_spec 创建")

    @property
    def scope_hash(self) -> str:
        return self.scope.scope_hash

    def as_payload(self) -> dict:
        payload = {"template_id": self.template_id, "scope_hash": self.scope_hash}
        if self.dimension is not None:
            payload["dimension"] = self.dimension
        return payload


def build_query_spec(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None,
) -> QuerySpec:
    """校验模板选择和同一 Scope 引用，数据库目标仅取自当前服务端配置。"""
    database = authorize_scope(scope, authorization)
    values = checked_fields(request, {"template_id", "scope_hash"}, {"dimension"}, field="query_spec")
    template_id = values["template_id"]
    if type(template_id) is not str:
        raise invalid("查询模板 ID 须为字符串", "template_id")
    if template_id not in TEMPLATES:
        raise invalid("查询模板未登记", "template_id")

    scope_hash = values["scope_hash"]
    if type(scope_hash) is not str or not HASH_PATTERN.fullmatch(scope_hash):
        raise invalid("Scope 哈希须为 64 位小写十六进制字符串", "scope_hash")
    if scope_hash != scope.scope_hash:
        raise invalid("查询须引用当前冻结 Scope", "scope_hash")

    dimension = values.get("dimension")
    if template_id == "cohort_by_dimension":
        if type(dimension) is not str:
            raise invalid("分组模板须提供一个字符串维度", "dimension")
        if dimension not in DIMENSIONS or dimension not in scope.dimensions:
            raise invalid("分组模板须选择一个 Scope 已登记的维度", "dimension")
    elif "dimension" in values:
        raise invalid("该模板不接受分组维度", "dimension")

    spec = object.__new__(QuerySpec)
    object.__setattr__(spec, "template_id", template_id)
    object.__setattr__(spec, "dimension", dimension)
    object.__setattr__(spec, "scope", scope)
    object.__setattr__(spec, "database", database)
    return spec


def dispatch_query(
    request: Mapping, *, scope: ScopeSpec, authorization: AuthorizationContext | None,
    execute: Callable[[QuerySpec], Result],
) -> Result:
    """通过结构与授权检查后，才将规格交给服务端的查询执行器。"""
    return execute(build_query_spec(request, scope=scope, authorization=authorization))
