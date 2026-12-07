-- Stop v299 workers before downgrade. Expose suspended work as failed; never retry before a provider hold.
BEGIN;
LOCK TABLE backfill_runs, backfill_run_items IN ACCESS EXCLUSIVE MODE;
-- A non-superuser table owner must still reconcile suspended runs across tenants.
-- NO FORCE is transactional under exclusive locks; RLS remains enabled.
ALTER TABLE backfill_runs NO FORCE ROW LEVEL SECURITY;
ALTER TABLE backfill_run_items NO FORCE ROW LEVEL SECURITY;
UPDATE backfill_run_items i SET status='failed', error='cdse_retry_interrupted_by_schema_rollback', processed_at=now()
  FROM backfill_runs r WHERE r.status='retry_wait' AND r.id=i.run_id AND i.status IN ('queued','processing');
UPDATE backfill_runs SET status='failed', error='cdse_retry_interrupted_by_schema_rollback', updated_at=now()
  WHERE status='retry_wait';
ALTER TABLE backfill_runs DROP CONSTRAINT IF EXISTS backfill_runs_retry_clock_check;
ALTER TABLE backfill_runs DROP CONSTRAINT IF EXISTS backfill_runs_status_check;
ALTER TABLE backfill_runs ADD CONSTRAINT backfill_runs_status_check CHECK (
  status IN ('planned','searching','queued','processing','completed','completed_with_errors','failed')
);
DROP INDEX IF EXISTS idx_backfill_runs_cdse_due;
ALTER TABLE backfill_runs DROP COLUMN IF EXISTS cdse_retry_due_at, DROP COLUMN IF EXISTS cdse_retry_started_at,
  DROP COLUMN IF EXISTS cdse_retry_attempts, DROP COLUMN IF EXISTS cdse_scene_plan;
ALTER TABLE backfill_runs FORCE ROW LEVEL SECURITY;
ALTER TABLE backfill_run_items FORCE ROW LEVEL SECURITY;
COMMIT;
