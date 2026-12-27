-- 在 app_state 已初始化证据表后执行一次。已冻结口径的最小状态路径。
BEGIN;
CREATE TABLE dax_state.task_events (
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
REVOKE ALL ON dax_state.task_events FROM PUBLIC;
GRANT SELECT, INSERT ON dax_state.task_events TO dax_evidence;
COMMIT;
