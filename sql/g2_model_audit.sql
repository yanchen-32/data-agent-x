-- 在 app_state 的 g1_http_runtime.sql 后执行。迟到用量不改写原始终态账本。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'app_state' THEN
        RAISE EXCEPTION '仅允许在 app_state 安装';
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS dax_state.late_model_results (
    call_id uuid PRIMARY KEY REFERENCES dax_state.call_records(call_id),
    received_at timestamptz NOT NULL,
    input_tokens bigint CHECK (input_tokens >= 0),
    output_tokens bigint CHECK (output_tokens >= 0),
    CHECK ((input_tokens IS NULL) = (output_tokens IS NULL))
);
REVOKE ALL ON dax_state.late_model_results FROM PUBLIC;
GRANT SELECT, INSERT ON dax_state.late_model_results TO dax_evidence;
COMMIT;
