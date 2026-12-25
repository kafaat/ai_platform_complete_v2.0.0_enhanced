-- v334 rollback. Not listed in MANIFEST.txt (forward-only manifest, as for every *.down.sql).
-- No row is lost. Without the triggers a stored measurement can be changed again, so switch
-- AUTOMATIC_IRRIGATION_RUN_ENABLED off first. The older code works with v334 in place.
BEGIN;
SET LOCAL lock_timeout = '15s';
DROP TRIGGER IF EXISTS as_applied_evidence_no_change ON as_applied_irrigation_runs;
DROP TRIGGER IF EXISTS as_applied_evidence_no_truncate ON as_applied_irrigation_runs;
DROP TRIGGER IF EXISTS as_applied_evidence_no_change ON as_applied_irrigation_receipts;
DROP TRIGGER IF EXISTS as_applied_evidence_no_truncate ON as_applied_irrigation_receipts;
DROP TRIGGER IF EXISTS as_applied_evidence_no_change ON as_applied_irrigation_observations;
DROP TRIGGER IF EXISTS as_applied_evidence_no_truncate ON as_applied_irrigation_observations;
DROP TRIGGER IF EXISTS as_applied_evidence_no_change ON canonical_as_applied_irrigation_truths;
DROP TRIGGER IF EXISTS as_applied_evidence_no_truncate ON canonical_as_applied_irrigation_truths;
DROP FUNCTION IF EXISTS as_applied_evidence_append_only();
COMMIT;
