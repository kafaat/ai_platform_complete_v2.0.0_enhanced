-- Optional evidence only. Legacy score rows have unknown denominators.
BEGIN;
SET LOCAL lock_timeout='5s';
ALTER TABLE public.field_weather_overlay
    ADD COLUMN IF NOT EXISTS forecast_evidence jsonb;
DO $install$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_attribute
       WHERE attrelid='public.field_weather_overlay'::regclass
         AND attname='forecast_evidence' AND atttypid='jsonb'::regtype AND NOT attisdropped) THEN
        RAISE EXCEPTION 'unexpected overlay evidence column';
    END IF;
END $install$;
COMMENT ON COLUMN public.field_weather_overlay.forecast_evidence IS
    'Verified signed hourly source, field geometry fingerprint and measured thermal denominators. NULL for unverified legacy rows.';
COMMIT;
