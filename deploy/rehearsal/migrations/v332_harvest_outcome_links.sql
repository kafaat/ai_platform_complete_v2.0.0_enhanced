-- Verified yield delivery receipts, keyed independently of the current writer.
BEGIN;
SET LOCAL lock_timeout = '15s';
CREATE TABLE IF NOT EXISTS harvest_outcome_links (
    tenant_id uuid NOT NULL,
    field_id text NOT NULL,
    season_id text NOT NULL,
    recommendation_id text NOT NULL,
    harvest_digest text NOT NULL CHECK (harvest_digest ~ '^[0-9a-f]{64}$'),
    owner text NOT NULL CHECK (owner IN ('sahool-platform','decision-service')),
    delivery_key text NOT NULL CHECK (delivery_key ~ '^harvest:[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    outcome_id bigint CHECK (outcome_id > 0),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz,
    PRIMARY KEY (tenant_id,delivery_key),
    UNIQUE (tenant_id,recommendation_id),
    CHECK ((delivered_at IS NULL) = (outcome_id IS NULL))
);
-- Keep terminal refusals distinguishable from retryable transport failures.
ALTER TABLE harvest_outcome_links ADD COLUMN IF NOT EXISTS refused_status smallint
    CHECK (refused_status IN (409, 422) AND outcome_id IS NULL OR refused_status IS NULL);
CREATE INDEX IF NOT EXISTS ix_harvest_outcome_dispatch
    ON harvest_outcome_links (next_attempt_at,tenant_id,delivery_key)
    WHERE owner='decision-service' AND outcome_id IS NULL;
ALTER TABLE harvest_outcome_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE harvest_outcome_links FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON harvest_outcome_links;
CREATE POLICY tenant_isolation ON harvest_outcome_links
 USING (tenant_id = NULLIF(current_setting('app.current_tenant', true),'')::uuid)
 WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant', true),'')::uuid);
DO $$
DECLARE who text;
BEGIN
    FOREACH who IN ARRAY ARRAY['sahool_app','sahool_platform'] LOOP
        IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname=who) THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE ON harvest_outcome_links TO %I',who);
        END IF;
    END LOOP;
    IF to_regrole('sahool_jobs') IS NOT NULL THEN
        GRANT SELECT (tenant_id,owner,outcome_id,next_attempt_at,refused_status) ON harvest_outcome_links TO sahool_jobs;
    END IF;
END $$;
COMMIT;
