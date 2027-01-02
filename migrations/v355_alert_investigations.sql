-- Owner-only case history. Neither notes nor evidence references enter the public alert.
BEGIN;
SET LOCAL lock_timeout = '3s';
CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_case_parent ON alerts (tenant_id, alert_id);
CREATE TABLE IF NOT EXISTS alert_investigations (
    tenant_id UUID NOT NULL,
    alert_id VARCHAR(50) NOT NULL,
    event_id UUID NOT NULL,
    revision INTEGER NOT NULL CHECK (revision BETWEEN 1 AND 4),
    actor_id TEXT NOT NULL CHECK (btrim(actor_id) <> ''),
    action TEXT NOT NULL,
    note TEXT NOT NULL CHECK (length(btrim(note)) BETWEEN 1 AND 1200),
    doc_id VARCHAR(50) NOT NULL,
    doc_version INTEGER NOT NULL CHECK (doc_version > 0),
    reference_digest TEXT NOT NULL CHECK (reference_digest ~ '^[0-9a-f]{64}$'),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, alert_id, revision),
    UNIQUE (tenant_id, alert_id, event_id),
    FOREIGN KEY (tenant_id, alert_id) REFERENCES alerts (tenant_id, alert_id),
    CHECK ((revision = 1 AND action = 'open') OR
           (revision = 2 AND action IN ('confirm','dismiss')) OR
           (revision = 3 AND action = 'appeal') OR
           (revision = 4 AND action IN ('uphold','reverse')))
);
ALTER TABLE alert_investigations ENABLE ROW LEVEL SECURITY;
ALTER TABLE alert_investigations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS investigation_owner ON alert_investigations;
CREATE POLICY investigation_owner ON alert_investigations
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant',true),'')
           AND current_setting('app.current_role',true) = 'owner')
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant',true),'')
           AND current_setting('app.current_role',true) = 'owner'
           AND actor_id = NULLIF(current_setting('app.current_user_id',true),''));
CREATE OR REPLACE FUNCTION alert_investigation_immutable() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    RAISE EXCEPTION 'alert_investigation_immutable' USING ERRCODE = '55000';
END; $$;
DROP TRIGGER IF EXISTS immutable_investigation ON alert_investigations;
CREATE TRIGGER immutable_investigation BEFORE UPDATE OR DELETE OR TRUNCATE
    ON alert_investigations FOR EACH STATEMENT EXECUTE FUNCTION alert_investigation_immutable();
COMMIT;
