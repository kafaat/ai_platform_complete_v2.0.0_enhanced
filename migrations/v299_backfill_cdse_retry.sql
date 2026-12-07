-- Persist the bounded CDSE outage clock on the run which the client already received.
BEGIN;
ALTER TABLE backfill_runs
  ADD COLUMN IF NOT EXISTS cdse_scene_plan jsonb,
  ADD COLUMN IF NOT EXISTS cdse_retry_due_at timestamptz,
  ADD COLUMN IF NOT EXISTS cdse_retry_started_at timestamptz,
  ADD COLUMN IF NOT EXISTS cdse_retry_attempts integer NOT NULL DEFAULT 0;
ALTER TABLE backfill_runs DROP CONSTRAINT IF EXISTS backfill_runs_status_check;
ALTER TABLE backfill_runs ADD CONSTRAINT backfill_runs_status_check CHECK (
  status IN ('planned','searching','queued','processing','completed','completed_with_errors','failed','retry_wait')
);
ALTER TABLE backfill_runs DROP CONSTRAINT IF EXISTS backfill_runs_retry_clock_check;
ALTER TABLE backfill_runs ADD CONSTRAINT backfill_runs_retry_clock_check CHECK (
  cdse_retry_attempts >= 0 AND
  (status <> 'retry_wait' OR
   (cdse_retry_attempts > 0 AND cdse_retry_started_at IS NOT NULL AND cdse_retry_due_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_backfill_runs_cdse_due ON backfill_runs(cdse_retry_due_at,id)
  WHERE status='retry_wait';
COMMIT;
