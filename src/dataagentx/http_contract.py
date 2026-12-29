"""加载冻结契约和外部只读主体目录。"""

import json
import os
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path

from .scope import (
    AuthorizationContext,
    DatabaseTarget,
    SnapshotAccess,
    authenticated,
    invalid,
)


def _asset(pattern):
    for root in (
        Path(__file__).resolve().parents[2] / "docs/engineering",
        Path(sys.prefix) / "share/dataagentx",
    ):
        paths = list(root.glob(("04_*/" if root.name == "engineering" else "") + pattern))
        if len(paths) == 1:
            return json.loads(paths[0].read_bytes())
    raise RuntimeError("缺少冻结契约文件")


OPENAPI = _asset("*v1.2.1.openapi.json")
BASELINE = _asset("*合成运行配置_v1.2.1.json")


@lru_cache
def validator(name):
    from jsonschema import Draft202012Validator, FormatChecker

    return Draft202012Validator(
        {"components": OPENAPI["components"], "$ref": f"#/components/schemas/{name}"},
        format_checker=FormatChecker(),
    )


def validate(name, payload):
    if not validator(name).is_valid(payload):
        if name.endswith("Request"):
            raise invalid("请求不符合冻结对象格式")
        raise ValueError("服务端投影与契约不符")
    return payload


@dataclass(frozen=True)
class Reader:
    auth: AuthorizationContext
    token_sha256: str
    scopes: dict
    default_scope: str | None = None


def environment_readers():
    """每次请求及派发前重新加载；仅分析者具有读取能力。"""
    path = os.getenv("DAX_AUTH_FILE")
    if not path:
        return ()
    try:
        rows = json.loads(Path(path).read_bytes())
        readers = []
        for row in rows:
            if row["enabled"] is not True or row["role"] != "analyst":
                continue
            data = dict(row["authorization"])
            data["database"] = DatabaseTarget(**data["database"])
            data["snapshots"] = tuple(SnapshotAccess(**item) for item in data["snapshots"])
            readers.append(
                Reader(
                    AuthorizationContext(**data), row["token_sha256"], row["scopes"], row.get("default_scope")
                )
            )
        return readers
    except (OSError, ValueError, KeyError, TypeError):
        raise ConnectionError("认证配置不可用") from None


def directory(source):
    readers = tuple(source())
    if (
        any(not isinstance(r.token_sha256, str) or not isinstance(r.scopes, dict) for r in readers)
        or len({r.auth.principal_id for r in readers}) != len(readers)
        or len({r.token_sha256 for r in readers}) != len(readers)
        or any(not re.fullmatch("[0-9a-f]{64}", r.token_sha256) for r in readers)
    ):
        raise ConnectionError("主体目录无效")
    return readers


def authenticate(source, headers):
    values = headers.getlist("authorization")
    match = re.fullmatch(r"(?i:Bearer) +([A-Za-z0-9._~+/\-]+=*)", values[0]) if len(values) == 1 else None
    if not match:
        authenticated(None)
    digest = sha256(match[1].encode("ascii")).hexdigest()
    found = [r for r in directory(source) if compare_digest(r.token_sha256, digest)]
    if len(found) != 1:
        authenticated(None)
    return found[0]
