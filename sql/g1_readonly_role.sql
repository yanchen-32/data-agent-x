-- 用角色管理员在已完成 G1-01 装载的业务数据库中执行。
-- 此验收视图覆盖两域的 staged 订单，后续生产授权使用独立的域视图。
BEGIN;

CREATE ROLE dax_g1_reader
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;

ALTER ROLE dax_g1_reader SET search_path TO pg_catalog;
ALTER ROLE dax_g1_reader SET default_transaction_read_only TO on;

CREATE SCHEMA dax_g1_probe;
REVOKE ALL ON SCHEMA dax_g1_probe FROM PUBLIC;

CREATE VIEW dax_g1_probe.orders AS
SELECT domain_id, snapshot_id, order_id, source_row_id, product_id, region_id,
       channel_id, paid_at, is_payment_valid
FROM dax_normalized.orders;

REVOKE ALL ON dax_g1_probe.orders FROM PUBLIC;
GRANT USAGE ON SCHEMA dax_g1_probe TO dax_g1_reader;
GRANT SELECT ON dax_g1_probe.orders TO dax_g1_reader;

COMMIT;
