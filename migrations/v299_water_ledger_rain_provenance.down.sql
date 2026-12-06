-- Roll back the writer first. Refuse to discard recorded provenance or collapse model_archive
-- into reanalysis/observed. Export/resolve affected records before explicitly retrying rollback.
BEGIN;
SET LOCAL lock_timeout = '15s';

DO $$
DECLARE
    has_evidence boolean := false;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)
    ) AND EXISTS (
        SELECT 1 FROM pg_class WHERE oid = 'water_ledger'::regclass AND relrowsecurity
    ) THEN
        RAISE EXCEPTION 'v299 rollback requires the migration owner with visibility past RLS';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'water_ledger'::regclass
          AND attname = 'rain_provenance' AND NOT attisdropped
    ) THEN
        EXECUTE 'SELECT EXISTS (SELECT 1 FROM water_ledger WHERE rain_provenance IS NOT NULL)'
            INTO has_evidence;
    END IF;
    IF has_evidence OR EXISTS (SELECT 1 FROM water_ledger WHERE rain_source = 'model_archive') THEN
        RAISE EXCEPTION 'v299 rollback refused: rain provenance/model_archive rows would lose their identity';
    END IF;
END
$$;

ALTER TABLE water_ledger DROP CONSTRAINT IF EXISTS water_ledger_rain_provenance_check;
ALTER TABLE water_ledger DROP COLUMN IF EXISTS rain_provenance;
ALTER TABLE water_ledger DROP CONSTRAINT IF EXISTS water_ledger_rain_source_check;
ALTER TABLE water_ledger ADD CONSTRAINT water_ledger_rain_source_check
    CHECK (rain_source IS NULL OR rain_source IN (
        'forecast', 'reanalysis', 'station_observed', 'field_measured', 'observed'));
COMMENT ON COLUMN water_ledger.rain_source IS
    'v285 labels: forecast | reanalysis | station_observed | field_measured | observed (legacy); model provenance unavailable.';

COMMIT;
