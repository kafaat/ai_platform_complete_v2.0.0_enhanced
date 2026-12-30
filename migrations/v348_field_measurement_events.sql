-- v348. Field observations read by hand, owned by field-management-service and separate from instrument data, lab certification
-- and decision authorization. Requests, mode changes and reviews are append-only.
BEGIN;
SET LOCAL lock_timeout = '15s';

CREATE TABLE IF NOT EXISTS field_measurement_events (
    tenant_id UUID NOT NULL,
    request_id UUID NOT NULL,
    event_seq BIGINT GENERATED ALWAYS AS IDENTITY,
    request_digest TEXT NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    actor_id TEXT NOT NULL CHECK (btrim(actor_id) <> ''),
    farm_id TEXT,
    field_id TEXT NOT NULL CHECK (btrim(field_id) <> ''),
    season_id TEXT NOT NULL CHECK (btrim(season_id) <> ''),
    material_digest TEXT NOT NULL CHECK (material_digest ~ '^[0-9a-f]{64}$'),
    code TEXT NOT NULL CHECK (code ~ '^[A-Z]{1,2}[1-9][0-9]?[ab]?$'),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    action TEXT NOT NULL CHECK (action IN ('configure','submit','review')),
    mode TEXT CHECK (mode IN ('auto','manual','disabled')),
    components JSONB CHECK (jsonb_typeof(components) = 'object' AND components <> '{}'::jsonb),
    observed_at TIMESTAMPTZ CHECK (isfinite(observed_at) AND observed_at <= recorded_at),
    evidence_ref TEXT CHECK (length(btrim(evidence_ref)) BETWEEN 1 AND 160),
    reading_id UUID,
    decision TEXT CHECK (decision IN ('approved','rejected')),
    review_note TEXT CHECK (length(btrim(review_note)) BETWEEN 3 AND 500),
    PRIMARY KEY (tenant_id, request_id),
    FOREIGN KEY (tenant_id, reading_id) REFERENCES field_measurement_events(tenant_id, request_id),
    UNIQUE (tenant_id, reading_id),
    CONSTRAINT measurement_shape CHECK (
        (action='configure') = (mode IS NOT NULL) AND
        (action='submit') = (components IS NOT NULL) AND
        (action='submit') = (observed_at IS NOT NULL) AND
        (action='submit') = (evidence_ref IS NOT NULL) AND
        (action='review') = (reading_id IS NOT NULL) AND
        (action='review') = (decision IS NOT NULL) AND
        (action='review') = (review_note IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS measurement_scope_idx ON field_measurement_events
    (tenant_id, field_id, season_id, code, event_seq DESC);

ALTER TABLE field_measurement_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE field_measurement_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON field_measurement_events;
CREATE POLICY tenant_isolation ON field_measurement_events
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''));
DROP POLICY IF EXISTS measurement_scope ON field_measurement_events;
CREATE POLICY measurement_scope ON field_measurement_events AS RESTRICTIVE
    USING (sc_farm_visible(farm_id) AND sc_field_visible(field_id))
    WITH CHECK (sc_farm_writable(farm_id) AND sc_field_writable(field_id)
        AND actor_id = current_setting('app.current_user_id', true)
        AND CASE action
          WHEN 'configure' THEN current_setting('app.current_role', true) IN ('owner', 'manager')
          WHEN 'review' THEN current_setting('app.current_role', true) IN ('owner', 'manager', 'agronomist')
          WHEN 'submit' THEN current_setting('app.current_role', true) IN ('owner', 'manager', 'agronomist', 'worker')
        END);

-- Enforce the reviewed subject and independent actor even for a direct INSERT.
CREATE OR REPLACE FUNCTION field_measurement_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'field_measurement_events is append-only' USING ERRCODE = '55000';
    END IF;
    NEW.recorded_at := clock_timestamp();
    IF NOT EXISTS (
        SELECT 1 FROM fields f JOIN seasons s
          ON s.tenant_id=f.tenant_id AND s.field_id=f.field_id
         WHERE f.tenant_id=NEW.tenant_id AND f.field_id=NEW.field_id
           AND f.farm_id IS NOT DISTINCT FROM NEW.farm_id
           AND s.season_id=NEW.season_id AND s.status='active'
    ) THEN
        RAISE EXCEPTION 'measurement_scope_invalid' USING ERRCODE = '23514';
    END IF;
    IF NEW.action='review' AND NOT EXISTS (
        SELECT 1 FROM field_measurement_events r
         WHERE r.tenant_id=NEW.tenant_id AND r.request_id=NEW.reading_id AND r.action='submit'
           AND r.field_id=NEW.field_id AND r.season_id=NEW.season_id
           AND r.farm_id IS NOT DISTINCT FROM NEW.farm_id
           AND r.material_digest=NEW.material_digest AND r.code=NEW.code
           AND lower(btrim(r.actor_id)) <> lower(btrim(NEW.actor_id))
    ) THEN
        RAISE EXCEPTION 'measurement_independent_review_required' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS measurement_insert_guard ON field_measurement_events;
CREATE TRIGGER measurement_insert_guard BEFORE INSERT ON field_measurement_events
    FOR EACH ROW EXECUTE FUNCTION field_measurement_guard();
DROP TRIGGER IF EXISTS measurement_immutable ON field_measurement_events;
CREATE TRIGGER measurement_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON field_measurement_events
    FOR EACH STATEMENT EXECUTE FUNCTION field_measurement_guard();

COMMIT;
