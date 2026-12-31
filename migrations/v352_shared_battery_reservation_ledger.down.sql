-- Rollback must never discard energy receipts. An owner-approved settlement/
-- retention migration is required instead if any hold was ever recorded.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE irrigation_battery_systems, irrigation_energy_systems IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM irrigation_battery_systems
               WHERE shared_energy_reservation_ledger <> '{}'::jsonb) THEN
        RAISE EXCEPTION 'BATTERY_RESERVATION_LEDGER_NOT_EMPTY';
    END IF;
END $$;
DROP TRIGGER IF EXISTS trg_reserved_battery_system_owner ON irrigation_energy_systems;
DROP TRIGGER IF EXISTS trg_battery_shared_energy_ledger ON irrigation_battery_systems;
DROP FUNCTION IF EXISTS guard_reserved_battery_system_owner();
DROP FUNCTION IF EXISTS guard_battery_shared_energy_ledger();
DROP INDEX IF EXISTS uq_irrigation_battery_physical_identity;
ALTER TABLE irrigation_battery_systems
    DROP CONSTRAINT IF EXISTS ck_battery_shared_energy_ledger_object,
    DROP COLUMN IF EXISTS shared_energy_reservation_ledger;
COMMIT;
