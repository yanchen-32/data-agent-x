"""受信运维入口。暂存核验整批原文，审批仅引用已暂存的快照指纹。"""

import argparse
import json
import os
import stat
import sys
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path, PureWindowsPath

from .knowledge import KnowledgeDocument, KnowledgeSnapshot
from .scope import HASH_PATTERN, checked_fields, identifier

# 本地导入资源限额，独立于检索和调查预算。
MAX_MANIFEST_BYTES = 1 << 20
MAX_DOCUMENT_BYTES = 2 << 20
MAX_BATCH_BYTES = 8 << 20
MAX_DOCUMENTS = 256
_DOCUMENT_FIELDS = {
    "domain_id",
    "document_id",
    "document_version",
    "source",
    "valid_from",
    "valid_to",
    "path",
    "sha256",
}
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("知识清单含重复字段")
    return obj


def _name(value, field):
    value = identifier(value, field)
    if not value.isprintable():
        raise ValueError("知识标识或来源含不可打印字符")
    return value


def _digest(value):
    if not isinstance(value, str) or not HASH_PATTERN.fullmatch(value):
        raise ValueError("指纹须为小写 SHA-256")
    return value


def _read(root, relative, limit):
    """逐级相对已打开的目录读取，避免路径检查后重新解析符号链接。"""
    if not relative.isprintable() or "\\" in relative or PureWindowsPath(relative).drive:
        raise ValueError("文件须使用包内相对路径")
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("文件路径不能越出知识包")
    with ExitStack() as opened:
        for part in parts[:-1]:
            root = os.open(part, _DIRECTORY, dir_fd=root)
            opened.callback(os.close, root)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        opened.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("知识包只接受限额内的普通文件")
        with open(fd, "rb", closefd=False) as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("知识包超过导入限额")
        return raw


def _load(root, filename):
    raw = _read(root, filename, MAX_MANIFEST_BYTES)
    manifest = checked_fields(
        json.loads(raw.decode("utf-8"), object_pairs_hook=_unique),
        {"domain_id", "snapshot_id", "documents"},
    )
    domain = _name(manifest["domain_id"], "domain_id")
    snapshot = _name(manifest["snapshot_id"], "snapshot_id")
    items = manifest["documents"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_DOCUMENTS:
        raise ValueError("知识清单须含限额内的非空文档列表")

    remaining = MAX_BATCH_BYTES
    docs = []
    for item in items:
        meta = checked_fields(item, _DOCUMENT_FIELDS)
        if meta["domain_id"] != domain:
            raise ValueError("文档与清单的域不一致")
        for key in ("document_id", "document_version", "source"):
            _name(meta[key], key)
        relative = meta.pop("path")
        expected = _digest(meta.pop("sha256"))
        if not isinstance(relative, str) or Path(relative).suffix.lower() not in (".md", ".txt"):
            raise ValueError("仅接受 Markdown 或纯文本文件")
        body = _read(root, relative, min(MAX_DOCUMENT_BYTES, remaining))
        if sha256(body).hexdigest() != expected:
            raise ValueError("知识原文与登记指纹不一致")
        if b"\x00" in body:
            raise ValueError("知识原文含空字符")
        remaining -= len(body)
        docs.append(KnowledgeDocument(**meta, status="staged", text=body.decode("utf-8")))
    return KnowledgeSnapshot(snapshot, tuple(docs))


def read_manifest(path: Path) -> KnowledgeSnapshot:
    """在写库前校验域、版本、原始文件字节和时间。按原文保留换行与字符位置。"""
    path = Path(path)
    try:
        root = os.open(path.parent, _DIRECTORY)
        try:
            return _load(root, path.name)
        finally:
            os.close(root)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("请核对 UTF-8 清单格式、文件路径及编码") from None


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "参数无效，请使用 --help 查看知识导入用法。\n")


def main(argv=None, *, catalog=None):
    parser = _Parser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("stage", help="核验并暂存知识包").add_argument("manifest", type=Path)
    for command, description in (("approve", "批准"), ("quarantine", "隔离")):
        review = actions.add_parser(command, help=description + "指定的暂存快照", allow_abbrev=False)
        for field in ("domain-id", "snapshot-id", "staged-hash"):
            review.add_argument("--" + field, required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "stage":
            snapshot = read_manifest(args.manifest)
            domain, key, status = snapshot.documents[0].domain_id, snapshot.snapshot_id, "staged"
        else:
            domain = _name(args.domain_id, "domain_id")
            key = _name(args.snapshot_id, "snapshot_id")
            staged_hash = _digest(args.staged_hash)
            status = "approved" if args.action == "approve" else "quarantined"
    except ValueError as exc:
        print(f"知识包校验失败。{exc}", file=sys.stderr)
        return 2

    try:
        if catalog is None:
            from .knowledge_catalog import KnowledgeCatalog

            catalog = KnowledgeCatalog()
        if status == "staged":
            digest = catalog.stage(snapshot)
        else:
            digest = catalog.review(
                domain_id=domain, snapshot_id=key, staged_hash=staged_hash, status=status
            )
        receipt = {
            "domain_id": domain,
            "snapshot_id": key,
            "status": status,
            "snapshot_hash": _digest(digest),
        }
    except Exception:  # noqa: BLE001
        # 驱动和目录异常可能含连接信息、SQL 或原始行，不转发给命令输出。
        print("知识目录操作失败，请核对导入身份、域授权、快照指纹及当前版本状态。", file=sys.stderr)
        return 1
    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
