-- Rollback of v294. Dropping the trigger removes a refusal and discards no data; ledger rows
-- stay as they are. Dropping the index only returns the denial read to its earlier plans.
BEGIN;
SET LOCAL lock_timeout = '15s';
DROP TRIGGER IF EXISTS trg_seasons_refuse_delete_with_ledger_history ON seasons;
DROP FUNCTION IF EXISTS seasons_refuse_delete_with_ledger_history();
DROP INDEX IF EXISTS idx_audit_log_tenant_denial_recent;
COMMIT;
