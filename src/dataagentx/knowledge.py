"""受信目录中的离线规则检索。命中仅提供候选引用，不签发证据或执行文档指令。"""

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from .evidence_store import fingerprint
from .http_contract import BASELINE
from .scope import (
    AuthorizationContext,
    ScopeSpec,
    authorize_scope,
    forbidden,
    identifier,
    invalid,
    utc_instant,
)

_CONFIG = BASELINE["retrieval"]
_SIZE = _CONFIG["chunk_max_characters"]
_STEP = _SIZE - _CONFIG["overlap_characters"]
_TOP_K = _CONFIG["top_k"]
_RUN = re.compile(r"([a-z0-9]+)|[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002fa1f\U00030000-\U000323af]+")


def _terms(text):
    for match in _RUN.finditer(unicodedata.normalize("NFKC", text).casefold()):
        if match[1]:
            yield match[1]
        else:
            run = match[0]
            for i in range(len(run) - 1):
                yield run[i : i + 2]


@dataclass(frozen=True, slots=True)
class KnowledgeDocument:
    domain_id: str
    document_id: str
    document_version: str
    source: str
    valid_from: str
    valid_to: str | None
    status: str
    text: str = field(repr=False)

    def __post_init__(self):
        for name in ("domain_id", "document_id", "document_version", "source"):
            identifier(getattr(self, name), name)
        if self.status not in ("staged", "approved", "quarantined"):
            raise ValueError("无效的知识审批状态")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("知识正文不能为空")
        object.__setattr__(self, "valid_from", utc_instant(self.valid_from, "valid_from"))
        if self.valid_to is not None:
            object.__setattr__(self, "valid_to", utc_instant(self.valid_to, "valid_to"))
            if self.valid_to <= self.valid_from:
                raise ValueError("知识有效区间为空或倒置")


@dataclass(frozen=True, slots=True)
class KnowledgeHit:
    chunk_id: str
    source: str
    score: float
    document_id: str
    document_version: str
    position: str
    quote: str = field(repr=False)
    valid_from: str
    valid_to: str | None

    def payload(self) -> dict:
        return {
            "document_id": self.document_id,
            "document_version": self.document_version,
            "position": self.position,
            "quote": self.quote,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
        }


@dataclass(frozen=True, slots=True)
class KnowledgeSnapshot:
    """服务端预选版本，每域每文档最多一版。清单顺序不影响指纹或同分排序。"""

    snapshot_id: str
    documents: tuple[KnowledgeDocument, ...] = field(repr=False)
    snapshot_hash: str = field(init=False)

    def __post_init__(self):
        identifier(self.snapshot_id, "knowledge_snapshot_id")
        docs = tuple(self.documents)
        if any(type(d) is not KnowledgeDocument for d in docs):
            raise ValueError("知识清单含无效文档")
        indexed = {(d.domain_id, d.document_id): d for d in docs}
        if len(indexed) != len(docs):
            raise ValueError("同一域的文档重复或未选定唯一版本")
        ordered = tuple(indexed[key] for key in sorted(indexed))
        object.__setattr__(self, "documents", ordered)
        digest = fingerprint([self.snapshot_id, [fingerprint(asdict(d)) for d in ordered]])
        object.__setattr__(self, "snapshot_hash", digest)

    def _chunks(self, scope):
        for doc in self.documents:
            if doc.domain_id != scope.domain_id or doc.status != "approved":
                continue
            if scope.as_of < doc.valid_from or (doc.valid_to is not None and scope.as_of >= doc.valid_to):
                continue
            for start in range(0, len(doc.text), _STEP):
                quote = doc.text[start : start + _SIZE]
                yield doc, start, Counter(_terms(quote))
                if start + _SIZE >= len(doc.text):
                    break

    def search(
        self,
        query: str,
        *,
        scope: ScopeSpec,
        authorization: AuthorizationContext,
        top_k: int = _TOP_K,
        checkpoint: Callable[[], None] | None = None,
    ) -> tuple[KnowledgeHit, ...]:
        authorize_scope(scope, authorization)
        if (scope.knowledge_snapshot_id, scope.knowledge_snapshot_hash) != (
            self.snapshot_id,
            self.snapshot_hash,
        ):
            raise forbidden()
        if not isinstance(query, str) or not 1 <= len(query) <= 4096 or not query.strip():
            raise invalid("查询须为 1 至 4096 字符的非空文本", "query")
        if type(top_k) is not int or not 1 <= top_k <= _TOP_K:
            raise invalid("返回片段数超出契约范围", "top_k")

        # 只在本次有权使用的片段中计算长度与 IDF。查询词去重并固定求和次序。
        terms = dict.fromkeys(_terms(query))
        if not terms:
            return ()
        # 全部可见片段参与平均长度和 IDF，内存中仅保留匹配词频。
        n = total = 0
        df, matches = Counter(), []
        for doc, start, tf in self._chunks(scope):
            if checkpoint:
                checkpoint()
            length = tf.total()
            n += 1
            total += length
            counts = {term: freq for term, freq in tf.items() if term in terms}
            if counts:
                df.update(counts.keys())
                matches.append((doc, start, length, counts))
        if not matches:
            return ()
        average_length = total / n
        idf = {t: math.log1p((n - df[t] + 0.5) / (df[t] + 0.5)) for t in terms if df[t]}
        k1, b = 1.2, 0.75
        ranked = []
        for doc, start, length, tf in matches:
            if checkpoint:
                checkpoint()
            norm = k1 * (1 - b + b * length / average_length)
            score = sum(
                weight * (k1 + 1) * tf[t] / (tf[t] + norm) for t, weight in idf.items() if t in tf
            )
            if score > 0:
                ranked.append((score, doc, start))
        ranked.sort(key=lambda r: (-r[0], r[1].document_id, r[2]))
        hits = []
        for score, doc, start in ranked[:top_k]:
            quote = doc.text[start : start + _SIZE]
            position = f"{start}:{start + len(quote)}"
            chunk_id = fingerprint([doc.domain_id, doc.document_id, doc.document_version, position])
            hits.append(
                KnowledgeHit(
                    chunk_id,
                    doc.source,
                    score,
                    doc.document_id,
                    doc.document_version,
                    position,
                    quote,
                    doc.valid_from,
                    doc.valid_to,
                )
            )
        return tuple(hits)
