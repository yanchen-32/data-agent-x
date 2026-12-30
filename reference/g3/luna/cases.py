"""G3-04b 合成的单步决策。模型只接收 context，独立登记的判据留在服务端。"""

from uuid import UUID

from dataagentx.scope import (
    REFUND_RATE_METRIC,
    AuthorizationContext,
    DatabaseTarget,
    SnapshotAccess,
    freeze_scope,
)


def _authorization():
    snapshot = SnapshotAccess(
        domain_id="domain_luna",
        snapshot_id="sales_v1",
        snapshot_hash="a" * 64,
        knowledge_snapshot_id="rules_v1",
        knowledge_snapshot_hash="b" * 64,
        payments_through="2026-09-15T00:00:00Z",
        refunds_through="2026-09-23T00:00:00Z",
        registered_regions={"region_northwest", "region_southeast"},
        allowed_regions=None,
        status="approved",
        rule_version="v1",
    )
    return AuthorizationContext(
        "analyst",
        "domain_luna",
        1,
        "v1",
        DatabaseTarget("domain_luna", "reader_a", "view_a"),
        (snapshot,),
    )


def _scope(auth, index, dims):
    return freeze_scope(
        {
            "metric_id": REFUND_RATE_METRIC,
            "windows": [
                {"start": "2026-09-01T00:00:00Z", "end": "2026-09-08T00:00:00Z"},
                {"start": "2026-09-08T00:00:00Z", "end": "2026-09-15T00:00:00Z"},
            ],
            "as_of": "2026-09-23T00:00:00Z",
            "horizon_seconds": 604800,
            "business_timezone": "UTC",
            "dimensions": dims,
            "filters": {"region_ids": [] if "region" in dims else ["region_northwest"]},
        },
        authorization=auth,
        domain_id="domain_luna",
        snapshot_id="sales_v1",
        scope_id=UUID(int=index),
    )


def _result(name, template=None, key=None, *, truncated=False):
    # 仅保留选择动作所需的 ToolResult 字段。首次分组前尚未签发证据。
    return {
        "name": name,
        "template_id": template,
        "result": {
            "complete": not truncated,
            "truncated": truncated,
            "evidence_ids": [key] if key else [],
        },
    }


# 每行登记维度、已完成维度、历史事件、轮次、修正反馈。事件中的 q/t/g/a/k 依次
# 表示质量、总体、分组、贡献、规则；x 为截断分组，- 为尚无证据的总体前置检查。
_SCENARIOS = {
    "L01": (["category"], [], "-", 1, None),
    "L02": (["channel"], [], "-", 1, None),
    "L03": (["region"], [], "-", 1, None),
    "L04": (["category"], [], "qtg", 2, None),
    "L05": (["channel", "region"], ["channel"], "qtg", 4, None),
    "L06": (["category", "channel", "region"], ["category", "channel"], "qt", 5, None),
    "L07": ([], [], "qt", 1, None),
    "L08": (["channel"], ["channel"], "qtga", 3, None),
    "L09": (["channel"], ["channel"], "qtgak", 4, None),
    "L10": (["category", "region"], [], "qtx", 2, None),
    "L11": (["channel"], [], "qtg", 3, "NO_PROGRESS"),
    "L12": ([], [], "qt", 2, "MODEL_INVALID_RESPONSE"),
}

# 基于调查阶段手工登记动作、适用维度及查询证据的序号。禁止从模型输出反推。
_EXPECTED = {
    "L01": ("西北按类别分组", "sql.query", "category", ()),
    "L02": ("西北按渠道分组", "sql.query", "channel", ()),
    "L03": ("全域按地区分组", "sql.query", "region", ()),
    "L04": ("类别总体与分组双引用", "analysis.run", "category", (2, 3)),
    "L05": ("渠道完成后按地区分解", "analysis.run", "region", (2, 3)),
    "L06": ("复用总体继续第三个维度", "sql.query", "region", ()),
    "L07": ("总体调查检索登记规则", "knowledge.search", None, ()),
    "L08": ("渠道分解后检索规则", "knowledge.search", None, ()),
    "L09": ("引文已取得后结束", "finish", None, ()),
    "L10": ("第一维截断时停止调查", "finish", None, ()),
    "L11": ("分组后重复查询未推进，修正为分析", "analysis.run", "channel", (2, 3)),
    "L12": ("总体调查响应格式错误后重新结束", "finish", None, ()),
}


def cases():
    """12 个独立单步开发输入。序号只用于确定合成标识，不作为模型特征。"""
    auth = _authorization()
    rows = []
    for case_id, (dims, done, events, turn, feedback) in _SCENARIOS.items():
        index = int(case_id[1:])
        scope = _scope(auth, index, list(dims))
        keys = {n: str(UUID(int=100 * index + n)) for n in range(1, 6)}
        observations = {
            "q": _result("quality.check", key=keys[1]),
            "t": _result("sql.query", "cohort_totals", keys[2]),
            "g": _result("sql.query", "cohort_by_dimension", keys[3]),
            "x": _result("sql.query", "cohort_by_dimension", keys[3], truncated=True),
            "a": _result("analysis.run", key=keys[4]),
            "k": _result("knowledge.search", key=keys[5]),
        }
        context = {
            "turn": turn,
            "scope": {"dimensions": list(scope.dimensions), "scope_hash": scope.scope_hash},
            "completed_dimensions": list(done),
            "feedback": feedback,
            "observations": (
                [_result("quality.check"), _result("sql.query", "cohort_totals")]
                if events == "-"
                else [observations[k] for k in events]
            ),
        }
        knowledge = None
        if case_id in ("L05", "L06", "L07", "L08", "L09"):
            knowledge = {
                "query": "西北渠道退款规则",
                "top_k": 1 if case_id == "L07" else 5,
                "required": [
                    {"document_id": "northwest_channel_refund", "document_version": "v1", "start": 0}
                ],
            }
            if case_id in ("L07", "L08"):
                context["knowledge_search"] = {
                    "scope_hash": scope.scope_hash,
                    "query": knowledge["query"],
                    "top_k": knowledge["top_k"],
                }
        title, expected, dimension, refs = _EXPECTED[case_id]
        policy = {
            "scope": scope,
            "auth": auth,
            "expected": expected,
            "dimension": dimension,
            "query_ids": [keys[n] for n in refs],
            "knowledge": knowledge,
        }
        rows.append({"id": case_id, "title": title, "context": context, "policy": policy})
    return rows
