BEGIN;
SET LOCAL lock_timeout = '2s';
LOCK TABLE field_weather_overlay IN ACCESS EXCLUSIVE MODE;
SET LOCAL row_security = off;
DO $$
BEGIN
    IF EXISTS (SELECT FROM field_weather_overlay o WHERE
        to_jsonb(o)->>'hours_evaluated' IS NOT NULL OR to_jsonb(o)->>'forecast_source' IS NOT NULL
        OR to_jsonb(o)->>'field_geometry_version' IS NOT NULL
        OR to_jsonb(o)->>'heat_evaluable_hours' IS NOT NULL OR to_jsonb(o)->>'frost_evaluable_hours' IS NOT NULL)
    THEN RAISE EXCEPTION 'Rollback would discard weather evidence'; END IF;
END $$;
ALTER TABLE field_weather_overlay
    DROP COLUMN IF EXISTS hours_evaluated,
    DROP COLUMN IF EXISTS frost_evaluable_hours,
    DROP COLUMN IF EXISTS heat_evaluable_hours,
    DROP COLUMN IF EXISTS field_geometry_version,
    DROP COLUMN IF EXISTS forecast_source;
COMMIT;
