-- v339 (ADR-0064): what a setting was before, who changed it and when.
--
-- `settings` keeps one value and its last author. Every change of a value is now also a row here,
-- written by a trigger in the same transaction, so that no writer can forget it: if the row cannot
-- be written, the setting does not change either. Saving the same value again is no change.
-- Nothing is updated or deleted here. Additive: no row of `settings` is read or rewritten, and
-- history starts with the first change after this file. Until it is applied the platform refuses to
-- save an agronomic setting (503) and saves the others as before.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS settings_history (
    change_seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id UUID NOT NULL,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    previous_value JSONB,
    new_value JSONB,
    changed_by TEXT,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
COMMENT ON TABLE settings_history IS
    'ADR-0064: append-only; one row per change of settings.value. NULL previous: created; NULL new: deleted';
CREATE INDEX IF NOT EXISTS idx_settings_history_setting
    ON settings_history (tenant_id, scope, key, change_seq DESC);

ALTER TABLE settings_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE settings_history FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON settings_history;
CREATE POLICY tenant_isolation ON settings_history
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''));

CREATE OR REPLACE FUNCTION settings_keep_history() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO public.settings_history (tenant_id, scope, key, previous_value, new_value, changed_by)
        VALUES (OLD.tenant_id, OLD.scope, OLD.key, OLD.value, NULL,
                NULLIF(current_setting('app.current_user_id', true), ''));
    ELSIF TG_OP = 'INSERT' THEN
        INSERT INTO public.settings_history (tenant_id, scope, key, previous_value, new_value, changed_by)
        VALUES (NEW.tenant_id, NEW.scope, NEW.key, NULL, NEW.value, NEW.updated_by);
    ELSIF NEW.value IS DISTINCT FROM OLD.value THEN
        INSERT INTO public.settings_history (tenant_id, scope, key, previous_value, new_value, changed_by)
        VALUES (NEW.tenant_id, NEW.scope, NEW.key, OLD.value, NEW.value, NEW.updated_by);
    END IF;
    RETURN NULL;
END
$$;
DROP TRIGGER IF EXISTS settings_keep_history ON settings;
CREATE TRIGGER settings_keep_history AFTER INSERT OR UPDATE OR DELETE ON settings
    FOR EACH ROW EXECUTE FUNCTION settings_keep_history();

CREATE OR REPLACE FUNCTION settings_history_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'settings_history is append-only (% refused)', TG_OP USING ERRCODE = '55000';
END
$$;
DROP TRIGGER IF EXISTS settings_history_no_change ON settings_history;
CREATE TRIGGER settings_history_no_change BEFORE UPDATE OR DELETE ON settings_history
    FOR EACH ROW EXECUTE FUNCTION settings_history_immutable();
DROP TRIGGER IF EXISTS settings_history_no_truncate ON settings_history;
CREATE TRIGGER settings_history_no_truncate BEFORE TRUNCATE ON settings_history
    FOR EACH STATEMENT EXECUTE FUNCTION settings_history_immutable();

-- As in v317 and v336: default privileges hand UPDATE/DELETE/TRUNCATE to the application roles; take
-- them back (the triggers refuse them anyway).
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT DISTINCT a.grantee::regrole::text AS grantee
    FROM pg_class c, aclexplode(c.relacl) a
    WHERE c.oid = 'public.settings_history'::regclass
      AND a.privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE')
      AND a.grantee <> 0 AND a.grantee <> c.relowner
      AND NOT COALESCE((SELECT x.rolsuper FROM pg_roles x WHERE x.oid = a.grantee), false)
  LOOP
    EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON public.settings_history FROM %s', r.grantee);
  END LOOP;
  -- Whoever may change a setting must be able to leave its trace: the trigger runs with the
  -- writer's own rights, and without this no setting could be saved where nothing is granted by
  -- default.
  FOR r IN
    SELECT DISTINCT a.grantee::regrole::text AS grantee
    FROM pg_class c, aclexplode(c.relacl) a
    WHERE c.oid = 'public.settings'::regclass
      AND a.privilege_type IN ('INSERT', 'UPDATE', 'DELETE')
      AND a.grantee <> 0 AND a.grantee <> c.relowner
  LOOP
    EXECUTE format('GRANT SELECT, INSERT ON public.settings_history TO %s', r.grantee);
  END LOOP;
END $$;
COMMIT;
