-- v338: keep every existing automation rule on its original UTC clock.
-- Deploy the schedule-aware actuator before allowing farm-local rules.
BEGIN;
SET LOCAL lock_timeout = '15s';

-- ADD's constant default covers existing rows across all tenants without an UPDATE.
-- Changing the default affects only subsequent inserts, including on manifest replay.
ALTER TABLE automation_rules
    ADD COLUMN IF NOT EXISTS schedule_basis TEXT NOT NULL DEFAULT 'legacy_utc'
        CONSTRAINT automation_rules_schedule_basis_check
        CHECK (schedule_basis IN ('legacy_utc', 'farm_local'));
ALTER TABLE automation_rules ALTER COLUMN schedule_basis SET DEFAULT 'farm_local';
COMMENT ON COLUMN automation_rules.schedule_basis IS
    'Rule clock: legacy_utc preserves existing UTC schedules; farm_local follows the field farm timezone.';
COMMIT;
