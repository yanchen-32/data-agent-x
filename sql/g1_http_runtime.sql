-- 在 g1_task_events.sql 之后执行。历史任务仍要求真实 Scope，运行时可先受理再冻结。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'app_state' THEN
        RAISE EXCEPTION '仅允许在 app_state 安装';
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS dax_state.investigations (
    task_id uuid PRIMARY KEY,
    principal_id text NOT NULL,
    domain_id text NOT NULL,
    auth_version integer NOT NULL,
    accepted_at timestamptz NOT NULL,
    config_hash text NOT NULL CHECK (config_hash ~ '^[a-f0-9]{64}$'),
    config jsonb NOT NULL,
    request_hash text NOT NULL
);
ALTER TABLE dax_state.task_events ADD COLUMN IF NOT EXISTS runtime jsonb;
ALTER TABLE dax_state.task_events
    ADD COLUMN IF NOT EXISTS bound_task uuid GENERATED ALWAYS AS
        (CASE WHEN runtime IS NULL OR frozen_scope IS NOT NULL THEN task_id END) STORED
        REFERENCES dax_state.evidence_scopes(task_id),
    ADD COLUMN IF NOT EXISTS managed_task uuid GENERATED ALWAYS AS
        (CASE WHEN runtime IS NOT NULL THEN task_id END) STORED
        REFERENCES dax_state.investigations(task_id);
ALTER TABLE dax_state.task_events
    DROP CONSTRAINT IF EXISTS task_events_task_id_fkey,
    DROP CONSTRAINT IF EXISTS task_events_check,
    DROP CONSTRAINT IF EXISTS event_shape;
ALTER TABLE dax_state.task_events ADD CONSTRAINT event_shape CHECK (
    (state_version=0 AND status='validating' AND phase='queued' AND body IS NULL AND reason_code IS NULL)
    OR (runtime IS NULL AND (
        (state_version=1 AND status='running' AND phase='executing' AND body IS NULL AND reason_code IS NULL)
        OR (state_version=2 AND phase='terminal' AND jsonb_typeof(body)='object' AND body IS NOT NULL
            AND ((status='completed' AND reason_code IS NULL)
              OR (status='insufficient_evidence' AND reason_code IS NOT NULL AND reason_code<>'')))))
    OR (runtime IS NOT NULL AND state_version>0 AND (
        (phase='terminal' AND status IN ('completed','insufficient_evidence','cancelled','failed','budget_exceeded')
            AND body IS NOT NULL AND report_id IS NOT NULL AND report_version=1
            AND (status='completed')=(reason_code IS NULL))
        OR (status IN ('validating','needs_clarification','running') AND body IS NULL
            AND phase IN ('executing','awaiting_user','pending_requeue','cancelling'))))
);
CREATE INDEX IF NOT EXISTS managed_event_order ON dax_state.task_events(managed_task,state_version DESC)
    WHERE managed_task IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS one_terminal_per_task ON dax_state.task_events(task_id) WHERE phase='terminal';
CREATE TABLE IF NOT EXISTS dax_state.request_keys (
    principal_id text NOT NULL, operation text NOT NULL, key_hash text NOT NULL,
    request_hash text NOT NULL, task_id uuid NOT NULL REFERENCES dax_state.investigations,
    accepted_at timestamptz NOT NULL,
    PRIMARY KEY(principal_id,operation,key_hash,accepted_at)
);
-- 预留与派发保存在每版事件，唯一终态同时结清并固化实际发送的记录。
CREATE TABLE IF NOT EXISTS dax_state.call_records (
    task_id uuid NOT NULL REFERENCES dax_state.investigations,
    call_id uuid PRIMARY KEY,
    logical_operation_id uuid NOT NULL,
    attempt integer NOT NULL CHECK (attempt > 0),
    scope_version integer NOT NULL,
    record jsonb NOT NULL,
    UNIQUE (task_id,logical_operation_id,attempt)
);
REVOKE ALL ON dax_state.investigations,dax_state.request_keys,dax_state.call_records FROM PUBLIC;
GRANT SELECT, INSERT ON dax_state.investigations,dax_state.request_keys,dax_state.call_records TO dax_evidence;
COMMIT;
