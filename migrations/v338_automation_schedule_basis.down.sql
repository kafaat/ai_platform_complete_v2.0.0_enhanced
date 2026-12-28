-- Dropping the clock would silently move farm-local rules to UTC, even disabled ones.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE automation_rules IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM automation_rules r
                WHERE to_jsonb(r) ->> 'schedule_basis' = 'farm_local') THEN
        RAISE EXCEPTION 'v338 rollback refused: farm-local automation rules exist';
    END IF;
END $$;
ALTER TABLE automation_rules DROP COLUMN IF EXISTS schedule_basis;
COMMIT;
