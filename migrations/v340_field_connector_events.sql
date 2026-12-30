-- v340. Platform connector binding and review. No keys, no authority to operate equipment.
BEGIN;
SET LOCAL lock_timeout = '15s';
CREATE TABLE IF NOT EXISTS field_connector_events (
    tenant_id uuid NOT NULL,
    field_id text NOT NULL,
    farm_id text,
    season_id text NOT NULL,
    material_digest text NOT NULL CHECK (material_digest ~ '^[0-9a-f]{64}$'),
    code text NOT NULL CHECK (code ~ '^[A-Z][1-9][0-9]?$'),
    event_seq bigint GENERATED ALWAYS AS IDENTITY,
    request_id uuid NOT NULL,
    request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    actor_id text NOT NULL CHECK (btrim(actor_id) <> ''),
    action text NOT NULL CHECK (action IN ('bind','review_binding','unbind','sample')),
    binding_id uuid,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'),
    observed_at timestamptz,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,request_id),
    FOREIGN KEY (tenant_id,binding_id) REFERENCES field_connector_events(tenant_id,request_id),
    CHECK ((action='bind')=(binding_id IS NULL)),
    CHECK ((action='sample')=(observed_at IS NOT NULL)),
    CHECK (observed_at IS NULL OR (isfinite(observed_at) AND observed_at<=recorded_at)),
    CHECK (action<>'review_binding' OR
           (payload ? 'decision' AND payload->>'decision' IS NOT NULL
            AND payload->>'decision' IN ('approved','rejected')))
);
CREATE UNIQUE INDEX IF NOT EXISTS connector_one_review ON field_connector_events
    (tenant_id,binding_id) WHERE action='review_binding';
CREATE UNIQUE INDEX IF NOT EXISTS connector_one_sample ON field_connector_events
    (tenant_id,binding_id,observed_at DESC) WHERE action='sample';
CREATE INDEX IF NOT EXISTS connector_scope ON field_connector_events
    (tenant_id,field_id,season_id,code,event_seq DESC) WHERE action<>'sample';
ALTER TABLE field_connector_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE field_connector_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON field_connector_events;
CREATE POLICY tenant_isolation ON field_connector_events
    USING (tenant_id::text=NULLIF(current_setting('app.current_tenant',true),''))
    WITH CHECK (tenant_id::text=NULLIF(current_setting('app.current_tenant',true),''));
DROP POLICY IF EXISTS connector_scope_guard ON field_connector_events;
CREATE POLICY connector_scope_guard ON field_connector_events AS RESTRICTIVE
    USING (sc_farm_visible(farm_id) AND sc_field_visible(field_id))
    WITH CHECK (sc_farm_writable(farm_id) AND sc_field_writable(field_id)
       AND actor_id=current_setting('app.current_user_id',true)
       AND CASE action
          WHEN 'review_binding' THEN current_setting('app.current_role',true) IN ('owner','manager','agronomist')
          WHEN 'sample' THEN current_setting('app.current_role',true) IN ('owner','manager','agronomist','worker')
          ELSE current_setting('app.current_role',true) IN ('owner','manager')
       END);
CREATE OR REPLACE FUNCTION field_connector_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    active field_connector_events%ROWTYPE;
BEGIN
    IF TG_OP<>'INSERT' THEN
        RAISE EXCEPTION 'field_connector_events is append-only' USING ERRCODE='55000';
    END IF;
    NEW.recorded_at:=clock_timestamp();
    IF NOT EXISTS (SELECT 1 FROM fields f JOIN seasons s ON s.tenant_id=f.tenant_id AND s.field_id=f.field_id
         WHERE f.tenant_id=NEW.tenant_id AND f.field_id=NEW.field_id AND f.farm_id IS NOT DISTINCT FROM NEW.farm_id
           AND s.season_id=NEW.season_id AND s.status='active') THEN
        RAISE EXCEPTION 'connector_scope_invalid' USING ERRCODE='23514';
    END IF;
    IF NEW.action<>'bind' THEN
        SELECT * INTO active FROM field_connector_events
         WHERE tenant_id=NEW.tenant_id AND field_id=NEW.field_id AND season_id=NEW.season_id
           AND code=NEW.code AND farm_id IS NOT DISTINCT FROM NEW.farm_id AND action IN ('bind','unbind')
         ORDER BY event_seq DESC LIMIT 1;
        IF active.request_id IS DISTINCT FROM NEW.binding_id OR active.action<>'bind'
           OR (NEW.action<>'unbind' AND active.material_digest<>NEW.material_digest)
           OR (NEW.action='review_binding' AND lower(btrim(active.actor_id))=lower(btrim(NEW.actor_id))) THEN
            RAISE EXCEPTION 'connector_subject_or_reviewer_invalid' USING ERRCODE='42501';
        END IF;
        IF NEW.action='sample' AND NOT EXISTS (
           SELECT 1 FROM field_connector_events WHERE tenant_id=NEW.tenant_id AND binding_id=NEW.binding_id
              AND action='review_binding' AND payload->>'decision'='approved' AND recorded_at<=NEW.observed_at
        ) THEN
            RAISE EXCEPTION 'connector_unapproved' USING ERRCODE='42501';
        END IF;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS connector_validate ON field_connector_events;
CREATE TRIGGER connector_validate BEFORE INSERT ON field_connector_events
    FOR EACH ROW EXECUTE FUNCTION field_connector_guard();
DROP TRIGGER IF EXISTS connector_immutable ON field_connector_events;
CREATE TRIGGER connector_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON field_connector_events
    FOR EACH STATEMENT EXECUTE FUNCTION field_connector_guard();
COMMIT;
