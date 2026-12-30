BEGIN;
SET LOCAL row_security = off;
SET LOCAL lock_timeout='5s';
LOCK TABLE public.field_weather_overlay IN ACCESS EXCLUSIVE MODE;
DO $rollback$
BEGIN
    IF EXISTS (SELECT FROM public.field_weather_overlay f
                WHERE to_jsonb(f)->>'forecast_evidence' IS NOT NULL) THEN
        RAISE EXCEPTION 'refusing to remove recorded forecast evidence';
    END IF;
END $rollback$;
ALTER TABLE public.field_weather_overlay DROP COLUMN IF EXISTS forecast_evidence;
COMMIT;
