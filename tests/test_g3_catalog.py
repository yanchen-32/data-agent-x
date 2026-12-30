"""隔离 PostgreSQL 中验证知识版本、原子批次与审核状态。"""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest
from test_scope_query_spec import context, scope_request  # noqa: F401

from dataagentx.evidence_store import EvidenceError, EvidenceStore
from dataagentx.knowledge import KnowledgeDocument, KnowledgeSnapshot
from dataagentx.knowledge_catalog import (
    KnowledgeCatalog,
    KnowledgeCatalogError,
    load_approved,
)
from dataagentx.scope import freeze_scope

PG = pytest.mark.skipif(
    os.getenv("DAX_G303_TEST") != "1" or os.getenv("PGDATABASE") != "dax_g1_probe_db",
    reason="需要隔离的 G3 PostgreSQL 实例",
)
A, B = "domain_m02_a", "domain_m02_b"


@pytest.fixture
def rule():
    return KnowledgeDocument(
        A,
        "rule_" + uuid4().hex,
        "v1",
        "审核手册",
        "2026-01-01T08:00:00+08:00",
        None,
        "staged",
        "退款规则\r\n",
    )


def package(*docs):
    return KnowledgeSnapshot("rules_" + uuid4().hex, docs)


def decide(snapshot, status="approved", *, digest=None):
    return KnowledgeCatalog().review(
        domain_id=snapshot.documents[0].domain_id,
        snapshot_id=snapshot.snapshot_id,
        status=status,
        staged_hash=digest or snapshot.snapshot_hash,
    )


@pytest.fixture
def read(context, scope_request):  # noqa: F811
    def lookup(snapshot, digest, *, domain=A):
        item = replace(
            context.snapshots[0],
            domain_id=domain,
            knowledge_snapshot_id=snapshot.snapshot_id,
            knowledge_snapshot_hash=digest,
        )
        auth = replace(
            context,
            domain_id=domain,
            database=replace(context.database, domain_id=domain),
            snapshots=(item,),
        )
        scope = freeze_scope(
            scope_request, authorization=auth, domain_id=domain, snapshot_id=item.snapshot_id
        )
        with EvidenceStore()._transaction(readonly=True) as cur:
            return load_approved(cur, scope)

    return lookup


def test_only_nonempty_staged_single_domain_batches(rule):
    for snapshot in (
        package(),
        package(rule, replace(rule, domain_id=B)),
        package(replace(rule, status="approved")),
    ):
        with pytest.raises(KnowledgeCatalogError):
            KnowledgeCatalog().stage(snapshot)
    with pytest.raises(KnowledgeCatalogError):
        decide(package(rule), "staged")


@PG
def test_approved_version_can_be_reopened_after_new_release(rule, read):
    old = package(rule)
    for _ in range(2):
        assert KnowledgeCatalog().stage(old) == old.snapshot_hash
    with pytest.raises(EvidenceError):
        read(old, old.snapshot_hash)
    with pytest.raises(KnowledgeCatalogError):
        decide(old, digest="f" * 64)
    approved = decide(old)
    assert approved != old.snapshot_hash and decide(old) == approved
    with pytest.raises(KnowledgeCatalogError):
        decide(old, "quarantined")
    with pytest.raises(KnowledgeCatalogError):
        KnowledgeCatalog().stage(old)
    current = package(replace(rule, document_version="v2", text="另一期退款规则"))
    KnowledgeCatalog().stage(current)
    digest = decide(current)
    assert read(current, digest).documents[0].document_version == "v2"
    assert read(old, approved).documents == (replace(rule, status="approved"),)
    with pytest.raises(EvidenceError):
        read(old, digest)


@PG
def test_domain_isolation_and_quarantine(rule, read):
    first = package(rule)
    other = replace(first, documents=(replace(rule, domain_id=B, text="另一域规则"),))
    KnowledgeCatalog().stage(first)
    KnowledgeCatalog().stage(other)
    digest = decide(first)
    assert read(first, digest).documents[0].text == rule.text
    isolated = decide(other, "quarantined")
    assert decide(other, "quarantined") == isolated
    with pytest.raises(KnowledgeCatalogError):
        decide(other)
    with pytest.raises(EvidenceError):
        read(other, isolated, domain=B)
    with pytest.raises(EvidenceError):
        read(first, digest, domain=B)


@PG
@pytest.mark.parametrize(
    "changed", [{"text": "不同正文"}, {"source": "不同来源"}, {"valid_to": "2027-01-01T00:00:00Z"}]
)
def test_version_conflict_rolls_back_whole_batch(rule, changed, read):
    KnowledgeCatalog().stage(package(rule))
    extra = replace(rule, document_id="a" + rule.document_id)
    conflict = package(extra, replace(rule, **changed))
    with pytest.raises(KnowledgeCatalogError):
        KnowledgeCatalog().stage(conflict)
    # 复用原快照 ID 和首份文档的版本，能成功说明两张表都没有半批残留。
    corrected = replace(conflict, documents=(replace(extra, text="修正正文"), rule))
    KnowledgeCatalog().stage(corrected)
    assert len(read(corrected, decide(corrected)).documents) == 2


@PG
def test_import_identity_and_minimum_privileges(rule):
    import psycopg2

    with pytest.raises(KnowledgeCatalogError, match="未获该域授权"):
        KnowledgeCatalog().stage(package(replace(rule, domain_id="unregistered")))
    with pytest.raises(KnowledgeCatalogError, match="身份"):
        KnowledgeCatalog(connect=lambda: psycopg2.connect(dbname="app_state")).stage(package(rule))
    with closing(psycopg2.connect(dbname="app_state")) as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT has_schema_privilege('dax_knowledge_import', 'dax_state', 'USAGE'),
                      has_table_privilege('dax_knowledge_import','dax_knowledge.import_grants','INSERT'),
                      has_table_privilege('dax_evidence','dax_knowledge.snapshots','SELECT'),
                      has_table_privilege('dax_evidence','dax_knowledge.approved_snapshots','SELECT'),
                      has_table_privilege('dax_evidence','dax_knowledge.approved_snapshots','UPDATE'),
                      has_function_privilege('dax_evidence','dax_knowledge.stage(text,text,text,jsonb)','EXECUTE')"""
        )
        assert cur.fetchone() == (False, False, False, True, False, False)


@PG
def test_revoked_import_grant_stops_review(rule):
    import psycopg2

    domain = "temporary_" + uuid4().hex
    snapshot = package(replace(rule, domain_id=domain))
    with closing(psycopg2.connect(dbname="app_state")) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dax_knowledge.import_grants VALUES ('dax_knowledge_import',%s)",
                (domain,),
            )
            try:
                KnowledgeCatalog().stage(snapshot)
            finally:
                cur.execute(
                    """DELETE FROM dax_knowledge.import_grants
                       WHERE role_name='dax_knowledge_import' AND domain_id=%s""",
                    (domain,),
                )
            with pytest.raises(KnowledgeCatalogError, match="未获该域授权"):
                decide(snapshot)
            cur.execute(
                "SELECT status, reviewed_at FROM dax_knowledge.snapshots WHERE domain_id=%s AND snapshot_id=%s",
                (domain, snapshot.snapshot_id),
            )
            assert cur.fetchone() == ("staged", None)


@PG
def test_competing_approval_has_one_winner(rule):
    snapshot = package(rule)
    KnowledgeCatalog().stage(snapshot)
    gate = Barrier(2)

    def review(status):
        gate.wait(timeout=5)
        try:
            return decide(snapshot, status)
        except KnowledgeCatalogError:
            return None

    choices = ("approved", "quarantined")
    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(review, choices))
    assert results.count(None) == 1
    winner = 1 - results.index(None)
    assert decide(snapshot, choices[winner]) == results[winner]
    with pytest.raises(KnowledgeCatalogError):
        decide(snapshot, choices[1 - winner])


@PG
@pytest.mark.parametrize("reviewed", [False, True])
def test_corrupt_manifest_never_publishes(rule, reviewed, read):
    import psycopg2

    snapshot = package(rule)
    KnowledgeCatalog().stage(snapshot)
    digest = decide(snapshot) if reviewed else None
    with closing(psycopg2.connect(dbname="app_state")) as conn, conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE dax_knowledge.snapshots SET documents = jsonb_set(documents, '{0,text}', '"被修改"')
               WHERE domain_id = %s AND snapshot_id = %s""",
            (A, snapshot.snapshot_id),
        )
        assert cur.rowcount == 1
    if reviewed:
        with pytest.raises(EvidenceError):
            read(snapshot, digest)
    else:
        with pytest.raises(KnowledgeCatalogError):
            decide(snapshot)
