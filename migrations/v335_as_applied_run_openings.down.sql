-- v335 rollback. Not listed in MANIFEST.txt (forward-only manifest, as for every *.down.sql).
-- Refused while a numbered opening is recorded: v178's key has room for one run per plan, and what
-- was measured is never dropped. The platform runs with v335 in place, so roll back the code only.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE as_applied_irrigation_runs IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM as_applied_irrigation_runs r
                WHERE to_jsonb(r) ->> 'run_opening' IS NOT NULL) THEN
        RAISE EXCEPTION 'v335 rollback refused: numbered openings are recorded';
    END IF;
END $$;
ALTER TABLE as_applied_irrigation_runs
    DROP CONSTRAINT IF EXISTS as_applied_irrigation_runs_tenant_id_execution_plan_id_key;
ALTER TABLE as_applied_irrigation_runs
    ADD CONSTRAINT as_applied_irrigation_runs_tenant_id_execution_plan_id_key
        UNIQUE (tenant_id, execution_plan_id);
DROP INDEX IF EXISTS uq_as_applied_irrigation_runs_plan_opening;
ALTER TABLE as_applied_irrigation_runs DROP COLUMN IF EXISTS run_opening;
COMMIT;
