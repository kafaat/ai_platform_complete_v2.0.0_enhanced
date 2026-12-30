-- Refuse rollback if it would discard authenticated station input.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid='weather_observations'::regclass
            AND attname='station_pm_product' AND NOT attisdropped
    ) THEN
        LOCK TABLE weather_observations IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM weather_observations WHERE station_pm_product IS NOT NULL) THEN
            RAISE EXCEPTION 'v341 rollback refused: station products exist';
        END IF;
        ALTER TABLE weather_observations DROP CONSTRAINT IF EXISTS station_pm_contract;
        ALTER TABLE weather_observations DROP COLUMN station_pm_product;
    END IF;
END $$;
COMMIT;
