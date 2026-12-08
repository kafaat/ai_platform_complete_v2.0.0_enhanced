BEGIN;
SET LOCAL lock_timeout = '15s';
-- Leave the journal and its action vocabulary readable after rolling back the application.
DROP INDEX IF EXISTS idx_calibration_audit_irrigation_scope;
COMMIT;
