-- v346. Device registry + raw receipt. No actuator controls or soil acceptance.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $install$
BEGIN
    PERFORM pg_advisory_xact_lock(346, 1);
    IF to_regrole('sahool_r27_call_platform') IS NULL THEN
        RAISE EXCEPTION 'v346 requires v307 platform caller';
    END IF;
    IF to_regrole('sahool_device_intake_owner') IS NULL THEN
        CREATE ROLE sahool_device_intake_owner NOLOGIN NOINHERIT NOSUPERUSER
            NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='sahool_device_intake_owner'
                AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole
                     OR rolcreatedb OR rolreplication OR rolinherit))
       OR EXISTS (SELECT FROM pg_auth_members
                  WHERE 'sahool_device_intake_owner'::regrole IN (roleid,member))
       OR has_schema_privilege('sahool_device_intake_owner','public','CREATE') THEN
        RAISE EXCEPTION 'unexpected privileges on device owner';
    END IF;
    IF EXISTS (SELECT FROM pg_proc WHERE proname='actuator_device_command'
               AND pronamespace='public'::regnamespace
               AND (proowner <> 'sahool_device_intake_owner'::regrole
                   OR oid IS DISTINCT FROM to_regprocedure('public.actuator_device_command(uuid,text,jsonb)'))) THEN
        RAISE EXCEPTION 'unexpected device routine owner or overload';
    END IF;
END $install$;

GRANT USAGE,CREATE ON SCHEMA public TO sahool_device_intake_owner;
GRANT SELECT(tenant_id,field_id,farm_id) ON public.fields TO sahool_device_intake_owner;
GRANT SELECT(tenant_id,user_id,farm_id,is_active) ON public.farm_access_grants TO sahool_device_intake_owner;
GRANT SELECT(device_id,tenant_id,field_id,last_seen_at) ON public.iot_devices TO sahool_device_intake_owner;
GRANT SELECT(tenant_id,device_id,field_id,measurement_key,measurement_digest,recorded_at,received_at)
      ON public.device_telemetry TO sahool_device_intake_owner;
GRANT INSERT(device_id,tenant_id,name,type,field_id,firmware_version),
      UPDATE(last_seen_at,status) ON public.iot_devices TO sahool_device_intake_owner;
GRANT INSERT, UPDATE(field_id) ON public.device_telemetry TO sahool_device_intake_owner;
GRANT USAGE ON SEQUENCE public.device_telemetry_telemetry_id_seq TO sahool_device_intake_owner;

SET LOCAL ROLE sahool_device_intake_owner;
CREATE OR REPLACE FUNCTION public.actuator_device_command(t uuid, kind text, p jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $body$
DECLARE
    device text := p->>'device_id';
    fid text := p->>'field_id';
    current_field text;
    observed timestamptz;
    receipt timestamptz;
    kept_field text;
    identity_key text := p->>'measurement_key';
    fingerprint text := p->>'measurement_digest';
    original_key text := identity_key;
    replay boolean := false;
    conflict boolean := false;
BEGIN
    IF t IS NULL OR current_setting('role') IS DISTINCT FROM 'sahool_r27_call_platform'
       OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
       OR coalesce(nullif(current_setting('app.tenant_id',true),''),t::text) <> t::text
       OR jsonb_typeof(p) IS DISTINCT FROM 'object'
       OR p->>'tenant_id' IS DISTINCT FROM t::text OR NOT (p ? 'field_id')
       OR NOT row_security_active('public.iot_devices'::regclass)
       OR NOT row_security_active('public.device_telemetry'::regclass)
       OR NOT row_security_active('public.fields'::regclass) THEN
        RAISE EXCEPTION 'device scope mismatch' USING ERRCODE='42501';
    END IF;
    IF (fid IS NOT NULL AND NOT EXISTS (
           SELECT FROM public.fields WHERE field_id=fid AND tenant_id=t))
       OR public.sc_field_writable(fid) IS NOT TRUE THEN
        RAISE EXCEPTION 'unknown device field' USING ERRCODE='P0002';
    END IF;
    IF kind='register' THEN
        IF device !~ '^dev_[0-9a-f]{12}$' OR nullif(btrim(p->>'name'),'') IS NULL THEN
            RAISE EXCEPTION 'invalid device' USING ERRCODE='22023';
        END IF;
        INSERT INTO public.iot_devices (device_id,tenant_id,name,type,field_id,firmware_version)
        VALUES (device,t,p->>'name',p->>'type',fid,p->>'firmware_version');
        RETURN jsonb_build_object('device_id',device);
    ELSIF kind IS DISTINCT FROM 'reading' THEN
        RAISE EXCEPTION 'unknown device command' USING ERRCODE='22023';
    END IF;
    -- Serialize a retry or reassignment with its first receipt and heartbeat.
    SELECT field_id INTO current_field FROM public.iot_devices
     WHERE tenant_id=t AND device_id=device FOR UPDATE;
    IF NOT FOUND OR current_field IS DISTINCT FROM fid THEN
        RAISE EXCEPTION 'device assignment changed' USING ERRCODE='P0002';
    END IF;
    observed := (p->>'recorded_at')::timestamptz;
    receipt := (p->>'received_at')::timestamptz;
    IF observed IS NULL OR receipt IS NULL OR NOT isfinite(observed) OR NOT isfinite(receipt)
       OR observed > receipt + interval '60 seconds' OR receipt > clock_timestamp() + interval '60 seconds'
       OR nullif(identity_key,'') IS NULL OR nullif(fingerprint,'') IS NULL
       OR jsonb_typeof(p->'value') IS DISTINCT FROM 'number'
       OR jsonb_typeof(p->'recorded_at_declared') IS DISTINCT FROM 'boolean' THEN
        RAISE EXCEPTION 'invalid device reading' USING ERRCODE='22023';
    END IF;
    LOOP
        INSERT INTO public.device_telemetry
            (tenant_id,device_id,sensor_type,value,unit,recorded_at,received_at,
             depth_from_cm,depth_to_cm,calibration_id,channel_id,message_id,
             recorded_at_declared,measurement_key,measurement_digest,field_id)
        VALUES (t,device,p->>'sensor_type',(p->>'value')::numeric,p->>'unit',observed,receipt,
                (p->>'depth_from_cm')::numeric,(p->>'depth_to_cm')::numeric,p->>'calibration_id',
                p->>'channel_id',p->>'message_id',(p->>'recorded_at_declared')::boolean,
                identity_key,fingerprint,fid)
        ON CONFLICT (tenant_id, device_id, measurement_key)
        WHERE measurement_key IS NOT NULL DO NOTHING;
        IF FOUND THEN
            kept_field := fid;
            EXIT;
        END IF;
        UPDATE public.device_telemetry SET field_id=coalesce(field_id,fid)
         WHERE tenant_id=t AND device_id=device AND measurement_key=identity_key
            AND measurement_digest=fingerprint
         RETURNING recorded_at,received_at,field_id INTO observed,receipt,kept_field;
        IF FOUND THEN
            replay := true;
            IF public.sc_field_writable(kept_field) IS NOT TRUE THEN
                RAISE EXCEPTION 'unavailable original field' USING ERRCODE='P0002';
            END IF;
            EXIT;
        END IF;
        -- A different value keeps separate evidence. Never forward it as the original.
        IF conflict OR nullif(p->>'conflict_key','') IS NULL OR p->>'conflict_key'=original_key THEN
            RAISE EXCEPTION 'measurement conflict' USING ERRCODE='23505';
        END IF;
        conflict := true;
        identity_key := p->>'conflict_key';
        observed := (p->>'recorded_at')::timestamptz;
        receipt := (p->>'received_at')::timestamptz;
    END LOOP;
    IF NOT replay AND observed >= receipt - interval '15 minutes' THEN
        UPDATE public.iot_devices SET last_seen_at=greatest(last_seen_at,receipt), status='online'
        WHERE tenant_id=t AND device_id=device;
    END IF;
    RETURN jsonb_build_object('device_id',device,'duplicate',replay,'conflict',conflict,
             'recorded_at',observed,'received_at',receipt,'field_id',kept_field);
END
$body$;
REVOKE ALL ON FUNCTION public.actuator_device_command(uuid,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.actuator_device_command(uuid,text,jsonb) TO sahool_r27_call_platform;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_device_intake_owner;
DO $verify$
BEGIN
    IF EXISTS (
        SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
         WHERE p.oid='public.actuator_device_command(uuid,text,jsonb)'::regprocedure
           AND (a.grantee NOT IN ('sahool_device_intake_owner'::regrole,
                                  'sahool_r27_call_platform'::regrole) OR a.is_grantable)
    ) THEN
        RAISE EXCEPTION 'unexpected device command grant';
    END IF;
END $verify$;
COMMIT;
