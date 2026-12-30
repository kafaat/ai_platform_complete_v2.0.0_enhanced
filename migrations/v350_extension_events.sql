-- Field extension programme. Private platform evidence, never sent to the event bus.
-- No data backfill. Apply before enabling SAHOOL_EXTENSION_EVIDENCE.
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE TABLE IF NOT EXISTS extension_events (
    tenant_id UUID NOT NULL,
    field_id VARCHAR(50) NOT NULL,
    season_id VARCHAR(50) NOT NULL,
    event_id UUID NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    actor_id TEXT NOT NULL CHECK (btrim(actor_id) <> ''),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    kind TEXT NOT NULL CHECK (kind IN
        ('register','consent','baseline','recommendation','response','verification',
         'sensor_coverage','flow_meter','soil_plan','pest_visit','impact','review')),
    request_digest TEXT NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload)='object' AND payload ? 'kind'
                                  AND payload->>'kind' IS NOT DISTINCT FROM kind),
    PRIMARY KEY (tenant_id, event_id),
    UNIQUE (tenant_id, field_id, season_id, revision)
);
-- One assignment per physical work order. A task may never count for a second season.
CREATE UNIQUE INDEX IF NOT EXISTS extension_task_once
    ON extension_events (tenant_id, (payload->>'task_id')) WHERE kind='recommendation';
ALTER TABLE extension_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE extension_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS extension_tenant ON extension_events;
CREATE POLICY extension_tenant ON extension_events
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant',true),'')
           AND public.sc_field_visible(field_id))
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant',true),'')
           AND actor_id = NULLIF(current_setting('app.current_user_id',true),'')
           AND public.sc_field_writable(field_id));
CREATE OR REPLACE FUNCTION extension_event_immutable() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    RAISE EXCEPTION 'extension_event_immutable' USING ERRCODE = '55000';
END; $$;
DROP TRIGGER IF EXISTS extension_events_immutable ON extension_events;
CREATE TRIGGER extension_events_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
    ON extension_events FOR EACH STATEMENT EXECUTE FUNCTION extension_event_immutable();
COMMIT;
