BEGIN;
SET LOCAL lock_timeout = '15s';
ALTER TABLE calibration_audit DROP CONSTRAINT IF EXISTS calibration_audit_action_check;
ALTER TABLE calibration_audit ADD CONSTRAINT calibration_audit_action_check
    CHECK (action IN ('override_set', 'reverted', 'adaptation_applied',
                      'irrigation_raw_activated', 'irrigation_raw_revoked',
                      'stress_cohort_reviewed', 'stress_cohort_consumed'));
CREATE UNIQUE INDEX IF NOT EXISTS ux_calibration_audit_stress_consumption
    ON calibration_audit (tenant_id, region, (new_values->>'review_id'))
    WHERE action='stress_cohort_consumed';
COMMIT;
