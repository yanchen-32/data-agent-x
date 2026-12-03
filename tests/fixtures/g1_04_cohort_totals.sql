-- 仅用于已装载 G1-01 并完成域授权的独立临时验收库。
BEGIN;
DO $$
DECLARE
    test_snapshot text;
    relation_name text;
BEGIN
    IF current_database() <> 'dax_g1_probe_db' THEN
        RAISE EXCEPTION 'G1-04 合成对照只能在专用临时验收库装载';
    END IF;
    IF (SELECT count(*) FROM dax_raw.snapshots
        WHERE snapshot_id = 'snapshot_m02_pair_v1' AND status = 'staged'
          AND domain_id IN ('domain_m02_a', 'domain_m02_b')) <> 2 THEN
        RAISE EXCEPTION '缺少两份 G1-01 冻结 staged 快照';
    END IF;

    FOREACH test_snapshot IN ARRAY ARRAY['g1-02-domain-probe', 'g1-04-repeat-refund']
    LOOP
        -- 新 ID 对应独立的合成对照。input_sha256 沿用源冻结输入以绑定来源。
        INSERT INTO dax_raw.snapshots
        SELECT (jsonb_populate_record(
            NULL::dax_raw.snapshots,
            to_jsonb(source) || jsonb_build_object(
                'snapshot_id', test_snapshot, 'status', 'approved',
                'case_id', 'G1-04-SYNTHETIC-CONTROL', 'fixture_path', 'synthetic:' || test_snapshot,
                'context', context || jsonb_build_object('snapshot_id', test_snapshot)
            )
        )).*
        FROM dax_raw.snapshots AS source
        WHERE snapshot_id = 'snapshot_m02_pair_v1' AND status = 'staged'
          AND domain_id IN ('domain_m02_a', 'domain_m02_b');

        FOREACH relation_name IN ARRAY ARRAY['orders', 'refunds', 'products', 'categories', 'regions', 'channels']
        LOOP
            EXECUTE format(
                'INSERT INTO dax_normalized.%1$I
                 SELECT (jsonb_populate_record(NULL::dax_normalized.%1$I,
                         to_jsonb(source) || jsonb_build_object(''snapshot_id'', $1))).*
                 FROM dax_normalized.%1$I AS source
                 WHERE snapshot_id = ''snapshot_m02_pair_v1'' AND domain_id IN (''domain_m02_a'', ''domain_m02_b'')',
                relation_name
            ) USING test_snapshot;
        END LOOP;
    END LOOP;
END
$$;
INSERT INTO dax_normalized.refunds (
    domain_id, snapshot_id, refund_id, source_row_id, order_id, refund_at, status
) VALUES
    ('domain_m02_a', 'g1-04-repeat-refund', 'repeat-valid', 'probe-valid',
     'order_b_1', '2026-09-09T00:00:00Z', 'success'),
    ('domain_m02_a', 'g1-04-repeat-refund', 'probe-failed', 'probe-failed',
     'order_c_1', '2026-09-10T00:00:00Z', 'failed'),
    ('domain_m02_a', 'g1-04-repeat-refund', 'probe-late', 'probe-late',
     'order_c_2', '2026-09-17T00:00:00.000001Z', 'success');
COMMIT;
