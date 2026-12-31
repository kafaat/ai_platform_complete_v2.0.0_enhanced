-- weather-service commands. Keep creation/registration on the caller's transaction
-- and keep the scheduler out of the tenant registration path. Requires v309.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog, pg_temp;
DO $install$
DECLARE
    principal text;
BEGIN
    PERFORM pg_advisory_xact_lock(343,1);
    IF to_regclass('public.uq_weather_automation_locations_cell_field') IS NULL
       OR NOT EXISTS (SELECT FROM pg_policy WHERE polrelid='public.weather_automation_cache'::regclass
                      AND polname='weather_cache_registration_time')
       OR EXISTS (SELECT FROM pg_class WHERE oid IN ('public.weather_automation_locations'::regclass,
                     'public.weather_automation_cache'::regclass, 'public.fields'::regclass)
                   AND NOT (relrowsecurity AND relforcerowsecurity)) THEN
        RAISE EXCEPTION 'v343 requires v309 and forced tenant isolation';
    END IF;
    FOREACH principal IN ARRAY ARRAY['sahool_weather_registration_owner','sahool_weather_cache_owner'] LOOP
        IF to_regrole(principal) IS NULL THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION',principal);
        END IF;
        IF EXISTS (SELECT FROM pg_roles WHERE rolname=principal AND (rolcanlogin OR rolsuper
                       OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication OR rolinherit))
           OR EXISTS (SELECT FROM pg_auth_members WHERE to_regrole(principal) IN (roleid, member))
           OR has_schema_privilege(principal,'public','CREATE') THEN
            RAISE EXCEPTION 'unexpected weather owner privileges for %',principal;
        END IF;
    END LOOP;
    IF EXISTS (
        SELECT FROM pg_proc WHERE pronamespace='public'::regnamespace AND
           ((proname='weather_register_cell' AND
             (oid IS DISTINCT FROM to_regprocedure('public.weather_register_cell(text,float8,float8,text)')
              OR proowner<>'sahool_weather_registration_owner'::regrole))
           OR (proname='weather_publish_cell' AND
             (oid IS DISTINCT FROM to_regprocedure('public.weather_publish_cell(text,jsonb,timestamptz)')
              OR proowner<>'sahool_weather_cache_owner'::regrole)))
    ) THEN RAISE EXCEPTION 'unexpected weather routine owner or overload'; END IF;
END $install$;

GRANT USAGE, CREATE ON SCHEMA public TO sahool_weather_registration_owner, sahool_weather_cache_owner;
GRANT SELECT(field_id,tenant_id) ON public.fields TO sahool_weather_registration_owner, sahool_weather_cache_owner;
GRANT INSERT(location_key,lat,lon,field_id) ON public.weather_automation_locations TO sahool_weather_registration_owner;
GRANT SELECT(location_key,field_id,registered_at) ON public.weather_automation_locations TO sahool_weather_cache_owner;
GRANT SELECT, INSERT, UPDATE(data_json,fetched_at) ON public.weather_automation_cache TO sahool_weather_cache_owner;

-- The cache owner can target one registered *public* weather cell per call.
-- Explicitly pinned by the function below. A tenant cannot activate this role or
-- widen visibility by setting the same GUC on a platform connection.
DROP POLICY IF EXISTS weather_publisher_registration ON public.weather_automation_locations;
CREATE POLICY weather_publisher_registration ON public.weather_automation_locations
   FOR SELECT TO sahool_weather_cache_owner
   USING (location_key=current_setting('weather.publish_cell',true));
DROP POLICY IF EXISTS weather_publisher_cell ON public.weather_automation_cache;
CREATE POLICY weather_publisher_cell ON public.weather_automation_cache
   TO sahool_weather_cache_owner
   USING (location_key=current_setting('weather.publish_cell',true))
   WITH CHECK (location_key=current_setting('weather.publish_cell',true));
ALTER POLICY weather_cache_worker_insert ON public.weather_automation_cache
   WITH CHECK (current_user='sahool_weather_cache_owner' AND location_key=current_setting('weather.publish_cell',true));
ALTER POLICY weather_cache_worker_update ON public.weather_automation_cache
   USING (current_user='sahool_weather_cache_owner' AND location_key=current_setting('weather.publish_cell',true))
   WITH CHECK (current_user='sahool_weather_cache_owner' AND location_key=current_setting('weather.publish_cell',true));
-- The previous cache row can predate every remaining registration. Only its
-- publisher can replace that row. The v309 visibility boundary stays intact for readers.
ALTER POLICY weather_cache_registration_time ON public.weather_automation_cache USING (
    (current_user='sahool_weather_cache_owner' AND location_key=current_setting('weather.publish_cell',true))
    OR (
       (data_json->>'canonical_state_id' IS NULL OR data_json->>'location_basis'='rounded_cell_v1')
       AND EXISTS (SELECT 1 FROM public.weather_automation_locations l
          WHERE l.location_key=weather_automation_cache.location_key AND l.field_id IS NOT NULL
            AND (l.registered_at IS NULL OR weather_automation_cache.fetched_at >= l.registered_at))
    )
);

SET LOCAL ROLE sahool_weather_registration_owner;
CREATE OR REPLACE FUNCTION public.weather_register_cell(cell text, latitude float8, longitude float8, field text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $body$
DECLARE
    tenant text := nullif(current_setting('app.current_tenant',true),'');
BEGIN
    IF tenant IS NULL OR field IS NULL OR btrim(field)='' OR NOT EXISTS (
        SELECT FROM public.fields f WHERE f.field_id=field AND f.tenant_id::text=tenant
    ) THEN RAISE EXCEPTION 'weather_field_scope_mismatch' USING ERRCODE='42501'; END IF;
    -- The application rounds binary doubles to a thousandth of a degree.
    -- At a half-cell tie, Python's round and PostgreSQL numeric round can differ.
    IF cell IS NULL OR latitude IS NULL OR longitude IS NULL
       OR cell !~ '^-?[0-9]{1,2}[.](0|[0-9]{0,2}[1-9]),-?[0-9]{1,3}[.](0|[0-9]{0,2}[1-9])$'
       OR latitude NOT BETWEEN -90 AND 90 OR longitude NOT BETWEEN -180 AND 180
       OR abs(split_part(cell,',',1)::float8-latitude)>0.0005000000001
       OR abs(split_part(cell,',',2)::float8-longitude)>0.0005000000001
    THEN RAISE EXCEPTION 'invalid_weather_cell' USING ERRCODE='22023'; END IF;
    INSERT INTO public.weather_automation_locations(location_key,lat,lon,field_id)
        VALUES (cell,latitude,longitude,field) ON CONFLICT DO NOTHING;
    RETURN FOUND;
END $body$;
REVOKE ALL ON FUNCTION public.weather_register_cell(text,float8,float8,text) FROM PUBLIC;
RESET ROLE;

SET LOCAL ROLE sahool_weather_cache_owner;
CREATE OR REPLACE FUNCTION public.weather_publish_cell(cell text, payload jsonb, fetched timestamptz)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp
AS $body$
DECLARE
    previous text := coalesce(current_setting('weather.publish_cell',true),'');
    changed boolean;
BEGIN
    -- Only the dedicated background job can submit a cell. A tenant caller
    -- granted EXECUTE by a later broad bootstrap still cannot publish weather.
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname=session_user AND rolbypassrls AND NOT rolsuper)
       OR nullif(current_setting('app.current_tenant',true),'') IS NOT NULL THEN
       RAISE EXCEPTION 'weather_scheduler_required' USING ERRCODE='42501';
    END IF;
    IF cell IS NULL OR length(cell)>40 OR fetched IS NULL OR NOT isfinite(fetched)
       OR fetched>clock_timestamp() OR jsonb_typeof(payload) IS DISTINCT FROM 'object'
       OR octet_length(payload::text)>32768
       OR payload->>'source' IS DISTINCT FROM 'weather-service'
       OR payload->>'location_basis' IS DISTINCT FROM 'rounded_cell_v1'
       OR (payload - ARRAY['source','location_basis','temperature_c','humidity_pct','wind_speed_ms',
          'precipitation_mm','cloud_cover_pct','weather_code','weather_ar','timestamp','valid_time',
          'observed_at','observed_at_epoch','quality_status','missing_fields','limitations','canonical_state_id']) <> '{}'::jsonb
       OR EXISTS (SELECT FROM jsonb_each(payload) e WHERE
            CASE WHEN e.key IN ('missing_fields','limitations') THEN
                jsonb_typeof(e.value)<>'array' OR jsonb_path_exists(e.value,'$[*] ? (@.type() != "string")')
            WHEN e.key IN ('temperature_c','humidity_pct','wind_speed_ms','precipitation_mm',
                           'cloud_cover_pct','weather_code','observed_at_epoch')
                THEN jsonb_typeof(e.value) NOT IN ('number','null')
            ELSE jsonb_typeof(e.value) NOT IN ('string','null') END)
    THEN RAISE EXCEPTION 'invalid_weather_payload' USING ERRCODE='22023'; END IF;
    PERFORM set_config('weather.publish_cell',cell,true);
    IF NOT EXISTS (SELECT FROM public.weather_automation_locations l
                   WHERE l.location_key=cell AND (l.registered_at IS NULL OR l.registered_at<=fetched)) THEN
       RAISE EXCEPTION 'weather_cell_unregistered' USING ERRCODE='42501';
    END IF;
    INSERT INTO public.weather_automation_cache AS c(location_key,data_json,fetched_at)
        VALUES (cell,payload,fetched)
        ON CONFLICT (location_key) DO UPDATE SET
          data_json=EXCLUDED.data_json, fetched_at=EXCLUDED.fetched_at
        WHERE c.fetched_at IS NULL OR EXCLUDED.fetched_at>c.fetched_at;
    changed := FOUND;
    IF NOT changed AND EXISTS (SELECT FROM public.weather_automation_cache c WHERE c.location_key=cell
               AND c.fetched_at=fetched AND c.data_json IS DISTINCT FROM payload) THEN
        RAISE EXCEPTION 'weather_cache_identity_conflict' USING ERRCODE='22023';
    END IF;
    PERFORM set_config('weather.publish_cell',previous,true);
    RETURN changed;
END $body$;
REVOKE ALL ON FUNCTION public.weather_publish_cell(text,jsonb,timestamptz) FROM PUBLIC;
RESET ROLE;

REVOKE CREATE ON SCHEMA public FROM sahool_weather_registration_owner,sahool_weather_cache_owner;
DO $acl$
DECLARE
    principal text;
    relation_name text;
BEGIN
    FOR principal IN SELECT rolname FROM pg_roles
                     WHERE rolname IN ('sahool_app','sahool_jobs','sahool_platform','sahool_platform_jobs')
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION public.weather_register_cell(text,float8,float8,text),
                           public.weather_publish_cell(text,jsonb,timestamptz) FROM %I',principal);
        FOREACH relation_name IN ARRAY ARRAY['public.weather_automation_locations','public.weather_automation_cache'] LOOP
            EXECUTE format('REVOKE INSERT,UPDATE,DELETE,TRUNCATE ON %s FROM %I',relation_name,principal);
            IF has_table_privilege(principal,relation_name,'INSERT,UPDATE,DELETE,TRUNCATE')
               OR has_any_column_privilege(principal,relation_name,'INSERT,UPDATE') THEN
                RAISE EXCEPTION 'effective weather write remains for % on %',principal,relation_name;
            END IF;
        END LOOP;
        IF principal='sahool_platform' THEN
            GRANT EXECUTE ON FUNCTION public.weather_register_cell(text,float8,float8,text) TO sahool_platform;
        ELSIF principal='sahool_platform_jobs' THEN
            GRANT EXECUTE ON FUNCTION public.weather_publish_cell(text,jsonb,timestamptz) TO sahool_platform_jobs;
        END IF;
    END LOOP;
END $acl$;
COMMIT;
