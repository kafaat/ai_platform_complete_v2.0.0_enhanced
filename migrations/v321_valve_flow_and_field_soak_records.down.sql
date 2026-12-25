-- v321 rollback. Not listed in MANIFEST.txt (forward-only manifest, as for every *.down.sql).
-- Order: roll back the code first, then run this script. It refuses while any valve flow or field
-- soak record exists: dropping the columns would erase the evidence of approved runs. It refuses
-- too once a valve changed its actuator, field or name: that time is kept nowhere else, so after a later
-- re-apply a flow measured before the change would count again. The older code works with v321 in
-- place, so leaving the schema as it is needs no rollback.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
-- Freeze both evidence sources before checking whether the schema can be reversed.
LOCK TABLE irrigation_commissioning_tests_v2, irrigation_valves IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM irrigation_commissioning_tests_v2
                WHERE test_type IN ('valve_flow', 'field_soak')) THEN
        RAISE EXCEPTION 'v321 rollback refused: valve flow or field soak records exist';
    END IF;
    IF EXISTS (SELECT 1 FROM irrigation_valves WHERE binding_changed_at IS NOT NULL) THEN
        RAISE EXCEPTION 'v321 rollback refused: a valve''s change of actuator, field or name would be lost';
    END IF;
END $$;

DROP TRIGGER IF EXISTS irrigation_commissioning_tests_v2_no_truncate
    ON irrigation_commissioning_tests_v2;
DROP TRIGGER IF EXISTS irrigation_commissioning_record_guard_v321
    ON irrigation_commissioning_tests_v2;
DROP FUNCTION IF EXISTS irrigation_commissioning_record_guard_v321();
DROP TRIGGER IF EXISTS irrigation_valves_binding_clock_v321 ON irrigation_valves;
DROP FUNCTION IF EXISTS irrigation_valve_binding_clock_v321();
ALTER TABLE irrigation_valves DROP COLUMN IF EXISTS binding_changed_at;

DROP INDEX IF EXISTS uq_irrigation_commissioning_one_event_v321;
ALTER TABLE irrigation_commissioning_tests_v2
    DROP CONSTRAINT IF EXISTS irrigation_commissioning_tests_v2_outcome_check,
    DROP CONSTRAINT IF EXISTS chk_commissioning_record_event_v321,
    DROP CONSTRAINT IF EXISTS chk_commissioning_not_graded_v321,
    DROP CONSTRAINT IF EXISTS chk_commissioning_valve_flow_v321,
    DROP CONSTRAINT IF EXISTS chk_commissioning_field_soak_v321;
ALTER TABLE irrigation_commissioning_tests_v2
    ADD CONSTRAINT irrigation_commissioning_tests_v2_outcome_check
        CHECK (outcome IN ('pass', 'degraded', 'fail'));
ALTER TABLE irrigation_commissioning_tests_v2
    DROP COLUMN IF EXISTS record_event,
    DROP COLUMN IF EXISTS record_seq,
    DROP COLUMN IF EXISTS refers_to_test_id,
    DROP COLUMN IF EXISTS recorded_by,
    DROP COLUMN IF EXISTS reason,
    DROP COLUMN IF EXISTS valve_id,
    DROP COLUMN IF EXISTS actuator_device_id,
    DROP COLUMN IF EXISTS measured_volume_m3,
    DROP COLUMN IF EXISTS measured_duration_sec,
    DROP COLUMN IF EXISTS instrument,
    DROP COLUMN IF EXISTS soak_sec;

COMMIT;
