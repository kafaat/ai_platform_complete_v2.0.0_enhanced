-- v339 (ADR-0064): what an agronomic setting was before, who changed it and when.
--
-- `settings` kept one value and its last author. A row now also carries its earlier ones: every
-- change of a value that names who decided it (`decided_by`), before or after the change, is added
-- to `settings.changes` by a trigger, in the statement that makes it. What a writer puts in that
-- column is not used, so no writer can forget a change, rewrite one or invent one. Saving the same
-- value again is no change. Other settings (`tenant_config`, ...) keep none: they are not
-- decisions of a specialist and can be large.
-- Additive: no value is read or rewritten, and the list starts with the first change after this
-- file. Until it is applied the platform refuses to save an agronomic setting (503) and saves the
-- others as before. A row that is deleted takes its list with it; no route deletes one.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE settings ADD COLUMN IF NOT EXISTS changes JSONB NOT NULL DEFAULT '[]'::jsonb;
COMMENT ON COLUMN settings.changes IS
    'ADR-0064: written by the trigger settings_keep_changes alone; oldest first; previous null: created';

CREATE OR REPLACE FUNCTION settings_keep_changes() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    earlier JSONB := NULL;
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.changes := '[]'::jsonb;
    ELSE
        NEW.changes := OLD.changes;
        earlier := OLD.value;
    END IF;
    -- `?` on a value that is no object is false or asks for an element: neither names anybody.
    IF NEW.value IS DISTINCT FROM earlier
       AND (NEW.value ? 'decided_by' OR COALESCE(earlier ? 'decided_by', false)) THEN
        NEW.changes := NEW.changes || jsonb_build_array(jsonb_build_object(
            'previous', earlier,
            'new', NEW.value,
            'changed_by', NEW.updated_by,
            'changed_at', to_char(clock_timestamp() AT TIME ZONE 'UTC',
                                  'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')));
    END IF;
    RETURN NEW;
END
$$;
DROP TRIGGER IF EXISTS settings_keep_changes ON settings;
CREATE TRIGGER settings_keep_changes BEFORE INSERT OR UPDATE ON settings
    FOR EACH ROW EXECUTE FUNCTION settings_keep_changes();
COMMIT;
