-- v316 rollback: removes the automatic as-applied producer's columns and the meter_volume type.
-- Rollback script, not listed in MANIFEST.txt (forward-only manifest, as for every *.down.sql).
-- Order: roll back the code first (revert the producer), then run this script. It refuses while
-- any valve run or meter observation exists: dropping them would erase measured water evidence.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM as_applied_irrigation_observations
               WHERE observation_type = 'meter_volume')
       OR EXISTS (SELECT 1 FROM as_applied_irrigation_runs
                  WHERE application_profile = 'fixed_block_valve') THEN
        RAISE EXCEPTION 'v316 rollback refused: valve runs or meter observations exist';
    END IF;
END $$;

ALTER TABLE as_applied_irrigation_observations
    DROP CONSTRAINT IF EXISTS as_applied_irrigation_observations_observation_type_check;
ALTER TABLE as_applied_irrigation_observations
    ADD CONSTRAINT as_applied_irrigation_observations_observation_type_check
        CHECK (observation_type IN ('flow', 'pressure', 'runtime', 'position'));
ALTER TABLE as_applied_irrigation_runs
    DROP CONSTRAINT IF EXISTS chk_as_applied_valve_device_v316,
    DROP CONSTRAINT IF EXISTS chk_as_applied_profile_v316;
ALTER TABLE as_applied_irrigation_runs DROP COLUMN IF EXISTS actuator_device_id;
ALTER TABLE as_applied_irrigation_runs DROP COLUMN IF EXISTS application_profile;

COMMIT;
