"""冻结 OpenAPI 的七个操作，所有业务 I/O 均移出 ASGI 事件循环。"""

import asyncio
import json
import logging
import re
from copy import deepcopy

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .evidence_resolver import _error, _path_uuid
from .evidence_store import EvidenceNotFound, canonical
from .http_contract import OPENAPI, authenticate, validate
from .scope import BoundaryError, invalid

logger = logging.getLogger(__name__)
CACHE = {"Cache-Control": "no-store"}


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise invalid("JSON 对象存在重复键")
    return dict(pairs)


def _reject(value):
    raise invalid("不支持的 JSON 数值")


async def _body(request, limit, required):
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > limit:
            raise BoundaryError(413, "PAYLOAD_TOO_LARGE", "请求正文超过限制")
        body.extend(part)
    if not required:
        if body:
            raise invalid("此操作不接受正文")
        return None
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise invalid("需要 JSON 正文")
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject)
        canonical(data).encode()
        return data
    except (ValueError, RecursionError, OverflowError):
        raise invalid("无效的 JSON 正文") from None


def _header(request, name):
    values = request.headers.getlist(name)
    if len(values) > 1:
        raise invalid("请求头重复")
    return values[0] if values else None


def _representation(headers):
    preferences = {}
    for index, value in enumerate(",".join(headers.getlist("accept") or ["*/*"]).lower().split(",")):
        mime, *params = (p.strip() for p in value.split(";"))
        try:
            q = float(next((p[2:] for p in params if p.startswith("q=")), "1"))
        except ValueError:
            continue
        if not 0 <= q <= 1:
            continue
        for kind in ("application/json", "text/markdown"):
            if mime in (kind, kind.split("/")[0] + "/*", "*/*"):
                rank = (2 - mime.count("*"), q, -index)
                preferences[kind] = max(rank, preferences.get(kind, ()))
    matches = [(q, i, k == "application/json", k) for k, (_, q, i) in preferences.items() if q]
    if not matches:
        raise BoundaryError(406, "NOT_ACCEPTABLE", "报告支持 JSON 和 Markdown")
    return max(matches)[-1]


def _json(status, body):
    headers = dict(CACHE)
    if status >= 400:
        validate("ErrorEnvelope", body)
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(body, status_code=status, headers=headers)


def _observe(runtime, request, reader, task):
    value = _header(request, "last-event-id")
    if value is not None and not re.fullmatch("[0-9]+", value):
        raise invalid("无效的事件游标")
    digits = (value or "0").lstrip("0")
    if len(digits) > 10:
        raise BoundaryError(409, "EVENT_CURSOR_EXPIRED", "事件游标不可用")
    last = int(digits or 0)
    first = runtime.events(reader, task, last)

    async def stream():
        cursor = last
        items, terminal = first
        while True:
            for item in items:
                cursor = item["event_seq"]
                yield f"id: {cursor}\nevent: task\ndata: {canonical(item)}\n\n"
            if terminal or await request.is_disconnected():
                return
            await asyncio.sleep(0.25)
            try:
                identity = await run_in_threadpool(authenticate, runtime.readers, request.headers)
                items, terminal = await run_in_threadpool(runtime.events, identity, task, cursor)
            except Exception:  # noqa: BLE001
                # 已发送 200 时只能关闭当前订阅，不能混入非事件内容。
                return

    return StreamingResponse(stream(), media_type="text/event-stream", headers=CACHE)


def _handle(runtime, request, op, reader, data):
    key = _header(request, "idempotency-key")
    if key is not None and (
        not 1 <= len(key) <= 128 or op not in ("createInvestigation", "clarifyInvestigation")
    ):
        raise invalid("无效的幂等键")
    if op == "createInvestigation":
        return _json(202, runtime.create(reader, data, key))
    task = _path_uuid(request.path_params["task_id"], "task_id")
    if op == "clarifyInvestigation":
        return _json(200, runtime.clarify(reader, task, data, key))
    if op == "cancelInvestigation":
        return _json(*runtime.cancel(reader, task))
    if op == "getInvestigation":
        return _json(200, runtime.read(reader, task))
    if op == "getReport":
        report = runtime.read(reader, task, report=True)
        if _representation(request.headers) == "text/markdown":
            return PlainTextResponse(report["markdown"], media_type="text/markdown", headers=CACHE)
        return _json(200, report)
    if op == "getEvidence":
        key = _path_uuid(request.path_params["evidence_id"], "evidence_id")
        status, result = runtime.evidence(reader, task, key)
        if status == 200:
            validate("EvidenceEnvelope", result)
        return _json(status, result)
    if op == "observeInvestigation":
        return _observe(runtime, request, reader, task)
    raise RuntimeError("未知操作")


def _endpoint(runtime, op):
    async def endpoint(request: Request):
        try:
            reader = await run_in_threadpool(authenticate, runtime.readers, request.headers)
            if request.query_params:
                raise invalid("此操作不接受查询参数")
            data = await _body(
                request,
                runtime.capacity["request_body_bytes"],
                op in ("createInvestigation", "clarifyInvestigation"),
            )
            return await run_in_threadpool(_handle, runtime, request, op, reader, data)
        except BoundaryError as exc:
            error = exc.as_error()
            return _json(
                *_error(
                    exc.status_code,
                    exc.code,
                    str(exc),
                    details=error["details"],
                    retryable=exc.status_code in (429, 503),
                )
            )
        except EvidenceNotFound:
            return _json(*_error(404, "NOT_FOUND", "未找到对象"))
        except ConnectionError:
            return _json(*_error(503, "DEPENDENCY_UNAVAILABLE", "服务暂不可用", retryable=True))
        except Exception as exc:  # noqa: BLE001
            logger.error("调查接口错误 operation=%s error=%s", op, type(exc).__name__)
            return _json(*_error(500, "INTERNAL_ERROR", "调查处理失败"))

    return endpoint


def mount(app, runtime):
    original = app.openapi
    paths = deepcopy(OPENAPI["paths"])
    for path, item in paths.items():
        for method, operation in item.items():
            if method == "parameters":
                continue
            op = operation["operationId"]
            app.add_api_route(
                path, _endpoint(runtime, op), methods=[method.upper()], name=op, include_in_schema=False
            )
            operation.setdefault("security", OPENAPI["security"])

    def openapi():
        base = original()
        base["paths"].update(paths)
        for section, values in OPENAPI["components"].items():
            base["components"].setdefault(section, {}).update(values)
        return base

    app.openapi = openapi
