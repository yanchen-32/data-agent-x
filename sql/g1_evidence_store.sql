-- 管理员在独立的 app_state 库执行一次，登录凭据由外部注入。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'app_state' THEN
        RAISE EXCEPTION '仅允许在 app_state 初始化证据表';
    END IF;
END $$;
CREATE ROLE dax_evidence LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
REVOKE ALL ON DATABASE app_state FROM PUBLIC;
GRANT CONNECT ON DATABASE app_state TO dax_evidence;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA dax_state;
REVOKE ALL ON SCHEMA dax_state FROM PUBLIC;
CREATE TABLE dax_state.evidence_scopes (
    task_id uuid PRIMARY KEY,
    principal_id text NOT NULL,
    auth_version integer NOT NULL CHECK (auth_version > 0),
    domain_id text NOT NULL,
    scope_id uuid NOT NULL,
    scope_version integer NOT NULL CHECK (scope_version > 0),
    scope_hash text NOT NULL CHECK (scope_hash ~ '^[a-f0-9]{64}$'),
    UNIQUE (task_id, domain_id, scope_id, scope_version, scope_hash)
);
CREATE TABLE dax_state.evidences (
    evidence_id uuid PRIMARY KEY,
    task_id uuid NOT NULL,
    domain_id text NOT NULL,
    scope_id uuid NOT NULL,
    scope_version integer NOT NULL,
    scope_hash text NOT NULL,
    document text NOT NULL,
    FOREIGN KEY (task_id, domain_id, scope_id, scope_version, scope_hash)
        REFERENCES dax_state.evidence_scopes(task_id, domain_id, scope_id, scope_version, scope_hash)
);
GRANT USAGE ON SCHEMA dax_state TO dax_evidence;
GRANT SELECT, INSERT ON dax_state.evidence_scopes, dax_state.evidences TO dax_evidence;
ALTER ROLE dax_evidence SET search_path TO pg_catalog;
COMMIT;
