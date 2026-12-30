"""用本机已有镜像运行隔离调查回归，参数原样传给 pytest。"""

import os
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

import psycopg2
from psycopg2 import sql

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "pgvector/pgvector@sha256:a97d77306ff47cc1d8add4d000cec2207da2e110746318df3137ce53c337ca30"
ADMIN = "dax_g1_admin"
BUSINESS = "dax_g1_probe_db"


def docker(*args, **kwargs):
    return subprocess.run(
        ["docker", *args],
        check=True,
        timeout=45,
        text=True,
        stdout=subprocess.PIPE,
        **kwargs,
    ).stdout.strip()


@contextmanager
def isolated_db(directory):
    # 容器只监听本机随机端口，不挂载仓库。凭据只在本次运行有效。
    roles = (ADMIN, "dax_runtime_a", "dax_runtime_b", "dax_evidence", "dax_knowledge_import")
    passwords = {r: secrets.token_hex(24) for r in roles}
    container = docker(
        "run",
        "--pull=never",
        "--rm",
        "-d",
        "-p",
        "127.0.0.1::5432",
        "-e",
        "POSTGRES_USER=" + ADMIN,
        "-e",
        "POSTGRES_DB=" + BUSINESS,
        "-e",
        "POSTGRES_PASSWORD",
        os.environ.get("DAX_TEST_POSTGRES_IMAGE", IMAGE),
        env={**os.environ, "POSTGRES_PASSWORD": passwords[ADMIN]},
    )
    try:
        host, port = docker("port", container, "5432/tcp").split(":")
        if host != "127.0.0.1" or not port.isdecimal():
            raise RuntimeError("测试库未绑定独立的本地端口")
        passfile = directory / "pgpass"
        passfile.touch(mode=0o600)
        passfile.write_text("".join(f"{host}:{port}:*:{r}:{p}\n" for r, p in passwords.items()))
        for key in tuple(os.environ):
            if key.startswith("PG") or key in (
                "DAX_AUTH_FILE",
                "DAX_T03_OUTPUT",
                "DAX_T05_OUTPUT",
                "DAX_T03_RECOVERY_OUTPUT",
                "DAX_EVIDENCE_SAMPLE",
                "DAX_REPORT_SAMPLE",
            ):
                del os.environ[key]
        os.environ.update(
            PGHOST=host,
            PGPORT=port,
            PGDATABASE=BUSINESS,
            PGUSER=ADMIN,
            PGPASSFILE=str(passfile),
        )
        for attempt in range(120):
            try:
                with closing(psycopg2.connect(connect_timeout=2)) as conn:
                    if conn.server_version < 160000:
                        raise RuntimeError("登记质量检查需要 PostgreSQL 16 或更高版本")
                    print(
                        "PostgreSQL",
                        conn.info.parameter_status("server_version"),
                        "psycopg2",
                        psycopg2.__version__,
                        flush=True,
                    )
                break
            except psycopg2.OperationalError:
                if attempt == 119:
                    raise
                time.sleep(0.25)
        yield passwords
    finally:
        docker("rm", "-f", "-v", container)


def python(*args, check=False):
    return subprocess.run([sys.executable, "-B", *args], cwd=ROOT, check=check)


def initialize(passwords):
    python("scripts/load_m02_business.py", check=True)
    with closing(psycopg2.connect()) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("CREATE DATABASE app_state")
            for path in (
                "sql/g1_domain_authorization.sql",
                "sql/g1_retire_legacy_probe.sql",
                "sql/g1_registered_quality.sql",
                "tests/fixtures/g1_04_cohort_totals.sql",
            ):
                cur.execute((ROOT / path).read_text())
    with closing(psycopg2.connect(dbname="app_state")) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            for path in (
                "g1_evidence_store.sql",
                "g1_task_events.sql",
                "g1_http_runtime.sql",
                "g2_model_audit.sql",
                "g3_knowledge.sql",
            ):
                cur.execute((ROOT / "sql" / path).read_text())
            # 仅为隔离测试授予两个合成域的导入权限。生产迁移不附带域授权。
            cur.execute(
                """INSERT INTO dax_knowledge.import_grants (role_name, domain_id)
                   VALUES ('dax_knowledge_import', 'domain_m02_a'),
                          ('dax_knowledge_import', 'domain_m02_b')"""
            )
            for role, password in passwords.items():
                if role != ADMIN:
                    cur.execute(
                        sql.SQL("ALTER ROLE {} PASSWORD %s").format(sql.Identifier(role)),
                        (password,),
                    )


def main():
    os.environ.update(
        PYTHONPATH="src:tests:.",
        DAX_G104_TEST="1",
        DAX_G104_R0_TEST="1",
        DAX_G106_TEST="1",
        DAX_G107_TEST="1",
        DAX_G108_TEST="1",
        DAX_G303_TEST="1",
    )
    with (
        tempfile.TemporaryDirectory(prefix="dax-g2-pg-") as tmp,
        isolated_db(Path(tmp)) as passwords,
    ):
        initialize(passwords)
        status = python(
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            *sys.argv[1:],
        )
        python("scripts/load_m02_business.py", "--verify-only", check=True)
        return status.returncode


if __name__ == "__main__":
    raise SystemExit(main())
