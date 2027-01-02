-- Restricted import by the document authority. Inventory can read a match but
-- has no API to create, change or attest an artifact. Never dereference a URL.
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE TABLE IF NOT EXISTS inventory_lab_artifacts (
    tenant_id uuid NOT NULL,
    doc_id varchar(50) NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    item_id varchar(50) NOT NULL,
    batch_id varchar(50) NOT NULL,
    storage_ref text NOT NULL CHECK (btrim(storage_ref) <> ''),
    document_bytes bytea NOT NULL CHECK (octet_length(document_bytes) BETWEEN 1 AND 16777216),
    content_sha256 text GENERATED ALWAYS AS (encode(sha256(document_bytes),'hex')) STORED,
    assay jsonb NOT NULL CHECK (jsonb_typeof(assay)='object' AND assay->>'doc_id' IS NOT DISTINCT FROM doc_id
        AND assay->>'version' IS NOT DISTINCT FROM version::text),
    attested_by text NOT NULL CHECK (btrim(attested_by) <> ''),
    attested_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id,doc_id,version)
);
-- One tenant cannot submit another copy of the same proof against a new lot.
CREATE UNIQUE INDEX IF NOT EXISTS uq_lab_artifact_content
    ON inventory_lab_artifacts (tenant_id, content_sha256) WHERE revoked_at IS NULL;
SELECT _sahool_apply_tenant_rls('inventory_lab_artifacts');
ALTER TABLE inventory_lab_artifacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE inventory_lab_artifacts FORCE ROW LEVEL SECURITY;
ALTER POLICY tenant_isolation ON inventory_lab_artifacts
    USING (tenant_id::text=public.sahool_effective_tenant_id())
    WITH CHECK (tenant_id::text=public.sahool_effective_tenant_id());

-- Keep FOR SHARE available during a stock movement even in installations with
-- broad default application grants. Only the relation owner can import proof.
CREATE OR REPLACE FUNCTION inventory_lab_import_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    IF current_user::regrole::oid <> (SELECT relowner FROM pg_class WHERE oid=TG_RELID) THEN
        RAISE EXCEPTION 'inventory_lab_import_forbidden' USING ERRCODE='42501';
    END IF;
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS inventory_lab_owner_write ON inventory_lab_artifacts;
CREATE TRIGGER inventory_lab_owner_write BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE
    ON inventory_lab_artifacts FOR EACH STATEMENT EXECUTE FUNCTION inventory_lab_import_guard();

-- Once a report used verified bytes, subsequent reports retain the preceding
-- evidence and cannot switch the batch back to reference-only review.
CREATE OR REPLACE FUNCTION inventory_lab_binding_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    IF OLD.lab_reports @? '$[*].evidence.content_sha256'
       AND NEW.lab_reports IS DISTINCT FROM OLD.lab_reports AND (
           jsonb_array_length(NEW.lab_reports) <> jsonb_array_length(OLD.lab_reports) + 1
           OR (NEW.lab_reports - (-1)) IS DISTINCT FROM OLD.lab_reports
           OR (NEW.lab_reports->-1->'evidence'->>'content_sha256' ~ '^[0-9a-f]{64}$') IS NOT TRUE
       ) THEN
        RAISE EXCEPTION 'inventory_lab_binding_required' USING ERRCODE='55000';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS inventory_lab_binding ON inventory_batches;
CREATE TRIGGER inventory_lab_binding BEFORE UPDATE OF lab_reports ON inventory_batches
    FOR EACH ROW EXECUTE FUNCTION inventory_lab_binding_guard();
COMMIT;
