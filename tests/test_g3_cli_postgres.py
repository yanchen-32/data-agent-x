"""新进程逐步执行导入命令，以真实 app_state 调查身份重新读取已批准原文。"""

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from test_scope_query_spec import context, scope_request  # noqa: F401

from dataagentx.evidence_store import EvidenceError, EvidenceStore
from dataagentx.knowledge_catalog import load_approved
from dataagentx.knowledge_import import read_manifest
from dataagentx.scope import DatabaseTarget, freeze_scope

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "examples/knowledge/manifest.json"
pytestmark = pytest.mark.skipif(
    os.getenv("DAX_G303_TEST") != "1" or os.getenv("PGDATABASE") != "dax_g1_probe_db",
    reason="仅在显式启用的隔离目录执行",
)


def _cli(*args, expected=0):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "dataagentx.knowledge_import", *args],
        capture_output=True,
        text=True,
        timeout=15,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == expected
    if expected:
        assert not result.stdout
        assert "目录操作失败" in result.stderr
        return None
    assert not result.stderr
    receipt = json.loads(result.stdout)
    assert set(receipt) == {"domain_id", "snapshot_id", "status", "snapshot_hash"}
    return receipt


def test_sample_import_separate_processes(context, scope_request):  # noqa: F811
    sample = read_manifest(MANIFEST)
    staged = _cli("stage", MANIFEST)
    assert staged["status"] == "staged" and staged["snapshot_hash"] == sample.snapshot_hash
    domain = staged["domain_id"]
    key = staged["snapshot_id"]
    snap = replace(
        context.snapshots[0],
        domain_id=domain,
        knowledge_snapshot_id=key,
        knowledge_snapshot_hash=sample.snapshot_hash,
    )
    identity = replace(
        context,
        domain_id=domain,
        snapshots=(snap,),
        database=DatabaseTarget(domain, "dax_runtime_a", "dax_domain_a"),
    )

    def scoped_read(auth):
        scope = freeze_scope(
            scope_request, authorization=auth, domain_id=domain, snapshot_id=snap.snapshot_id
        )
        with EvidenceStore()._transaction(readonly=True) as cur:
            return load_approved(cur, scope)

    with pytest.raises(EvidenceError):
        scoped_read(identity)
    args = ["--domain-id", domain, "--snapshot-id", key, "--staged-hash"]
    _cli("approve", *args, "0" * 64, expected=1)
    approved = _cli("approve", *args, sample.snapshot_hash)
    assert approved["status"] == "approved"
    assert approved["snapshot_hash"] != sample.snapshot_hash
    _cli("quarantine", *args, sample.snapshot_hash, expected=1)
    current = replace(snap, knowledge_snapshot_hash=approved["snapshot_hash"])
    restored = scoped_read(replace(identity, snapshots=(current,)))
    assert restored.documents == (replace(sample.documents[0], status="approved"),)
    assert restored.snapshot_hash == approved["snapshot_hash"]
    print("G3_IMPORT", json.dumps([staged, approved], sort_keys=True))
