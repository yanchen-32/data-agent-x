"""显式启用后，以已装载合成正例的隔离 PostgreSQL 验收 G1-04。"""

from contextlib import closing
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from dataagentx.postgres_query import execute_postgres
from dataagentx.query_spec import build_query_spec
from dataagentx.scope import AuthorizationContext, BoundaryError, DatabaseTarget, SnapshotAccess, freeze_scope
from dataagentx.sql_templates import compile_query


pytestmark = pytest.mark.skipif(os.environ.get("DAX_G104_TEST") != "1", reason="需要独立 PostgreSQL 合成测试库")
ROOT = Path(__file__).resolve().parents[1]
APPROVED = "g1-02-domain-probe"
REPEATED = "g1-04-repeat-refund"
STAGED = "snapshot_m02_pair_v1"


@pytest.fixture(scope="module")
def db():
    import psycopg2
    from psycopg2.extensions import connection

    assert os.environ.get("PGDATABASE") == "dax_g1_probe_db"

    class TrackedConnection(connection):
        status_after_exit = None
        exit_error = None

        def __exit__(self, exc_type, exc_value, traceback):
            result = super().__exit__(exc_type, exc_value, traceback)
            self.status_after_exit = self.get_transaction_status()
            self.exit_error = exc_type
            return result

    def connect(user):
        return psycopg2.connect(user=user, connect_timeout=5, connection_factory=TrackedConnection)

    return connect


@pytest.fixture(scope="module")
def oracle():
    source = (ROOT / "reference/manual_checks/G0_M02_cross_domain_expected.json").read_bytes()
    assert sha256(source).hexdigest() == "d6b831e08c943a259a56c4ed24db0dd153585c994c759685002dbc6be86ba8a6"
    return json.loads(source)


def as_scope(oracle, side, snapshot_id=APPROVED, *, windows=None, snapshot_hash=None):
    binding = oracle["sources"][f"input_{side}"]
    source = (ROOT / binding["path"]).read_bytes()
    assert sha256(source).hexdigest() == binding["sha256"]
    data = json.loads(source)["input"]["context"]
    domain = data["domain_id"]
    grant = SnapshotAccess(
        domain, snapshot_id, snapshot_hash or binding["input_sha256"], "test_knowledge", "a" * 64,
        **data["watermark"], registered_regions={"region_shared"}, allowed_regions={"region_shared"},
        status="approved",
    )
    target = DatabaseTarget(domain, f"dax_runtime_{side}", f"dax_domain_{side}")
    auth = AuthorizationContext(f"analyst_{side}", domain, 1, "test_metric", target, (grant,))
    request = {key: data[key] for key in ("metric_id", "horizon_seconds", "as_of", "business_timezone", "filters")}
    request["windows"] = windows if windows is not None else [data["windows"]["baseline"], data["windows"]["current"]]
    return auth, freeze_scope(request, authorization=auth, domain_id=domain, snapshot_id=snapshot_id)


def request_for(scope):
    return {"template_id": "cohort_totals", "scope_hash": scope.scope_hash}


def match_oracle(totals, oracle, side):
    metrics = oracle["cases"][f"M02-{side.upper()}"]["expected"]["metrics"]
    assert len(totals) == 2
    for index, (total, window) in enumerate(zip(totals, ("baseline", "current"))):
        expected = metrics[window]
        assert total.window_index == index
        assert (total.paid_orders, total.refunded_orders, total.candidate_rate) == (
            expected["N"], expected["U"], Fraction(expected["rate"]),
        )
        print(f"M02-{side.upper()} {window} N={total.paid_orders} U={total.refunded_orders} "
              f"candidate_rate={total.candidate_rate}")


@pytest.mark.parametrize("side", ("a", "b"))
@pytest.mark.usefixtures("db")
def test_postgres_m02_totals_match_frozen_oracle(oracle, side):
    auth, scope = as_scope(oracle, side)
    totals = execute_postgres(request_for(scope), scope=scope, authorization=auth)
    match_oracle(totals, oracle, side)


@pytest.mark.parametrize("side,other", (("a", "b"), ("b", "a")))
def test_foreign_domain_parameter_cannot_retrieve_other_scope(db, oracle, side, other):
    auth, scope = as_scope(oracle, side)
    other_auth, _ = as_scope(oracle, other)
    spec = build_query_spec(request_for(scope), scope=scope, authorization=auth)
    compiled = compile_query(spec)
    # 在测试中直接绑定对方域，单独核验数据库层固定视图的效果。
    with closing(db(auth.database.role)) as connection, connection.cursor() as cursor:
        cursor.execute(compiled.statement, compiled.parameters | {"domain_id": other_auth.domain_id})
        rows = cursor.fetchall()
        assert rows == [(0, 0, 0), (1, 0, 0)]
        print(f"{auth.database.role} 对方域绑定结果 {rows}")


def test_repeat_refund_event_does_not_increase_u(db, oracle):
    auth, scope = as_scope(oracle, "a", REPEATED)
    with closing(db(auth.database.role)) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM dax_domain_a.refunds WHERE snapshot_id=%s AND order_id=%s",
            (REPEATED, "order_b_1"),
        )
        assert cursor.fetchone() == (2,)
    totals = execute_postgres(request_for(scope), scope=scope, authorization=auth, connect=lambda target: db(target.role))
    assert totals[0].refunded_orders == 1
    print("同单 2 笔退款事件，基期 U=1")
    match_oracle(totals, oracle, "a")


def test_postgres_half_open_windows_and_zero_denominator(db, oracle):
    auth, scope = as_scope(oracle, "a", windows=[
        {"start": "2026-09-01T00:00:00Z", "end": "2026-09-02T00:00:00Z"},
        {"start": "2026-09-02T00:00:00Z", "end": "2026-09-03T00:00:00Z"},
    ])
    baseline, current = execute_postgres(
        request_for(scope), scope=scope, authorization=auth, connect=lambda target: db(target.role),
    )
    assert (baseline.paid_orders, baseline.refunded_orders, baseline.candidate_rate) == (0, 0, None)
    assert (current.paid_orders, current.refunded_orders, current.candidate_rate) == (1, 1, Fraction(1))
    print("支付时刻恰等窗末排除、恰等窗首纳入；零分母候选率为空")


def test_postgres_rejects_role_mismatch_and_releases_connection(db, oracle):
    from psycopg2.extensions import TRANSACTION_STATUS_IDLE

    auth, scope = as_scope(oracle, "a")
    wrong_connection = db("dax_runtime_b")
    with pytest.raises(BoundaryError) as failure:
        execute_postgres(request_for(scope), scope=scope, authorization=auth, connect=lambda _: wrong_connection)
    assert failure.value.status_code == 403
    assert wrong_connection.status_after_exit == TRANSACTION_STATUS_IDLE
    assert wrong_connection.closed
    print("A 规格误借 B 连接被拒绝，事务回到 IDLE，连接关闭")


def test_postgres_rolls_back_database_error_and_releases_connection(db, oracle):
    from psycopg2.errors import InsufficientPrivilege
    from psycopg2.extensions import TRANSACTION_STATUS_IDLE

    auth, scope = as_scope(oracle, "a")
    misconfigured = replace(auth, database=replace(auth.database, view_schema="dax_domain_b"))
    connection = db(auth.database.role)
    with pytest.raises(InsufficientPrivilege) as failure:
        execute_postgres(request_for(scope), scope=scope, authorization=misconfigured, connect=lambda _: connection)
    assert failure.value.pgcode == "42501"
    assert connection.status_after_exit == TRANSACTION_STATUS_IDLE
    assert connection.closed
    print("A 登录访问误配置 B 模式返回 42501，事务回到 IDLE，连接关闭")


@pytest.mark.parametrize(("snapshot_id", "snapshot_hash", "reason"), [
    (STAGED, None, "数据库授权视图未返回 staged 快照"),
    (APPROVED, "f" * 64, "数据库授权视图的 approved 快照输入指纹不一致"),
])
def test_database_snapshot_must_match_authorized_scope(db, oracle, snapshot_id, snapshot_hash, reason):
    auth, scope = as_scope(oracle, "a", snapshot_id, snapshot_hash=snapshot_hash)
    with pytest.raises(BoundaryError) as failure:
        execute_postgres(request_for(scope), scope=scope, authorization=auth, connect=lambda target: db(target.role))
    assert failure.value.status_code == 403
    print(f"{reason}，拒绝生成候选结果")
