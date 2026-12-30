-- Revert both commands and restore the v309 access boundary. Weather rows,
-- signatures and observations are never deleted. Do not guess prior ACLs.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $rollback$
BEGIN
    PERFORM pg_advisory_xact_lock(343,1);
    IF EXISTS (SELECT FROM pg_proc WHERE
          (oid=to_regprocedure('public.weather_register_cell(text,float8,float8,text)')
           AND proowner IS DISTINCT FROM to_regrole('sahool_weather_registration_owner'))
       OR (oid=to_regprocedure('public.weather_publish_cell(text,jsonb,timestamptz)')
           AND proowner IS DISTINCT FROM to_regrole('sahool_weather_cache_owner'))) THEN
        RAISE EXCEPTION 'unexpected weather command owner';
    END IF;
    DROP FUNCTION IF EXISTS public.weather_register_cell(text,float8,float8,text);
    DROP FUNCTION IF EXISTS public.weather_publish_cell(text,jsonb,timestamptz);
    DROP POLICY IF EXISTS weather_publisher_registration ON public.weather_automation_locations;
    DROP POLICY IF EXISTS weather_publisher_cell ON public.weather_automation_cache;
    ALTER POLICY weather_cache_worker_insert ON public.weather_automation_cache WITH CHECK (false);
    ALTER POLICY weather_cache_worker_update ON public.weather_automation_cache USING (false) WITH CHECK (false);
    ALTER POLICY weather_cache_registration_time ON public.weather_automation_cache USING (
       (data_json->>'canonical_state_id' IS NULL OR data_json->>'location_basis'='rounded_cell_v1')
       AND EXISTS (SELECT 1 FROM public.weather_automation_locations l
          WHERE l.location_key=weather_automation_cache.location_key AND l.field_id IS NOT NULL
            AND (l.registered_at IS NULL OR weather_automation_cache.fetched_at >= l.registered_at))
    );
    IF to_regrole('sahool_weather_registration_owner') IS NOT NULL THEN
        REVOKE INSERT(location_key,lat,lon,field_id) ON public.weather_automation_locations FROM sahool_weather_registration_owner;
        REVOKE SELECT(field_id,tenant_id) ON public.fields FROM sahool_weather_registration_owner;
        REVOKE USAGE ON SCHEMA public FROM sahool_weather_registration_owner;
    END IF;
    IF to_regrole('sahool_weather_cache_owner') IS NOT NULL THEN
        REVOKE SELECT, INSERT, UPDATE(data_json,fetched_at) ON public.weather_automation_cache FROM sahool_weather_cache_owner;
        REVOKE SELECT(location_key,field_id,registered_at) ON public.weather_automation_locations FROM sahool_weather_cache_owner;
        REVOKE SELECT(field_id,tenant_id) ON public.fields FROM sahool_weather_cache_owner;
        REVOKE USAGE ON SCHEMA public FROM sahool_weather_cache_owner;
    END IF;
END $rollback$;
COMMIT;
