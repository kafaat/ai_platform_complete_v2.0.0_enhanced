-- v316 (APPLIED-IRRIGATION-NEVER-MEASURED-01, ADR-0049): the automatic as-applied producer.
-- Adds to the v178 as-applied tables what a governed fixed-block (valve) run needs, and nothing
-- else: the run's application profile and the actuator device whose signed acks bound it, and a
-- cumulative water-meter totalizer reading ('meter_volume', m3) as an observation type.
-- Existing rows keep profile 'swept_controller' (the M2.11 contract, unchanged). No new table,
-- no new writer (sahool-platform stays the only writer, db_ownership.yml), RLS/FORCE unchanged.
-- Additive, transactional, re-run safe. Rollback: v316_automatic_as_applied_producer.down.sql.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE as_applied_irrigation_runs
    ADD COLUMN IF NOT EXISTS application_profile TEXT NOT NULL DEFAULT 'swept_controller';
ALTER TABLE as_applied_irrigation_runs
    ADD COLUMN IF NOT EXISTS actuator_device_id TEXT;

ALTER TABLE as_applied_irrigation_runs
    DROP CONSTRAINT IF EXISTS chk_as_applied_profile_v316,
    DROP CONSTRAINT IF EXISTS chk_as_applied_valve_device_v316;
ALTER TABLE as_applied_irrigation_runs
    ADD CONSTRAINT chk_as_applied_profile_v316
        CHECK (application_profile IN ('swept_controller', 'fixed_block_valve')),
    ADD CONSTRAINT chk_as_applied_valve_device_v316
        CHECK (application_profile <> 'fixed_block_valve'
               OR (actuator_device_id IS NOT NULL AND btrim(actuator_device_id) <> ''));

ALTER TABLE as_applied_irrigation_observations
    DROP CONSTRAINT IF EXISTS as_applied_irrigation_observations_observation_type_check;
ALTER TABLE as_applied_irrigation_observations
    ADD CONSTRAINT as_applied_irrigation_observations_observation_type_check
        CHECK (observation_type IN ('flow', 'pressure', 'runtime', 'position', 'meter_volume'));

COMMENT ON COLUMN as_applied_irrigation_runs.application_profile IS
    'swept_controller = M2.11 flow/pressure/runtime/position truth; fixed_block_valve = automatic '
    'valve run bounded by signed device acks and measured by meter or flow (v316, ADR-0049).';
COMMENT ON COLUMN as_applied_irrigation_runs.actuator_device_id IS
    'The actuator (device_commands_log.device_id) whose OPEN/CLOSE acks bound a valve run (v316).';

COMMIT;
