-- WAT-11: observed ion concentrations, in meq/L, on the same water quality sample.
-- Existing observations remain unknown (NULL); no values can be inferred from EC or SAR.
-- Does not add or grant any writer and does not change grade or source-selection rules.
BEGIN;

-- Keep each ADD discoverable by the read-only migration schema probe.
ALTER TABLE irrigation_water_quality_samples
    ADD COLUMN IF NOT EXISTS sodium_meq_l NUMERIC;
ALTER TABLE irrigation_water_quality_samples
    ADD COLUMN IF NOT EXISTS calcium_meq_l NUMERIC;
ALTER TABLE irrigation_water_quality_samples
    ADD COLUMN IF NOT EXISTS magnesium_meq_l NUMERIC;

ALTER TABLE irrigation_water_quality_samples
    DROP CONSTRAINT IF EXISTS ck_iwqs_sodium_finite_nonnegative,
    DROP CONSTRAINT IF EXISTS ck_iwqs_calcium_finite_nonnegative,
    DROP CONSTRAINT IF EXISTS ck_iwqs_magnesium_finite_nonnegative;

ALTER TABLE irrigation_water_quality_samples
    ADD CONSTRAINT ck_iwqs_sodium_finite_nonnegative
        CHECK (sodium_meq_l >= 0 AND sodium_meq_l < 'Infinity'::numeric),
    ADD CONSTRAINT ck_iwqs_calcium_finite_nonnegative
        CHECK (calcium_meq_l >= 0 AND calcium_meq_l < 'Infinity'::numeric),
    ADD CONSTRAINT ck_iwqs_magnesium_finite_nonnegative
        CHECK (magnesium_meq_l >= 0 AND magnesium_meq_l < 'Infinity'::numeric);

COMMENT ON COLUMN irrigation_water_quality_samples.sodium_meq_l IS
    'Observed sodium in meq/L; NULL means unknown, not zero.';
COMMENT ON COLUMN irrigation_water_quality_samples.calcium_meq_l IS
    'Observed calcium in meq/L; NULL means unknown, not zero.';
COMMENT ON COLUMN irrigation_water_quality_samples.magnesium_meq_l IS
    'Observed magnesium in meq/L; NULL means unknown, not zero.';

COMMIT;
