-- Without the column every rule is read in UTC: a rule written on a farm's clock would then run
-- hours away from its time. Convert those back, or remove them, first.
BEGIN;
SET LOCAL lock_timeout = '2s';
DO $$
BEGIN
    LOCK TABLE automation_rules IN ACCESS EXCLUSIVE MODE;
    PERFORM set_config('row_security', 'off', true);
    IF EXISTS (
        SELECT FROM automation_rules AS r WHERE to_jsonb(r) ->> 'time_basis' = 'farm_local'
    ) THEN
        RAISE EXCEPTION 'Automation rules are written on a farm clock';
    END IF;
    ALTER TABLE automation_rules DROP COLUMN IF EXISTS time_basis;
END $$;
COMMIT;
