BEGIN;
SET LOCAL lock_timeout = '15s';
-- The deployment migrator re-applies every manifest entry. v303 widens this check for
-- stress reviews; once such a row exists, re-adding a narrower list here fails and stops
-- the run before v303. So both migrations declare the same final action list.
ALTER TABLE calibration_audit DROP CONSTRAINT IF EXISTS calibration_audit_action_check;
ALTER TABLE calibration_audit ADD CONSTRAINT calibration_audit_action_check
    CHECK (action IN ('override_set', 'reverted', 'adaptation_applied',
                      'irrigation_raw_activated', 'irrigation_raw_revoked',
                      'stress_cohort_reviewed', 'stress_cohort_consumed'));
CREATE INDEX IF NOT EXISTS idx_calibration_audit_irrigation_scope
    ON calibration_audit (tenant_id, region, (new_values->>'field_id'), created_at DESC, audit_id DESC)
    WHERE action IN ('irrigation_raw_activated', 'irrigation_raw_revoked');
COMMIT;
