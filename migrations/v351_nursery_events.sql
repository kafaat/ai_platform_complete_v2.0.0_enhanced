-- NUR: one immutable receipt per revision. Snapshot and inventory movement commit together.
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE TABLE IF NOT EXISTS nursery_events (
    event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id UUID NOT NULL,
    farm_id VARCHAR(50) NOT NULL REFERENCES farms(farm_id) ON DELETE RESTRICT,
    batch_id VARCHAR(80) NOT NULL,
    revision BIGINT NOT NULL CHECK (revision > 0),
    request_id UUID NOT NULL,
    actor_id TEXT NOT NULL CHECK (btrim(actor_id) <> ''),
    recorded_at TIMESTAMPTZ NOT NULL,
    kind TEXT NOT NULL,
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    snapshot JSONB NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
    UNIQUE (tenant_id, request_id),
    UNIQUE (tenant_id, farm_id, batch_id, revision),
    CHECK ((revision = 1) = (kind = 'sow')),
    CHECK (snapshot->>'batch_id' IS NOT DISTINCT FROM batch_id AND
           snapshot->>'farm_id' IS NOT DISTINCT FROM farm_id AND
           snapshot->>'tenant_id' IS NOT DISTINCT FROM tenant_id::text)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_nursery_line
    ON nursery_events (tenant_id, (payload->>'source_ref')) WHERE payload ? 'source_ref';
CREATE UNIQUE INDEX IF NOT EXISTS uq_nursery_document
    ON nursery_events (tenant_id, kind, (payload->>'evidence_ref'))
    WHERE kind IN ('transplant', 'release', 'census', 'receive', 'resolve_rejection', 'loss', 'clear_hold', 'dispatch');
CREATE INDEX IF NOT EXISTS ix_nursery_expense
    ON nursery_events (tenant_id, (payload->>'pool_ref')) WHERE kind='cost';
CREATE UNIQUE INDEX IF NOT EXISTS uq_nursery_voided
    ON nursery_events (tenant_id, (payload->>'line_ref')) WHERE kind='void_line';
CREATE INDEX IF NOT EXISTS ix_nursery_tray
    ON nursery_events (tenant_id, farm_id, (payload->>'tray_id'), event_id DESC)
    WHERE payload ? 'tray_id';
CREATE INDEX IF NOT EXISTS ix_nursery_controls
    ON nursery_events (tenant_id, farm_id, kind, event_id DESC)
    WHERE kind IN ('maintenance','withdraw_seed_certificate','revoke_calibration');
SELECT _sahool_apply_tenant_rls('nursery_events');
ALTER TABLE nursery_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE nursery_events FORCE ROW LEVEL SECURITY;
ALTER POLICY tenant_isolation ON nursery_events
    USING (tenant_id::text = public.sahool_effective_tenant_id())
    WITH CHECK (tenant_id::text = public.sahool_effective_tenant_id());

CREATE OR REPLACE FUNCTION nursery_event_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'nursery_events_append_only';
END $$;
DROP TRIGGER IF EXISTS nursery_history_guard ON nursery_events;
CREATE TRIGGER nursery_history_guard BEFORE UPDATE OR DELETE OR TRUNCATE ON nursery_events
    FOR EACH STATEMENT EXECUTE FUNCTION nursery_event_immutable();
COMMIT;
