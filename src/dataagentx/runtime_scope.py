"""HTTP 调查的结构化口径、登记范围及澄清答案。"""

import re
from unicodedata import normalize as unicode_normalize
from zoneinfo import ZoneInfo

from .business_admission import R0_HORIZON_SECONDS
from .http_contract import validate
from .scope import (
    REFUND_RATE_METRIC,
    SCOPE_OPTIONAL,
    SCOPE_REQUIRED,
    BoundaryError,
    _approved_snapshot,
    _authorize_regions,
    _windows,
    forbidden,
    freeze_scope,
    invalid,
    utc_instant,
)


def normalize(data):
    values = dict(data)
    if "windows" in values:
        values["windows"] = [w.as_payload() for w in _windows(values["windows"])]
    if "as_of" in values:
        values["as_of"] = utc_instant(values["as_of"], "as_of")
    if "dimensions" in values:
        values["dimensions"] = sorted(values["dimensions"])
    return values


def _registration(reader, data):
    auth = reader.auth
    scope_id = data.get("requested_scope_id", reader.default_scope)
    if scope_id is None:
        return None, {}
    if scope_id not in reader.scopes:
        raise forbidden()
    registered = reader.scopes[scope_id]
    snapshot = _approved_snapshot(auth, auth.domain_id, registered["snapshot_id"])
    defaults = registered.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ConnectionError("登记范围中的默认口径无效")
    if defaults:
        try:
            validate("ClarificationAnswers", defaults)
        except ValueError:
            raise ConnectionError("登记范围中的默认口径无效") from None
    labels = registered.get("region_labels", {})
    if not isinstance(labels, dict) or any(
        key not in snapshot.registered_regions
        or (label is not None and (not isinstance(label, str) or not label.strip()))
        for key, label in labels.items()
    ):
        raise ConnectionError("登记范围中的地区名称目录无效")
    return snapshot, registered


# 只识别确定的地区线索。名称必须由该域、该快照的服务端目录映射，绝不由方位词拼出 ID。
_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
_ALL = re.compile(
    r"全域|全地区|全区域|(?:全部|所有)(?:授权)?(?:地区|区域)|(?:地区|区域)不限|不限(?:地区|区域)|无地区限制"
    r"|(?<![a-z])all\s+regions(?![a-z])",
    re.IGNORECASE,
)
_GROUP = re.compile(r"(?:按|分|各)(?:地区|区域)|(?:地区|区域)(?:分组|维度|拆分|分解)")
_AREA = re.compile(
    r"地区|区域|地域|大区|片区|省份|城市|(?:东|西)[南北]|华[东南西北中]|[东南西北中]部"
    r"|省(?!份|略)|市(?!场)|县|(?<!时)区(?!间|别|分)|(?<![a-z])(?:regions?|(?:north|south)(?:east|west)?)(?![a-z])",
    re.IGNORECASE,
)
_EXCLUSION = re.compile(
    r"排除|除去|除了|以外|之外|不含|不看|不只|不仅|不要|不是|并非|不包括|不包含|\b(?:not|except|excluding)\b",
    re.IGNORECASE,
)
# 未映射的限定对象不一定带“地区”后缀。只跳过明确的业务修饰词，不能靠猜测地名来选 ID。
_BUSINESS = re.compile(
    r"请问|帮我|请|如何|为什么|为何|什么|哪些|原因|影响|上升|下降|对比|比较|变化|分析|查看|查询|统计|计算|调查"
    r"|展示|解释|核对|检查|核实|重复|口径|应用|默认|总体|整体|最近|过去|近|上周|本周|上月|本月|两[个期窗周月]|双窗"
    r"|有效|支付|时间窗|窗口|基期|当前期|本期|订单|渠道|品类|类别|分组|分解|指标|情况|具体|实际|按|的"
    r"|看|查|选|关注|取|要|内"
)
_UNRESOLVED = re.compile(
    r"""(?:[仅只]限?|限定|聚焦|针对|限于|范围[是为=:]?|#\s*[和与或、/]|only)\s*["'“(]*(?!退款|各组|限)[A-Za-z_\u3400-\u9fff]"""
    r"|[\u3400-\u9fff]{2}\s*退款",
    re.IGNORECASE,
)


def _mentions(question, snapshot, labels):
    """返回明确 ID、全域标志、待确认标志。未登记或重名的地名不能触发全域默认。"""
    text = unicode_normalize("NFKC", question).replace("#", " ")
    registered = snapshot.registered_regions if snapshot else frozenset()
    ids = set()

    def consume_id(match):
        token = match.group()
        explicit = token.lower().startswith(("region_", "region-")) and token.lower() not in {
            "region_id",
            "region_ids",
        }
        if explicit or (token in registered and not token.isdecimal()):
            if snapshot:
                _authorize_regions(snapshot, (token,))
            ids.add(token)
            return "#"
        return token

    rest = _TOKEN.sub(consume_id, text)
    all_regions = bool(_ALL.search(rest))
    # 逐项对照同一份文本，避免先替换较短名称后漏掉重名或有重叠的候选。
    by_name = {}
    for key, value in labels.items():
        if not value:
            continue
        label = unicode_normalize("NFKC", value)
        if label not in rest:
            continue
        pattern = re.escape(label)
        if _TOKEN.fullmatch(label):
            pattern = rf"(?<![A-Za-z0-9_-]){pattern}(?![A-Za-z0-9_-])"
        if re.search(pattern, rest):
            by_name[key] = pattern
    if len(by_name) == 1 and snapshot:
        _authorize_regions(snapshot, tuple(by_name))
        rest = re.sub(next(iter(by_name.values())), "#", rest)
    ids.update(by_name)
    rest = _ALL.sub("#", rest)
    rest = re.sub(r"#\s*(?:地区|区域|大区|片区)", "#", _GROUP.sub(" ", rest))
    rest = re.sub(r"(?:地区|区域)(?:过滤)?(?:为|是|[=:])\s*#", "#", rest)
    subject = _BUSINESS.sub("", rest)
    ambiguous = (
        len(ids) > 1
        or (all_regions and bool(ids))
        or bool(_AREA.search(rest))
        or bool(_UNRESOLVED.search(subject))
        or ("退款" not in subject and bool(re.fullmatch(r"\s*[\u3400-\u9fff]{2,8}\s*[?。]?", subject)))
        or (bool(ids or all_regions) and bool(_EXCLUSION.search(text)))
    )
    return ids, all_regions, ambiguous


def region_filter(reader, data):
    """仅在首次受理时选取过滤。冲突和歧义一律要求显式答复，不写入问题原文。"""
    snapshot, registered = _registration(reader, data)
    supplied = data.get("filters")
    if supplied and snapshot:
        _authorize_regions(snapshot, tuple(supplied["region_ids"]))
    ids, all_regions, ambiguous = _mentions(data["question"], snapshot, registered.get("region_labels", {}))
    if all_regions and snapshot and not ambiguous:
        _authorize_regions(snapshot, ())
    if (
        ambiguous
        or (ids and snapshot is None)
        or (supplied and (ids or all_regions) and set(supplied["region_ids"]) != ids)
    ):
        return None, "pending"
    if supplied:
        return supplied, "explicit"
    if ids or all_regions:
        return {"region_ids": sorted(ids)}, "text"
    default = registered.get("defaults", {}).get("filters")
    if default is None and reader.auth.default_all_regions:
        default = {"region_ids": []}
    if snapshot and default:
        try:
            _authorize_regions(snapshot, tuple(default["region_ids"]))
        except BoundaryError:
            # 默认配置没有授权时不填，也不回退为其他默认值。
            return None, "pending"
        return default, "default"
    return None, "pending"


def prepare(reader, data):
    """冻结规范化请求。受理时未确认的过滤不能在调度或部分答复后被重新设为默认。"""
    auth = reader.auth
    snapshot, registered = _registration(reader, data)
    values = normalize(registered.get("defaults", {}))
    values.pop("filters", None)
    values.update({k: v for k, v in data.items() if k in SCOPE_REQUIRED | SCOPE_OPTIONAL})
    if "question" in data:
        filters, _ = region_filter(reader, data)
        if filters is None:
            values.pop("filters", None)
        else:
            values["filters"] = filters
    values.setdefault("horizon_seconds", R0_HORIZON_SECONDS)
    values.setdefault("business_timezone", "UTC")
    values.setdefault("dimensions", [])
    if values.get("metric_id", REFUND_RATE_METRIC) != REFUND_RATE_METRIC:
        raise invalid("指标未登记", "metric_id")
    if values.get("metric_version", auth.metric_version) != auth.metric_version:
        raise invalid("指标版本不匹配", "metric_version")
    if type(values["horizon_seconds"]) is not int or values["horizon_seconds"] != R0_HORIZON_SECONDS:
        raise invalid("观察期无效", "horizon_seconds")
    try:
        ZoneInfo(values["business_timezone"])
    except (KeyError, ValueError):
        raise invalid("业务时区无效", "business_timezone") from None
    if snapshot and "filters" in values:
        _authorize_regions(snapshot, tuple(values["filters"]["region_ids"]))
    missing = sorted((SCOPE_REQUIRED | {"filters"}) - values.keys())
    if not snapshot:
        missing.append("requested_scope_id")
    if missing:
        return None, missing
    return freeze_scope(
        values, authorization=auth, domain_id=auth.domain_id, snapshot_id=snapshot.snapshot_id
    ), []
