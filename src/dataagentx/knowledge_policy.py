"""仅由服务端范围目录登记必需规则。搜索词与必要片段不从问题或模型响应推导。"""

from .http_contract import BASELINE
from .scope import identifier

RETRIEVAL = BASELINE["retrieval"]
STEP = RETRIEVAL["chunk_max_characters"] - RETRIEVAL["overlap_characters"]
POLICY_VERSION = "bm25-approved-chunks-v1"


def registered_plans(reader):
    """缺省不检索。错误登记不可当作没有必要知识。"""
    plans = {}
    for name, entry in reader.scopes.items():
        if not isinstance(entry, dict):
            raise ConnectionError("登记范围的配置无效")
        if "knowledge" not in entry:
            continue
        try:
            plan = entry["knowledge"]
            if not isinstance(plan, dict) or set(plan) != {"query", "top_k", "required"}:
                raise ValueError
            query, limit, required = plan["query"], plan["top_k"], plan["required"]
            if not isinstance(query, str) or not query.strip() or len(query) > 4096:
                raise ValueError
            if type(limit) is not int or not 1 <= limit <= RETRIEVAL["top_k"]:
                raise ValueError
            if not isinstance(required, list) or not 1 <= len(required) <= limit:
                raise ValueError
            keys = set()
            for item in required:
                if not isinstance(item, dict) or set(item) != {
                    "document_id",
                    "document_version",
                    "start",
                }:
                    raise ValueError
                start = item["start"]
                if type(start) is not int or start < 0 or start % STEP:
                    raise ValueError
                keys.add(
                    (
                        identifier(item["document_id"], "document_id"),
                        identifier(item["document_version"], "document_version"),
                        start,
                    )
                )
            if len(keys) != len(required):
                raise ValueError
            plans[name] = plan
        except (ValueError, TypeError):
            raise ConnectionError("登记范围的知识检索配置无效") from None
    return plans


def arguments(scope, plan):
    return {"scope_hash": scope.scope_hash, "query": plan["query"], "top_k": plan["top_k"]}


def identifies(payload, target):
    return (
        payload["document_id"] == target["document_id"]
        and payload["document_version"] == target["document_version"]
        and payload["position"].split(":", 1)[0] == str(target["start"])
    )
