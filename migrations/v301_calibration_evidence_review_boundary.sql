-- The v86 counters count outcome rows. Evidence approval is a separate decision.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE outcome_record IN SHARE ROW EXCLUSIVE MODE;

CREATE OR REPLACE FUNCTION fn_update_calibration_evidence()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_region VARCHAR(40);
    v_success BOOLEAN;
BEGIN
    v_region  := COALESCE(NEW.region, 'unknown');
    -- النجاح من العمود القانونيّ success أوّلاً، ثمّ metrics احتياطاً (NULL ⇒ لا نجاح).
    v_success := COALESCE(
        NEW.success,
        (NEW.metrics IS NOT NULL AND (NEW.metrics->>'success_flag') = 'true'),
        FALSE
    );

    INSERT INTO calibration_evidence
        (tenant_id, region, param_key,
         sample_count, success_count, success_rate,
         evidence_level, thresholds_estimated,
         last_outcome_at, updated_at)
    VALUES (
        NEW.tenant_id, v_region, 'general',
        1,
        CASE WHEN v_success THEN 1 ELSE 0 END,
        NULL,
        'expert_opinion', TRUE,
        NOW(), NOW()
    )
    ON CONFLICT (tenant_id, region, COALESCE(crop_type, '*'), param_key)
    DO UPDATE SET
        sample_count  = calibration_evidence.sample_count + 1,
        success_count = calibration_evidence.success_count +
                        CASE WHEN v_success THEN 1 ELSE 0 END,
        success_rate  = CASE
            WHEN (calibration_evidence.sample_count + 1) >= 5
            THEN ROUND(
                (calibration_evidence.success_count +
                 CASE WHEN v_success THEN 1 ELSE 0 END)::NUMERIC
                / (calibration_evidence.sample_count + 1), 4)
            ELSE NULL END,
        evidence_level = CASE
            WHEN (calibration_evidence.sample_count + 1) >= 5  THEN 'field_preliminary'
            ELSE 'expert_opinion' END,
        last_outcome_at = NOW(),
        updated_at      = NOW();
    RETURN NEW;
END;
$$;

UPDATE calibration_evidence
SET evidence_level = 'field_preliminary', updated_at = NOW()
WHERE param_key = 'general' AND evidence_level = 'field_verified';

COMMENT ON TABLE calibration_evidence IS
    'Legacy outcome counters. Use evaluated outcomes and recorded review for evidence approval.';
COMMIT;
