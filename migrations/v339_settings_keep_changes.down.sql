-- The kept changes are lost with the column: refused while there are any, of whichever tenant.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL row_security = off;
LOCK TABLE settings IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'public.settings'::regclass
               AND attname = 'changes' AND NOT attisdropped) THEN
        IF EXISTS (SELECT FROM settings WHERE changes <> '[]'::jsonb) THEN
            RAISE EXCEPTION 'settings.changes holds changes: export them before removing it';
        END IF;
    END IF;
END $$;
DROP TRIGGER IF EXISTS settings_keep_changes ON settings;
DROP FUNCTION IF EXISTS settings_keep_changes();
ALTER TABLE settings DROP COLUMN IF EXISTS changes;
COMMIT;
