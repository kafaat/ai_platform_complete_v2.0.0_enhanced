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
COMMIT;
