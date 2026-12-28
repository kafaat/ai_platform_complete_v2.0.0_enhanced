-- The history is lost with the table: refused while it holds any, of whichever tenant.
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF to_regclass('public.settings_history') IS NOT NULL THEN
        LOCK TABLE settings_history IN ACCESS EXCLUSIVE MODE;
        PERFORM set_config('row_security', 'off', true);
        IF EXISTS (SELECT FROM settings_history) THEN
            RAISE EXCEPTION 'settings_history holds changes: export them before removing it';
        END IF;
    END IF;
END $$;
DROP TRIGGER IF EXISTS settings_keep_history ON settings;
DROP TABLE IF EXISTS settings_history;
DROP FUNCTION IF EXISTS settings_keep_history();
DROP FUNCTION IF EXISTS settings_history_immutable();
COMMIT;
