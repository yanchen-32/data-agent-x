-- 在专用业务数据库完成域授权配置后，由管理员执行。
-- 旧基础只读探针只在独立临时 PostgreSQL 实例中复现。
BEGIN;

DO $$
BEGIN
    IF to_regclass('dax_domain_a.orders') IS NULL
        OR to_regclass('dax_domain_b.orders') IS NULL THEN
        RAISE EXCEPTION '请先在目标业务数据库完成 G1-02 域授权初始化';
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dax_g1_reader') THEN
        ALTER ROLE dax_g1_reader NOLOGIN PASSWORD NULL;
    ELSE
        -- 在从未运行旧探针的实例明确保留禁用状态。
        CREATE ROLE dax_g1_reader NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOINHERIT NOREPLICATION NOBYPASSRLS;
    END IF;

    EXECUTE format('REVOKE ALL ON DATABASE %I FROM dax_g1_reader', current_database());
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'dax_g1_probe') THEN
        REVOKE ALL ON SCHEMA dax_g1_probe FROM PUBLIC, dax_g1_reader, dax_runtime_a, dax_runtime_b;
    END IF;
END
$$;

REVOKE dax_g1_reader FROM dax_runtime_a, dax_runtime_b;
REVOKE dax_runtime_a, dax_runtime_b, dax_business_owner FROM dax_g1_reader;
REVOKE ALL ON SCHEMA dax_raw, dax_normalized FROM dax_g1_reader;
REVOKE ALL ON ALL TABLES IN SCHEMA dax_raw, dax_normalized FROM dax_g1_reader;
COMMIT;

-- 提交禁用登录后再结束旧连接，防止连接池重连。
-- 即使旧连接仍持有视图锁，也先结束连接再删除视图。
BEGIN;
DO $$
DECLARE
    legacy_pid integer;
BEGIN
    FOR legacy_pid IN
        SELECT pid FROM pg_stat_activity
        WHERE datname = current_database() AND usename = 'dax_g1_reader'
    LOOP
        IF NOT pg_terminate_backend(legacy_pid, 5000) AND EXISTS (
            SELECT 1 FROM pg_stat_activity WHERE pid = legacy_pid
        ) THEN
            RAISE EXCEPTION '未能结束旧验收会话 %', legacy_pid;
        END IF;
    END LOOP;
END
$$;
DROP VIEW IF EXISTS dax_g1_probe.orders RESTRICT;
COMMIT;
