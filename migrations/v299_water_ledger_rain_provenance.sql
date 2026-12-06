-- F06-L: retain the weather owner's rain identity; archive selection is not proof of ERA5.
-- Apply before the platform code. Additive: old rows keep NULL provenance and their labels.
-- No backfill: v285's historical 'reanalysis' label cannot prove which model supplied a row.
-- Owner/RLS unchanged: sahool-platform writes the existing tenant-isolated water_ledger.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE water_ledger ADD COLUMN IF NOT EXISTS rain_provenance JSONB;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'water_ledger'::regclass
          AND conname = 'water_ledger_rain_provenance_check'
    ) THEN
        ALTER TABLE water_ledger ADD CONSTRAINT water_ledger_rain_provenance_check
            CHECK (rain_provenance IS NULL OR jsonb_typeof(rain_provenance) = 'object');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'water_ledger'::regclass
          AND conname = 'water_ledger_rain_source_check'
          AND pg_get_constraintdef(oid) LIKE '%model_archive%'
    ) THEN
        ALTER TABLE water_ledger DROP CONSTRAINT IF EXISTS water_ledger_rain_source_check;
        ALTER TABLE water_ledger ADD CONSTRAINT water_ledger_rain_source_check
            CHECK (rain_source IS NULL OR rain_source IN (
                'forecast', 'reanalysis', 'station_observed', 'field_measured', 'observed', 'model_archive'));
    END IF;
END
$$;

COMMENT ON COLUMN water_ledger.rain_provenance IS
    'v299: declared rain identity: schema_version, source, model, source_kind, source_snapshot_id, '
    'valid_date, timezone. NULL means unverified/legacy identity; never infer ERA5 or a gauge from rain_source alone.';
COMMENT ON COLUMN water_ledger.rain_source IS
    'v299: forecast | reanalysis (explicit declared reanalysis model on new writes) | model_archive '
    '(archive blend/unspecified model) | station_observed | field_measured | observed (legacy). '
    'Old labels without rain_provenance remain unverified; NULL means source unknown.';

COMMIT;
