-- 在 app_state 的 g1_evidence_store.sql 之后由迁移管理员执行一次。
-- 导入身份默认无授权域。管理员单独授予 import_grants，并在仓库外配置登录凭据。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'app_state' THEN
        RAISE EXCEPTION '仅允许在 app_state 初始化知识目录';
    END IF;
END $$;

CREATE ROLE dax_knowledge_import LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
ALTER ROLE dax_knowledge_import SET search_path TO pg_catalog;
GRANT CONNECT ON DATABASE app_state TO dax_knowledge_import;
CREATE SCHEMA dax_knowledge;
REVOKE ALL ON SCHEMA dax_knowledge FROM PUBLIC;
GRANT USAGE ON SCHEMA dax_knowledge TO dax_knowledge_import, dax_evidence;

CREATE TABLE dax_knowledge.import_grants (
    role_name name NOT NULL,
    domain_id text NOT NULL,
    PRIMARY KEY (role_name, domain_id)
);

-- 文档指纹仅用于跨批次判重。原文和完整元数据按批次固化在清单中。
CREATE TABLE dax_knowledge.versions (
    domain_id text NOT NULL,
    document_id text NOT NULL,
    document_version text NOT NULL,
    content_hash bytea NOT NULL,
    PRIMARY KEY (domain_id, document_id, document_version)
);
CREATE TABLE dax_knowledge.snapshots (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    staged_hash text NOT NULL CHECK (staged_hash ~ '^[a-f0-9]{64}$'),
    documents jsonb NOT NULL CHECK (jsonb_array_length(documents) > 0),
    staged_by name NOT NULL DEFAULT session_user,
    staged_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    status text NOT NULL DEFAULT 'staged' CHECK (status IN ('staged', 'approved', 'quarantined')),
    snapshot_hash text CHECK (snapshot_hash ~ '^[a-f0-9]{64}$'),
    reviewed_by name,
    reviewed_at timestamptz,
    PRIMARY KEY (domain_id, snapshot_id),
    CHECK ((status = 'staged' AND num_nonnulls(snapshot_hash, reviewed_by, reviewed_at) = 0)
        OR (status <> 'staged' AND num_nonnulls(snapshot_hash, reviewed_by, reviewed_at) = 3))
);
REVOKE ALL ON ALL TABLES IN SCHEMA dax_knowledge FROM PUBLIC;

CREATE VIEW dax_knowledge.approved_snapshots WITH (security_barrier = true) AS
    SELECT domain_id, snapshot_id, staged_hash, snapshot_hash, documents
    FROM dax_knowledge.snapshots WHERE status = 'approved';
GRANT SELECT ON dax_knowledge.approved_snapshots TO dax_evidence;

-- 获取授权行共享锁，使导入与撤销授权有确定的提交顺序。
CREATE FUNCTION dax_knowledge.require_import(p_domain text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM 1 FROM dax_knowledge.import_grants
        WHERE role_name = session_user AND domain_id = p_domain FOR SHARE;
    IF NOT FOUND THEN
        RAISE insufficient_privilege;
    END IF;
END $$;

CREATE FUNCTION dax_knowledge.stage(p_domain text, p_id text, p_hash text, p_docs jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    doc jsonb;
    digest bytea;
BEGIN
    PERFORM dax_knowledge.require_import(p_domain);
    INSERT INTO dax_knowledge.snapshots (domain_id, snapshot_id, staged_hash, documents)
        VALUES (p_domain, p_id, p_hash, p_docs) ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        PERFORM 1 FROM dax_knowledge.snapshots
            WHERE domain_id = p_domain AND snapshot_id = p_id AND status = 'staged'
              AND staged_hash = p_hash AND documents = p_docs FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION '知识快照已审核或清单不一致';
        END IF;
        RETURN;
    END IF;
    FOR doc IN SELECT value FROM jsonb_array_elements(p_docs) ORDER BY value->>'document_id' LOOP
        IF doc->>'domain_id' IS DISTINCT FROM p_domain OR doc->>'status' IS DISTINCT FROM 'staged' THEN
            RAISE EXCEPTION '只接受同一域的待审文档';
        END IF;
        digest := sha256(convert_to(doc::text, 'UTF8'));
        INSERT INTO dax_knowledge.versions
            VALUES (p_domain, doc->>'document_id', doc->>'document_version', digest)
            ON CONFLICT DO NOTHING;
        IF NOT FOUND AND NOT EXISTS (
            SELECT 1 FROM dax_knowledge.versions WHERE domain_id = p_domain
              AND document_id = doc->>'document_id' AND document_version = doc->>'document_version'
              AND content_hash = digest
        ) THEN
            RAISE EXCEPTION '相同知识版本不能变更内容或元数据';
        END IF;
    END LOOP;
END $$;

-- 只返回本域、指定清单与指纹的待审内容。相同决定重试只返回已提交的指纹。
CREATE FUNCTION dax_knowledge.review_input(p_domain text, p_id text, p_hash text, p_status text)
RETURNS TABLE(documents jsonb, snapshot_hash text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM dax_knowledge.require_import(p_domain);
    RETURN QUERY SELECT CASE WHEN s.status = 'staged' THEN s.documents END, s.snapshot_hash
        FROM dax_knowledge.snapshots s
        WHERE s.domain_id = p_domain AND s.snapshot_id = p_id AND s.staged_hash = p_hash
          AND s.status IN ('staged', p_status) FOR UPDATE;
END $$;

CREATE FUNCTION dax_knowledge.review(p_domain text, p_id text, p_hash text, p_status text, p_final text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM dax_knowledge.require_import(p_domain);
    UPDATE dax_knowledge.snapshots
        SET status = p_status, snapshot_hash = p_final, reviewed_by = session_user,
            reviewed_at = statement_timestamp()
        WHERE domain_id = p_domain AND snapshot_id = p_id AND staged_hash = p_hash
          AND status = 'staged' AND p_status IN ('approved', 'quarantined');
    IF NOT FOUND THEN
        RAISE EXCEPTION '知识审批状态或指纹不一致';
    END IF;
END $$;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA dax_knowledge FROM PUBLIC;
GRANT EXECUTE ON FUNCTION dax_knowledge.stage(text, text, text, jsonb),
    dax_knowledge.review_input(text, text, text, text),
    dax_knowledge.review(text, text, text, text, text) TO dax_knowledge_import;
COMMIT;
