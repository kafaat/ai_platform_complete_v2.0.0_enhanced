-- Keep pre-v339 rows unevaluable. A missing exposure count must never become a zero-risk claim.
BEGIN;
SET LOCAL lock_timeout = '2s';
ALTER TABLE field_weather_overlay
    ADD COLUMN IF NOT EXISTS hours_evaluated integer;
ALTER TABLE field_weather_overlay
    ADD COLUMN IF NOT EXISTS frost_evaluable_hours integer;
ALTER TABLE field_weather_overlay
    ADD COLUMN IF NOT EXISTS heat_evaluable_hours integer;
ALTER TABLE field_weather_overlay
    ADD COLUMN IF NOT EXISTS forecast_source text;
-- The boundary the row was computed for (fields.geometry_version, v134).
ALTER TABLE field_weather_overlay
    ADD COLUMN IF NOT EXISTS geometry_version integer;
COMMIT;
