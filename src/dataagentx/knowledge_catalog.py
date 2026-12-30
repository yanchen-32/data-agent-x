"""受信 CLI 分批导入知识。运行时只从当前授权 Scope 绑定的只读视图复原清单。"""

from contextlib import closing, contextmanager
from dataclasses import asdict, replace

from .evidence_store import EvidenceError, canonical
from .knowledge import KnowledgeDocument, KnowledgeSnapshot
from .scope import HASH_PATTERN, ScopeSpec, identifier


class KnowledgeCatalogError(ValueError):
    """导入端可展示的错误，不携带数据库原始错误或文档正文。"""


class KnowledgeUnavailable(EvidenceError):
    """未找到与授权指纹匹配的获批清单。"""


def _connect():
    import psycopg2

    return psycopg2.connect(dbname="app_state", user="dax_knowledge_import", connect_timeout=5)


def _restore(domain, key, digest, rows, status):
    """审批前及授权读回时均从原文重建，使用与离线检索相同的指纹规则。"""
    if not isinstance(rows, list) or not rows:
        raise ValueError("知识清单为空")
    docs = tuple(KnowledgeDocument(**row) for row in rows)
    if any(d.domain_id != domain or d.status != "staged" for d in docs):
        raise ValueError("知识清单的域或状态不一致")
    if KnowledgeSnapshot(key, docs).snapshot_hash != digest:
        raise ValueError("待审清单指纹不一致")
    return KnowledgeSnapshot(key, tuple(replace(d, status=status) for d in docs))


class KnowledgeCatalog:
    """原子暂存和显式签审。重试不会更改已存在的原文或既有审批结果。"""

    def __init__(self, connect=_connect):
        self._connect = connect

    @contextmanager
    def _transaction(self):
        import psycopg2

        try:
            with closing(self._connect()) as conn, conn, conn.cursor() as cur:
                cur.execute("SELECT current_database(), session_user, current_user")
                if cur.fetchone() != ("app_state", "dax_knowledge_import", "dax_knowledge_import"):
                    raise KnowledgeCatalogError("知识导入身份或存储目标错误")
                yield cur
        except KnowledgeCatalogError:
            raise
        except psycopg2.errors.InsufficientPrivilege:
            raise KnowledgeCatalogError("当前导入身份未获该域授权") from None
        except psycopg2.errors.RaiseException:
            raise KnowledgeCatalogError("知识快照状态或文档版本冲突") from None
        except (psycopg2.Error, OSError):
            raise KnowledgeCatalogError("知识目录写入失败，请核对连接和存储配置") from None
        except (TypeError, ValueError):
            raise KnowledgeCatalogError("知识清单格式或内容指纹不一致") from None

    def stage(self, snapshot: KnowledgeSnapshot) -> str:
        if type(snapshot) is not KnowledgeSnapshot or not snapshot.documents:
            raise KnowledgeCatalogError("需要非空知识清单")
        domain = snapshot.documents[0].domain_id
        if any(d.domain_id != domain or d.status != "staged" for d in snapshot.documents):
            raise KnowledgeCatalogError("仅可暂存同一域的待审文档")
        with self._transaction() as cur:
            cur.execute(
                "SELECT dax_knowledge.stage(%s,%s,%s,%s::jsonb)",
                (
                    domain,
                    snapshot.snapshot_id,
                    snapshot.snapshot_hash,
                    canonical([asdict(d) for d in snapshot.documents]),
                ),
            )
        return snapshot.snapshot_hash

    def review(self, *, domain_id: str, snapshot_id: str, staged_hash: str, status: str) -> str:
        if status not in ("approved", "quarantined"):
            raise KnowledgeCatalogError("审批结果须为 approved 或 quarantined")
        if not isinstance(staged_hash, str) or not HASH_PATTERN.fullmatch(staged_hash):
            raise KnowledgeCatalogError("需要完整的待审清单指纹")
        args = domain_id, snapshot_id, staged_hash, status
        with self._transaction() as cur:
            identifier(domain_id, "domain_id")
            identifier(snapshot_id, "knowledge_snapshot_id")
            cur.execute("SELECT * FROM dax_knowledge.review_input(%s,%s,%s,%s)", args)
            row = cur.fetchone()
            if row is None:
                raise KnowledgeCatalogError("未找到匹配指纹及审批状态的知识快照")
            documents, previous = row
            if previous is not None:
                return previous
            reviewed = _restore(domain_id, snapshot_id, staged_hash, documents, status)
            cur.execute("SELECT dax_knowledge.review(%s,%s,%s,%s,%s)", (*args, reviewed.snapshot_hash))
        return reviewed.snapshot_hash


def load_approved(cur, scope: ScopeSpec) -> KnowledgeSnapshot:
    """调用方须先在当前调查事务重验主体及 Scope。缺失、错版、内容不符均禁止检索。"""
    if type(scope) is not ScopeSpec:
        raise EvidenceError("缺少受信知识口径")
    cur.execute(
        """SELECT staged_hash, documents FROM dax_knowledge.approved_snapshots
           WHERE domain_id=%s AND snapshot_id=%s AND snapshot_hash=%s""",
        (scope.domain_id, scope.knowledge_snapshot_id, scope.knowledge_snapshot_hash),
    )
    row = cur.fetchone()
    if row is None:
        raise KnowledgeUnavailable("缺少匹配的已批准知识快照")
    try:
        result = _restore(scope.domain_id, scope.knowledge_snapshot_id, *row, "approved")
    except (TypeError, ValueError):
        raise EvidenceError("知识清单内容校验失败") from None
    if result.snapshot_hash != scope.knowledge_snapshot_hash:
        raise EvidenceError("知识清单与冻结口径不一致")
    return result
