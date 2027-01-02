-- Short recordings belong to their original scouting incident. They must
-- never satisfy the photo, diagnosis, training or treatment contracts.
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE TABLE IF NOT EXISTS scout_incident_media (
    tenant_id uuid NOT NULL,
    field_id text NOT NULL,
    pin_id text NOT NULL,
    evidence_id uuid NOT NULL DEFAULT gen_random_uuid(),
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    mime_type text NOT NULL CHECK (mime_type IN ('audio/wav','video/mp4')),
    size_bytes integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 8388608),
    uploaded_by text NOT NULL CHECK (btrim(uploaded_by) <> ''),
    uploaded_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (tenant_id, evidence_id),
    UNIQUE (tenant_id, content_sha256),
    FOREIGN KEY (tenant_id,field_id,pin_id) REFERENCES scouting_pins (tenant_id,field_id,pin_id)
);
ALTER TABLE scout_incident_media ENABLE ROW LEVEL SECURITY;
ALTER TABLE scout_incident_media FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS scout_incident_media_tenant ON scout_incident_media;
CREATE POLICY scout_incident_media_tenant ON scout_incident_media
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant',true),''))
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant',true),''));
DROP TRIGGER IF EXISTS scout_incident_media_immutable ON scout_incident_media;
CREATE TRIGGER scout_incident_media_immutable BEFORE UPDATE OR DELETE ON scout_incident_media
    FOR EACH ROW EXECUTE FUNCTION reject_scout_photo_evidence_mutation();
DO $$ BEGIN
    IF to_regrole('sahool_ingest') IS NOT NULL THEN
        GRANT SELECT, INSERT ON scout_incident_media TO sahool_ingest;
        REVOKE UPDATE, DELETE, TRUNCATE ON scout_incident_media FROM sahool_ingest;
    END IF;
END $$;
COMMIT;
