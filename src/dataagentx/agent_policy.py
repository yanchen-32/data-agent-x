"""模型输出仅是候选。按冻结对象、当前授权和本步证据独立核准动作。"""

import json
from dataclasses import dataclass
from types import MappingProxyType

from .http_contract import validate
from .knowledge_policy import arguments as search_arguments
from .query_spec import build_query_spec
from .scope import BoundaryError, authorize_scope

# 只列模型可提议的操作。质量检查和总体查询固定由服务端发起。
TOOL_REGISTRY = MappingProxyType(
    {
        "sql.query": ("cohort_by_dimension", "scope_hash", "dimension"),
        "analysis.run": ("decompose_rate_change", "scope_hash", "query_evidence_ids"),
    }
)


class PlanFailure(Exception):
    """仅携带服务端登记的原因码，不回显模型文本。"""


class Repairable(PlanFailure):
    """允许在全任务语义修正额度内补正。"""


@dataclass(frozen=True, slots=True)
class Decision:
    name: str
    arguments: dict
    summary: str


def _unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("重复字段")
    return dict(items)


def _invalid(_):
    raise ValueError("非法 JSON 数值")


def _parse(text):
    try:
        if type(text) is not str or len(text.encode("utf-8")) > 65536:
            raise ValueError
        action = json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid)
    except (ValueError, RecursionError):
        raise Repairable("MODEL_INVALID_RESPONSE") from None
    try:
        return validate("AgentAction", action)
    except (ValueError, RecursionError):
        # 不对未获批准的工具、模板或附加 SQL 字段做试探性重试。
        if isinstance(action, dict) and ("tool_name" in action or "arguments" in action):
            raise PlanFailure("ACTION_DENIED") from None
        raise Repairable("MODEL_INVALID_RESPONSE") from None


def authorize_action(text, *, scope, auth, expected, dimension, query_ids, knowledge=None):
    action = _parse(text)
    authorize_scope(scope, auth)
    if action["action_type"] == "finish":
        if expected != "finish":
            raise PlanFailure("INCOMPLETE_PLAN")
        if action["candidate_claims"] or action["limitations"]:
            raise PlanFailure("ACTION_DENIED")
        return Decision("finish", {}, "交由服务端复核完整性与终态。")

    name, args = action["tool_name"], action["arguments"]
    if name == "knowledge.search":
        if (
            expected != name or knowledge is None or action["input_evidence_ids"]
            or type(args["top_k"]) is not int or args != search_arguments(scope, knowledge)
        ):
            raise PlanFailure("ACTION_DENIED")
        return Decision(name, args, "按当前授权口径查找登记的业务规则。")
    if name not in TOOL_REGISTRY or args.get("scope_hash") != scope.scope_hash:
        raise PlanFailure("ACTION_DENIED")
    refs = action["input_evidence_ids"]
    if name == "sql.query":
        try:
            spec = build_query_spec(args, scope=scope, authorization=auth)
        except BoundaryError:
            raise PlanFailure("ACTION_DENIED") from None
        if spec.template_id != TOOL_REGISTRY[name][0] or spec.dimension != dimension or refs:
            raise PlanFailure("ACTION_DENIED")
        if expected != name:
            raise Repairable("NO_PROGRESS")
        return Decision(name, spec.as_payload(), "总体可比，补查已授权的单维分组。")
    if (
        name == "analysis.run"
        and expected == name
        and len(query_ids) == 2
        and args["operator"] == TOOL_REGISTRY[name][0]
        and refs == args["query_evidence_ids"] == list(query_ids)
    ):
        return Decision(name, args, "核对同批查询引用后执行对称贡献分解。")
    raise PlanFailure("ACTION_DENIED")
