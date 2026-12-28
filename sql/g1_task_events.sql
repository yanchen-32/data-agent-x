-- 在 app_state 已初始化证据表后执行一次。已冻结口径的最小状态路径。
BEGIN;
CREATE TABLE IF NOT EXISTS dax_state.task_events (
    task_id uuid NOT NULL REFERENCES dax_state.evidence_scopes(task_id),
    state_version integer NOT NULL,
    previous_version integer GENERATED ALWAYS AS (NULLIF(state_version - 1, -1)) STORED,
    status text NOT NULL,
    phase text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    reason_code text,
    body jsonb,
    PRIMARY KEY (task_id, state_version),
    FOREIGN KEY (task_id, previous_version) REFERENCES dax_state.task_events(task_id, state_version),
    CHECK (
        (state_version = 0 AND status = 'validating' AND phase = 'queued' AND body IS NULL AND reason_code IS NULL)
        OR (state_version = 1 AND status = 'running' AND phase = 'executing' AND body IS NULL AND reason_code IS NULL)
        OR (state_version = 2 AND phase = 'terminal' AND body IS NOT NULL AND jsonb_typeof(body) = 'object'
            AND ((status = 'completed' AND reason_code IS NULL)
                 OR (status = 'insufficient_evidence' AND reason_code IS NOT NULL AND reason_code <> '')))
    )
);
-- 可在 G1-07b 的表上重放。旧事件没有可信快照时保持空值。
ALTER TABLE dax_state.task_events
    ADD COLUMN IF NOT EXISTS frozen_scope jsonb,
    ADD COLUMN IF NOT EXISTS snapshot_rule_version text,
    ADD COLUMN IF NOT EXISTS report_id uuid,
    ADD COLUMN IF NOT EXISTS report_version integer;
CREATE UNIQUE INDEX IF NOT EXISTS task_events_report_id ON dax_state.task_events(report_id)
    WHERE report_id IS NOT NULL;
REVOKE ALL ON dax_state.task_events FROM PUBLIC;
GRANT SELECT, INSERT ON dax_state.task_events TO dax_evidence;
COMMIT;
