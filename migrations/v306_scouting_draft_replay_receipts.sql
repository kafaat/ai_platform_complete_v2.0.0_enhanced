-- A requester can check the binding of an immutable draft without reading its review receipt.
BEGIN;
SET LOCAL lock_timeout = '15s';

CREATE TABLE IF NOT EXISTS scouting_draft_replay_receipts (
    tenant_id uuid NOT NULL,
    approval_id text NOT NULL,
    requested_by text NOT NULL,
    input_hash text NOT NULL,
    field_id text NOT NULL,
    anomaly_ref text NOT NULL,
    anomaly_version bigint NOT NULL,
    PRIMARY KEY (tenant_id, approval_id),
    FOREIGN KEY (tenant_id, approval_id) REFERENCES scouting_task_drafts (tenant_id, approval_id)
);

-- The migrator owns both tables. These ALTERs lock them until commit, and restore
-- FORCE before any session can see the backfill. Application roles never bypass RLS.
ALTER TABLE scouting_task_drafts NO FORCE ROW LEVEL SECURITY;
ALTER TABLE scouting_draft_replay_receipts NO FORCE ROW LEVEL SECURITY;
INSERT INTO scouting_draft_replay_receipts (
    tenant_id, approval_id, requested_by, input_hash, field_id, anomaly_ref, anomaly_version
)
    SELECT tenant_id, approval_id, requested_by, input_hash, field_id, anomaly_ref, anomaly_version
    FROM scouting_task_drafts
    ON CONFLICT (tenant_id, approval_id) DO NOTHING;
ALTER TABLE scouting_task_drafts FORCE ROW LEVEL SECURITY;

ALTER TABLE scouting_draft_replay_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE scouting_draft_replay_receipts FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS scouting_draft_replay_tenant ON scouting_draft_replay_receipts;
CREATE POLICY scouting_draft_replay_tenant ON scouting_draft_replay_receipts
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''));
DROP POLICY IF EXISTS scouting_draft_replay_requester ON scouting_draft_replay_receipts;
CREATE POLICY scouting_draft_replay_requester ON scouting_draft_replay_receipts AS RESTRICTIVE FOR SELECT
    USING (requested_by = NULLIF(current_setting('app.current_user_id', true), ''));
DROP POLICY IF EXISTS scouting_draft_replay_reviewer ON scouting_draft_replay_receipts;
CREATE POLICY scouting_draft_replay_reviewer ON scouting_draft_replay_receipts AS RESTRICTIVE FOR INSERT
    WITH CHECK (EXISTS (
        SELECT 1 FROM scouting_task_drafts AS receipt
        WHERE receipt.tenant_id = scouting_draft_replay_receipts.tenant_id
          AND receipt.approval_id = scouting_draft_replay_receipts.approval_id
          AND receipt.requested_by = scouting_draft_replay_receipts.requested_by
          AND receipt.input_hash = scouting_draft_replay_receipts.input_hash
          AND receipt.field_id = scouting_draft_replay_receipts.field_id
          AND receipt.anomaly_ref = scouting_draft_replay_receipts.anomaly_ref
          AND receipt.anomaly_version = scouting_draft_replay_receipts.anomaly_version
    ));
REVOKE ALL ON scouting_draft_replay_receipts FROM PUBLIC;

DROP TRIGGER IF EXISTS scouting_draft_replay_append_only ON scouting_draft_replay_receipts;
CREATE TRIGGER scouting_draft_replay_append_only
    BEFORE UPDATE OR DELETE ON scouting_draft_replay_receipts
    FOR EACH ROW EXECUTE FUNCTION field_mgmt_append_only();

COMMENT ON TABLE scouting_draft_replay_receipts IS
    'Requester-scoped idempotency projection of immutable field-owner scouting draft receipts.';
COMMIT;
