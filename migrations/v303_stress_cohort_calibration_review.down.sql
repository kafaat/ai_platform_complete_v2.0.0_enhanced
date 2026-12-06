BEGIN;
SET LOCAL lock_timeout = '15s';
-- Preserve the audit history and its uniqueness guarantees across application rollback.
COMMIT;
