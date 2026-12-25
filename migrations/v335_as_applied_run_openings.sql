-- v335 (ADR-0060): one as-applied run per opening of a sealed automatic irrigation.
--
-- A sealed run is several openings of one plan with a soak between them. v178 allowed one
-- as-applied run per plan, so the second opening could not be recorded as itself: its command
-- was refused, or its water would have joined the first one's. run_opening numbers them.
-- NULL is the whole plan, as every row until now.
--
-- Additive for the data: no row is rewritten and no policy changes. The unique key becomes
-- (tenant, plan, opening). An older platform names the old key in ON CONFLICT and its as-applied
-- insert then fails, so deploy a platform that knows v335 first; it runs with or without v335.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE as_applied_irrigation_runs
    ADD COLUMN IF NOT EXISTS run_opening INTEGER
        CONSTRAINT as_applied_irrigation_runs_opening_positive CHECK (run_opening > 0);
COMMENT ON COLUMN as_applied_irrigation_runs.run_opening IS
    'Which opening of a sealed automatic run this is, from 1 (v335, ADR-0060); NULL: the whole plan';

CREATE UNIQUE INDEX IF NOT EXISTS uq_as_applied_irrigation_runs_plan_opening
    ON as_applied_irrigation_runs (tenant_id, execution_plan_id, COALESCE(run_opening, 0));
ALTER TABLE as_applied_irrigation_runs
    DROP CONSTRAINT IF EXISTS as_applied_irrigation_runs_tenant_id_execution_plan_id_key;
COMMIT;
