-- 在 G1-02 域授权初始化之后，由管理员安装。时间验证使用 PostgreSQL 16。
BEGIN;
SET LOCAL ROLE dax_business_owner;
SET LOCAL search_path TO pg_catalog;

CREATE OR REPLACE VIEW dax_raw.quality_input AS
SELECT domain_id, snapshot_id, relation_name, source_position,
       payload ->> 'source_row_id' AS source_row_id,
       payload ->> 'order_id' AS order_id,
       payload ->> 'product_id' AS product_id,
       CASE relation_name
           WHEN 'orders' THEN payload ->> 'order_id'
           WHEN 'refunds' THEN payload ->> 'refund_id'
           WHEN 'products' THEN payload ->> 'product_id'
           WHEN 'categories' THEN payload ->> 'category_id'
           WHEN 'regions' THEN payload ->> 'region_id'
           WHEN 'channels' THEN payload ->> 'channel_id'
       END AS business_id,
       (payload ->> 'domain_id', payload ->> 'snapshot_id')
           IS NOT DISTINCT FROM (domain_id, snapshot_id) AS scope_matches,
       CASE WHEN instant ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]{1,6})?(Z|[+-][0-9]{2}:[0-5][0-9])$'
                 AND right(instant, 6) <> '-00:00'
                 AND pg_input_is_valid(instant, 'timestamp with time zone')
            THEN instant::timestamptz END AS event_at,
       jsonb_typeof(payload -> 'is_payment_valid') = 'boolean' AS valid_payment_flag,
       payload ->> 'status' AS refund_status,
       payload -> 'is_payment_valid' AS payment_flag,
       payload ->> 'region_id' AS region_id,
       payload ->> 'channel_id' AS channel_id,
       CASE relation_name WHEN 'products' THEN payload -> 'category_id'
            ELSE payload -> 'label' END AS dimension_value
FROM dax_raw.rows
CROSS JOIN LATERAL (VALUES (CASE relation_name
    WHEN 'orders' THEN payload ->> 'paid_at'
    WHEN 'refunds' THEN payload ->> 'refund_at'
END)) AS timestamps(instant);

CREATE OR REPLACE VIEW dax_raw.normalized_dimension_facts AS
SELECT domain_id, snapshot_id, 'products'::text AS relation_name,
       product_id AS business_id, source_row_id, to_jsonb(category_id) AS dimension_value
FROM dax_normalized.products
UNION ALL
SELECT domain_id, snapshot_id, 'categories', category_id, source_row_id, to_jsonb(label)
FROM dax_normalized.categories
UNION ALL
SELECT domain_id, snapshot_id, 'regions', region_id, source_row_id, to_jsonb(label)
FROM dax_normalized.regions
UNION ALL
SELECT domain_id, snapshot_id, 'channels', channel_id, source_row_id, to_jsonb(label)
FROM dax_normalized.channels;

CREATE OR REPLACE VIEW dax_raw.quality_issues AS
WITH failures AS (
    SELECT r.domain_id, r.snapshot_id, defect.code, r.relation_name, r.business_id,
           CASE WHEN r.relation_name = 'refunds' THEN r.order_id END AS related_order_id,
           jsonb_build_array(jsonb_build_array(r.relation_name, r.source_position, r.source_row_id)) ||
           CASE WHEN defect.code = 'REFUND_BEFORE_PAYMENT' THEN coalesce((
               SELECT jsonb_agg(jsonb_build_array('orders', o.source_position, o.source_row_id)
                                ORDER BY o.source_position)
               FROM dax_raw.quality_input AS o
               WHERE o.relation_name = 'orders' AND o.scope_matches
                 AND (o.domain_id, o.snapshot_id, o.business_id) = (r.domain_id, r.snapshot_id, r.order_id)
                 AND r.event_at < o.event_at
           ), '[]'::jsonb) ELSE '[]'::jsonb END AS sources
    FROM dax_raw.quality_input AS r
    CROSS JOIN LATERAL (VALUES
        ('SCOPE_MISMATCH', NOT r.scope_matches),
        ('MISSING_SOURCE_ID', nullif(btrim(r.source_row_id), '') IS NULL),
        ('MISSING_BUSINESS_KEY', nullif(btrim(r.business_id), '') IS NULL),
        ('INVALID_PAID_AT', r.relation_name = 'orders' AND r.event_at IS NULL),
        ('INVALID_PAYMENT_FLAG', r.relation_name = 'orders' AND r.valid_payment_flag IS NOT TRUE),
        ('INVALID_REFUND_AT', r.relation_name = 'refunds' AND r.event_at IS NULL),
        ('MISSING_REFUND_STATUS', r.relation_name = 'refunds' AND nullif(btrim(r.refund_status), '') IS NULL),
        ('INVALID_DIMENSION_VALUE', r.relation_name IN ('products', 'categories', 'regions', 'channels')
            AND r.dimension_value IS NOT NULL AND r.dimension_value <> 'null'::jsonb
            AND (jsonb_typeof(r.dimension_value) <> 'string' OR btrim(r.dimension_value #>> '{}') = '')),
        ('DIMENSION_FACT_MISMATCH', r.relation_name IN ('products', 'categories', 'regions', 'channels')
            AND r.scope_matches AND NOT EXISTS (
                SELECT 1 FROM dax_raw.normalized_dimension_facts AS n
                WHERE (n.domain_id, n.snapshot_id, n.relation_name, n.business_id, n.source_row_id) =
                      (r.domain_id, r.snapshot_id, r.relation_name, r.business_id, r.source_row_id)
                  AND n.dimension_value IS NOT DISTINCT FROM nullif(r.dimension_value, 'null'::jsonb)
        )),
        ('MISSING_PRODUCT_JOIN', r.relation_name = 'orders' AND NOT EXISTS (
            SELECT 1 FROM dax_raw.quality_input AS p
            WHERE p.relation_name = 'products' AND p.scope_matches
              AND (p.domain_id, p.snapshot_id, p.business_id) = (r.domain_id, r.snapshot_id, r.product_id)
        )),
        ('ORPHAN_REFUND', r.relation_name = 'refunds' AND NOT EXISTS (
            SELECT 1 FROM dax_raw.quality_input AS o
            WHERE o.relation_name = 'orders' AND o.scope_matches
              AND (o.domain_id, o.snapshot_id, o.business_id) = (r.domain_id, r.snapshot_id, r.order_id)
        )),
        ('REFUND_BEFORE_PAYMENT', r.relation_name = 'refunds' AND EXISTS (
            SELECT 1 FROM dax_raw.quality_input AS o
            WHERE o.relation_name = 'orders' AND o.scope_matches
              AND (o.domain_id, o.snapshot_id, o.business_id) = (r.domain_id, r.snapshot_id, r.order_id)
              AND r.event_at < o.event_at
        ))
    ) AS defect(code, present)
    WHERE defect.present
), duplicates AS (
    SELECT domain_id, snapshot_id,
           CASE relation_name WHEN 'orders' THEN 'DUPLICATE_ORDER_KEY'
                WHEN 'refunds' THEN 'DUPLICATE_REFUND_KEY' ELSE 'DUPLICATE_DIMENSION_KEY' END AS code,
           relation_name, business_id, NULL::text AS related_order_id,
           jsonb_agg(jsonb_build_array(relation_name, source_position, source_row_id)
                     ORDER BY source_position) AS sources
    FROM dax_raw.quality_input
    WHERE scope_matches AND nullif(btrim(business_id), '') IS NOT NULL
    GROUP BY domain_id, snapshot_id, relation_name, business_id
    HAVING count(*) > 1
)
SELECT domain_id, snapshot_id, code, relation_name, business_id, related_order_id, sources
FROM duplicates
UNION ALL
SELECT domain_id, snapshot_id, code, relation_name, business_id, related_order_id, sources
FROM failures;

-- 原始层须存在，各关系须覆盖同样行数，指标事实另逐行核对。缺失时拒绝放行。
CREATE OR REPLACE VIEW dax_raw.quality_coverage AS
WITH counts AS (
    SELECT domain_id, snapshot_id, relation_name, count(*) AS raw_count, 0::bigint AS norm_count
    FROM dax_raw.rows GROUP BY domain_id, snapshot_id, relation_name
    UNION ALL
    SELECT domain_id, snapshot_id, 'orders', 0, count(*) FROM dax_normalized.orders GROUP BY domain_id, snapshot_id
    UNION ALL
    SELECT domain_id, snapshot_id, 'refunds', 0, count(*) FROM dax_normalized.refunds GROUP BY domain_id, snapshot_id
    UNION ALL
    SELECT domain_id, snapshot_id, 'products', 0, count(*) FROM dax_normalized.products GROUP BY domain_id, snapshot_id
    UNION ALL
    SELECT domain_id, snapshot_id, 'categories', 0, count(*) FROM dax_normalized.categories GROUP BY domain_id, snapshot_id
    UNION ALL
    SELECT domain_id, snapshot_id, 'regions', 0, count(*) FROM dax_normalized.regions GROUP BY domain_id, snapshot_id
    UNION ALL
    SELECT domain_id, snapshot_id, 'channels', 0, count(*) FROM dax_normalized.channels GROUP BY domain_id, snapshot_id
), coverage AS (
    SELECT domain_id, snapshot_id, sum(raw_count) AS raw_count, sum(norm_count) AS norm_count
    FROM counts GROUP BY domain_id, snapshot_id, relation_name
)
SELECT c.domain_id, c.snapshot_id,
       sum(c.raw_count) > 0 AND bool_and(c.raw_count = c.norm_count)
       AND NOT EXISTS (
           SELECT 1 FROM dax_normalized.orders AS n
           WHERE (n.domain_id, n.snapshot_id) = (c.domain_id, c.snapshot_id)
             AND NOT EXISTS (
                 SELECT 1 FROM dax_raw.quality_input AS r
                 WHERE r.relation_name = 'orders' AND
                   (r.domain_id, r.snapshot_id, r.business_id, r.source_row_id, r.event_at,
                    r.payment_flag, r.product_id, r.region_id, r.channel_id) =
                   (n.domain_id, n.snapshot_id, n.order_id, n.source_row_id, n.paid_at,
                    to_jsonb(n.is_payment_valid), n.product_id, n.region_id, n.channel_id)
             )
       ) AND NOT EXISTS (
           SELECT 1 FROM dax_normalized.refunds AS n
           WHERE (n.domain_id, n.snapshot_id) = (c.domain_id, c.snapshot_id)
             AND NOT EXISTS (
                 SELECT 1 FROM dax_raw.quality_input AS r
                 WHERE r.relation_name = 'refunds' AND
                   (r.domain_id, r.snapshot_id, r.business_id, r.source_row_id, r.order_id, r.event_at, r.refund_status) =
                   (n.domain_id, n.snapshot_id, n.refund_id, n.source_row_id, n.order_id, n.refund_at, n.status)
             )
       ) AS complete
FROM coverage AS c GROUP BY c.domain_id, c.snapshot_id;

REVOKE ALL ON dax_raw.quality_input, dax_raw.quality_issues, dax_raw.quality_coverage,
    dax_raw.normalized_dimension_facts FROM PUBLIC;

DO $$
DECLARE
    access record;
BEGIN
    FOR access IN SELECT * FROM (VALUES
        ('dax_domain_a', 'dax_runtime_a'), ('dax_domain_b', 'dax_runtime_b')
    ) AS targets(schema_name, runtime_role)
    LOOP
        EXECUTE format(
            'CREATE OR REPLACE VIEW %1$I.registered_quality_summary WITH (security_barrier = true) AS
             SELECT s.domain_id, s.snapshot_id, s.input_sha256, s.rule_version,
                    coalesce(c.complete, false) AS complete,
                    coalesce(q.issues, ''[]''::jsonb) AS issues,
                    ''dd02-r0-v2''::text AS profile_version
             FROM %1$I.snapshots AS s
             LEFT JOIN dax_raw.quality_coverage AS c USING (domain_id, snapshot_id)
             LEFT JOIN LATERAL (
                 SELECT jsonb_agg(jsonb_build_object(''code'', q.code, ''relation'', q.relation_name,
                                  ''business_id'', q.business_id, ''order_id'', q.related_order_id, ''sources'', q.sources)
                                  ORDER BY q.code, q.relation_name, q.business_id, q.sources) AS issues
                 FROM dax_raw.quality_issues AS q
                 WHERE (q.domain_id, q.snapshot_id) = (s.domain_id, s.snapshot_id)
             ) AS q ON true', access.schema_name);
        EXECUTE format('REVOKE ALL ON %I.registered_quality_summary FROM PUBLIC', access.schema_name);
        EXECUTE format('GRANT SELECT ON %I.registered_quality_summary TO %I', access.schema_name, access.runtime_role);
    END LOOP;
END
$$;

COMMIT;
