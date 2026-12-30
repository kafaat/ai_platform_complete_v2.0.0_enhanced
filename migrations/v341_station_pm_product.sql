-- v341. Signed, daily station inputs and their weather-service FAO-56 product.
-- A v1 station export and all legacy weather observations retain a NULL product.
BEGIN;
SET LOCAL lock_timeout = '15s';
ALTER TABLE weather_observations ADD COLUMN IF NOT EXISTS station_pm_product JSONB;
ALTER TABLE weather_observations DROP CONSTRAINT IF EXISTS station_pm_contract;
ALTER TABLE weather_observations ADD CONSTRAINT station_pm_contract CHECK (
    (station_pm_product IS NULL AND source IS DISTINCT FROM 'station_daily_pm_v1')
    OR (station_pm_product IS NOT NULL AND source IS NOT DISTINCT FROM 'station_daily_pm_v1'
        AND station_pm_product @> '{"schema":"station_pm_product.v1"}'::jsonb
        AND jsonb_typeof(station_pm_product->'daily') IS NOT DISTINCT FROM 'object')
);
COMMIT;
