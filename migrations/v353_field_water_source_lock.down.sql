-- Removes the lock only; no data is lost. The platform's own writer and its reservations still take
-- the same key, so those two stay ordered; any other writer is again unordered.
BEGIN;
SET LOCAL lock_timeout = '2s';
DROP TRIGGER IF EXISTS trg_water_source_identity_lock ON irrigation_water_sources;
DROP TRIGGER IF EXISTS trg_field_source_assignment_lock ON field_irrigation_source_assignments;
DROP FUNCTION IF EXISTS water_source_identity_lock();
DROP FUNCTION IF EXISTS field_source_assignment_lock();
COMMIT;
