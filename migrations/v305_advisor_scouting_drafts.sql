-- Field owner receipts for immutable, human-reviewed scouting drafts.
BEGIN;
SET LOCAL lock_timeout = '15s';

CREATE TABLE IF NOT EXISTS scouting_task_drafts (
    draft_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    approval_id text NOT NULL CHECK (approval_id ~ '^apr_[a-f0-9]{32}$'),
    field_id text NOT NULL CHECK (field_id ~ '^[A-Za-z0-9_.:-]{1,50}$'),
    season_id text NOT NULL CHECK (char_length(season_id) BETWEEN 1 AND 128),
    anomaly_ref text NOT NULL CHECK (anomaly_ref ~ '^urn:sahool:anomaly:[A-Za-z0-9_.:-]{1,200}$'),
    anomaly_version bigint NOT NULL CHECK (anomaly_version > 0),
    snapshot_digest text NOT NULL CHECK (snapshot_digest ~ '^[a-f0-9]{64}$'),
    geometry_version bigint CHECK (geometry_version >= 0),
    requested_by text NOT NULL CHECK (requested_by ~ '^[A-Za-z0-9_.:-]{1,128}$'),
    reviewed_by text NOT NULL CHECK (reviewed_by ~ '^[A-Za-z0-9_.:-]{1,128}$'),
    input_hash text NOT NULL CHECK (input_hash ~ '^[a-f0-9]{64}$'),
    grant_digest text NOT NULL CHECK (grant_digest ~ '^[a-f0-9]{64}$'),
    decided_at timestamptz NOT NULL,
    resumed_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT scouting_task_drafts_approval_key UNIQUE (tenant_id, approval_id),
    CONSTRAINT scouting_task_drafts_separation CHECK (requested_by <> reviewed_by AND decided_at <= resumed_at)
);

ALTER TABLE scouting_task_drafts ENABLE ROW LEVEL SECURITY;
ALTER TABLE scouting_task_drafts FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS scouting_draft_tenant ON scouting_task_drafts;
CREATE POLICY scouting_draft_tenant ON scouting_task_drafts
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''));
-- The reviewer reads the receipt it wrote. The requester reads the receipt of its own request:
-- the approval expires in Redis, so this row is what binds a request key to its stored draft.
DROP POLICY IF EXISTS scouting_draft_actor_read ON scouting_task_drafts;
CREATE POLICY scouting_draft_actor_read ON scouting_task_drafts AS RESTRICTIVE FOR SELECT
    USING (
        NULLIF(current_setting('app.current_user_id', true), '') IN (reviewed_by, requested_by)
    );
DROP POLICY IF EXISTS scouting_draft_actor_append ON scouting_task_drafts;
CREATE POLICY scouting_draft_actor_append ON scouting_task_drafts AS RESTRICTIVE FOR INSERT
    WITH CHECK (reviewed_by = NULLIF(current_setting('app.current_user_id', true), ''));
REVOKE ALL ON scouting_task_drafts FROM PUBLIC;

DROP TRIGGER IF EXISTS scouting_task_drafts_append_only ON scouting_task_drafts;
CREATE TRIGGER scouting_task_drafts_append_only
    BEFORE UPDATE OR DELETE ON scouting_task_drafts
    FOR EACH ROW EXECUTE FUNCTION field_mgmt_append_only();

COMMENT ON TABLE scouting_task_drafts IS
    'Immutable field-owner receipts for reviewed scouting drafts with owner-observed scope.';
COMMIT;
