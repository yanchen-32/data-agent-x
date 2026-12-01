-- 由管理员在专用业务数据库中执行一次，业务表须已初始化。
-- 密码由管理员在脚本之外配置。此脚本只设置对象权限和可见性。
BEGIN;

CREATE ROLE dax_business_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
CREATE ROLE dax_runtime_a
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
CREATE ROLE dax_runtime_b
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;

ALTER ROLE dax_runtime_a SET search_path TO pg_catalog;
ALTER ROLE dax_runtime_b SET search_path TO pg_catalog;
ALTER ROLE dax_runtime_a SET default_transaction_read_only TO on;
ALTER ROLE dax_runtime_b SET default_transaction_read_only TO on;

DO $$
BEGIN
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO dax_runtime_a, dax_runtime_b', current_database());
END
$$;

REVOKE ALL ON SCHEMA public, dax_raw, dax_normalized FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA dax_raw, dax_normalized FROM PUBLIC;

ALTER SCHEMA dax_raw OWNER TO dax_business_owner;
ALTER SCHEMA dax_normalized OWNER TO dax_business_owner;
ALTER TABLE dax_raw.snapshots OWNER TO dax_business_owner;
ALTER TABLE dax_raw.rows OWNER TO dax_business_owner;
ALTER TABLE dax_normalized.orders OWNER TO dax_business_owner;
ALTER TABLE dax_normalized.refunds OWNER TO dax_business_owner;
ALTER TABLE dax_normalized.products OWNER TO dax_business_owner;
ALTER TABLE dax_normalized.categories OWNER TO dax_business_owner;
ALTER TABLE dax_normalized.regions OWNER TO dax_business_owner;
ALTER TABLE dax_normalized.channels OWNER TO dax_business_owner;

CREATE SCHEMA dax_domain_a AUTHORIZATION dax_business_owner;
CREATE SCHEMA dax_domain_b AUTHORIZATION dax_business_owner;
SET LOCAL ROLE dax_business_owner;

DO $$
DECLARE
    domain record;
    relation record;
BEGIN
    FOR domain IN
        SELECT * FROM (VALUES
            ('dax_domain_a', 'domain_m02_a', 'dax_runtime_a'),
            ('dax_domain_b', 'domain_m02_b', 'dax_runtime_b')
        ) AS domains(schema_name, domain_id, runtime_role)
    LOOP
        EXECUTE format('REVOKE ALL ON SCHEMA %I FROM PUBLIC', domain.schema_name);
        EXECUTE format(
            'CREATE VIEW %I.snapshots WITH (security_barrier = true) AS
             SELECT domain_id, snapshot_id, input_sha256, rule_version,
                    as_of, payments_through, refunds_through
             FROM dax_raw.snapshots WHERE domain_id = %L AND status = ''approved''',
            domain.schema_name, domain.domain_id
        );

        -- 固定列清单避免后续新增底表字段自动暴露给运行时。
        FOR relation IN
            SELECT * FROM (VALUES
                ('orders', 'order_id, source_row_id, product_id, region_id, channel_id, paid_at, is_payment_valid'),
                ('refunds', 'refund_id, source_row_id, order_id, refund_at, status'),
                ('products', 'product_id, source_row_id, category_id'),
                ('categories', 'category_id, source_row_id, label'),
                ('regions', 'region_id, source_row_id, label'),
                ('channels', 'channel_id, source_row_id, label')
            ) AS relations(relation_name, columns)
        LOOP
            EXECUTE format(
                'CREATE VIEW %1$I.%2$I WITH (security_barrier = true) AS
                 SELECT domain_id, snapshot_id, %3$s
                 FROM dax_normalized.%2$I AS source
                 WHERE EXISTS (
                     SELECT 1 FROM %1$I.snapshots AS approved
                     WHERE (approved.domain_id, approved.snapshot_id)
                         = (source.domain_id, source.snapshot_id)
                 )',
                domain.schema_name, relation.relation_name, relation.columns
            );
        END LOOP;

        EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA %I FROM PUBLIC', domain.schema_name);
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', domain.schema_name, domain.runtime_role);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I', domain.schema_name, domain.runtime_role);
    END LOOP;
END
$$;

RESET ROLE;
COMMIT;
