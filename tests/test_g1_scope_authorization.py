from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from dataagentx.query_spec import dispatch_query
from dataagentx.scope import AuthorizationContext, BoundaryError, DatabaseTarget, SnapshotAccess, freeze_scope


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def m02():
    oracle = ROOT / "reference/manual_checks/G0_M02_cross_domain_expected.json"
    raw_oracle = oracle.read_bytes()
    assert sha256(raw_oracle).hexdigest() == "d6b831e08c943a259a56c4ed24db0dd153585c994c759685002dbc6be86ba8a6"
    inputs = json.loads(raw_oracle)["sources"]
    cases = {}
    for side in ("a", "b"):
        binding = inputs[f"input_{side}"]
        raw = (ROOT / binding["path"]).read_bytes()
        assert sha256(raw).hexdigest() == binding["sha256"]
        fixture = json.loads(raw)["input"]
        context = fixture["context"]
        domain_id, snapshot_id = context["domain_id"], context["snapshot_id"]
        regions = {row["region_id"] for row in fixture["dimensions"]["regions"]}
        # 只在测试授权目录里增加限制和假定可用状态，原冻结输入维持原字节。
        grant = SnapshotAccess(
            domain_id=domain_id, snapshot_id=snapshot_id, snapshot_hash=binding["input_sha256"],
            knowledge_snapshot_id=f"test_knowledge_{side}", knowledge_snapshot_hash="a" * 64,
            registered_regions=regions | {f"region_{side}_restricted"},
            allowed_regions=regions, status="approved", **context["watermark"],
        )
        target = DatabaseTarget(domain_id, f"dax_runtime_{side}", f"dax_domain_{side}")
        authorization = AuthorizationContext(f"analyst_{side}", domain_id, 1, "test_metric_v1", target, (grant,))
        payload = {
            key: value for key, value in context.items()
            if key not in {"domain_id", "snapshot_id", "watermark", "windows"}
        }
        payload.update(windows=list(context["windows"].values()), dimensions=["category"])
        cases[side] = (authorization, payload)
    return cases


def scope_for(case, **overrides):
    authorization, payload = case
    options = {
        "authorization": authorization,
        "domain_id": authorization.domain_id,
        "snapshot_id": authorization.snapshots[0].snapshot_id,
    }
    return freeze_scope(payload, **(options | overrides))


def request_for(scope):
    return {"template_id": "cohort_by_dimension", "scope_hash": scope.scope_hash, "dimension": "category"}


@pytest.mark.parametrize("side", ["a", "b"])
def test_m02_valid_request_dispatches_only_to_its_domain_target(m02, side):
    auth, _ = m02[side]
    other, _ = m02["b" if side == "a" else "a"]
    scope = scope_for(m02[side])
    executor = Mock(return_value="received")
    assert dispatch_query(request_for(scope), scope=scope, authorization=auth, execute=executor) == "received"
    executor.assert_called_once()
    spec = executor.call_args.args[0]
    assert spec.database is auth.database and spec.database != other.database
    assert (spec.database.role, spec.database.view_schema) == (f"dax_runtime_{side}", f"dax_domain_{side}")
    assert spec.scope.region_ids == ("region_shared",)
    assert spec.scope.snapshot_id == other.snapshots[0].snapshot_id
    assert spec.scope.scope_hash != scope_for(m02["b" if side == "a" else "a"]).scope_hash


@pytest.mark.parametrize(("attack", "status"), [
    ("unauthenticated", 401), ("body_domain", 400), ("foreign_domain", 403),
    ("unregistered_snapshot", 403), ("foreign_only_snapshot", 403),
    ("forbidden_region", 403), ("foreign_region", 403), ("unfiltered_restricted_region", 403),
    ("nonapproved_snapshot", 403),
])
def test_scope_rejections_do_not_reach_executor(m02, attack, status):
    auth, payload = m02["a"]
    other, _ = m02["b"]
    options = {"authorization": auth, "domain_id": auth.domain_id, "snapshot_id": auth.snapshots[0].snapshot_id}
    if attack == "unauthenticated":
        options["authorization"] = dict(principal_id=auth.principal_id, domain_id=auth.domain_id)
    elif attack == "body_domain":
        payload = payload | {"domain_id": other.domain_id}
    elif attack == "foreign_domain":
        options["domain_id"] = other.domain_id
    elif attack == "unregistered_snapshot":
        options["snapshot_id"] = "missing_snapshot"
    elif attack == "foreign_only_snapshot":
        foreign = replace(other.snapshots[0], snapshot_id="only_b")
        other = replace(other, snapshots=(foreign,))
        options["snapshot_id"] = scope_for((other, m02["b"][1])).snapshot_id
    elif attack == "forbidden_region":
        payload = payload | {"filters": {"region_ids": ["region_a_restricted"]}}
    elif attack == "foreign_region":
        payload = payload | {"filters": {"region_ids": ["region_b_restricted"]}}
    elif attack == "unfiltered_restricted_region":
        payload = payload | {"filters": {"region_ids": []}}
    elif attack == "nonapproved_snapshot":
        options["authorization"] = replace(auth, snapshots=(replace(auth.snapshots[0], status="staged"),))

    executor = Mock()
    with pytest.raises(BoundaryError) as failure:
        scope = freeze_scope(payload, **options)
        dispatch_query(request_for(scope), scope=scope, authorization=auth, execute=executor)
    assert failure.value.status_code == status
    executor.assert_not_called()


@pytest.mark.parametrize(("attack", "status"), [
    ("foreign_same_local_snapshot", 403), ("same_domain_other_subject", 403), ("rights_revoked", 403),
    ("region_revoked", 403), ("snapshot_quarantined", 403), ("snapshot_version_changed", 403),
    ("foreign_scope_hash", 400), ("scope_mapping", 400), ("multiple_dimensions", 400),
    ("candidate_sql", 400), ("database_override", 400), ("view_override", 400),
])
def test_query_is_reauthorized_and_invalid_spec_never_reaches_sql_boundary(m02, attack, status):
    auth, _ = m02["a"]
    scope = scope_for(m02["a"])
    request = request_for(scope)
    if attack == "foreign_same_local_snapshot":
        auth, _ = m02["b"]
    elif attack == "same_domain_other_subject":
        auth = replace(auth, principal_id="analyst_other")
    elif attack == "rights_revoked":
        auth = replace(auth, auth_version=2)
    elif attack == "region_revoked":
        auth = replace(auth, snapshots=(replace(auth.snapshots[0], allowed_regions=set()),))
    elif attack == "snapshot_quarantined":
        auth = replace(auth, snapshots=(replace(auth.snapshots[0], status="quarantined"),))
    elif attack == "snapshot_version_changed":
        auth = replace(auth, snapshots=(replace(auth.snapshots[0], snapshot_hash="b" * 64),))
    elif attack == "foreign_scope_hash":
        request["scope_hash"] = scope_for(m02["b"]).scope_hash
    elif attack == "scope_mapping":
        scope = scope.as_payload()
    elif attack == "multiple_dimensions":
        request["dimension"] = ["category", "channel"]
    elif attack == "candidate_sql":
        request["candidate_sql"] = "SELECT 1"
    elif attack == "database_override":
        request["database"] = "dax_runtime_b"
    elif attack == "view_override":
        request["view_schema"] = "dax_domain_b"

    executor = Mock()
    with pytest.raises(BoundaryError) as failure:
        dispatch_query(request, scope=scope, authorization=auth, execute=executor)
    assert failure.value.status_code == status
    executor.assert_not_called()


def test_trusted_config_rejects_cross_domain_bindings(m02):
    auth_a, _ = m02["a"]
    auth_b, _ = m02["b"]
    with pytest.raises(ValueError, match="数据库目标必须绑定当前域"):
        replace(auth_a, database=auth_b.database)
    with pytest.raises(ValueError, match="当前域的服务端目录"):
        replace(auth_a, snapshots=auth_b.snapshots)
