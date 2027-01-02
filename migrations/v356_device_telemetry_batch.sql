-- A single device per batch. v346 remains the registration and single reading owner.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $install$
BEGIN
    PERFORM pg_advisory_xact_lock(356, 1);
    IF NOT EXISTS (
        SELECT FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner
        WHERE p.oid='public.actuator_device_command(uuid,text,jsonb)'::regprocedure
          AND r.rolname='sahool_device_intake_owner' AND p.prosecdef
          AND NOT (r.rolcanlogin OR r.rolsuper OR r.rolbypassrls OR r.rolcreaterole
                   OR r.rolcreatedb OR r.rolreplication OR r.rolinherit))
       OR EXISTS (SELECT FROM pg_auth_members
                  WHERE 'sahool_device_intake_owner'::regrole IN (roleid,member))
       OR has_schema_privilege('sahool_device_intake_owner','public','CREATE')
       OR EXISTS (SELECT FROM pg_proc WHERE proname='actuator_device_batch'
                  AND pronamespace='public'::regnamespace
                  AND (proowner <> 'sahool_device_intake_owner'::regrole
                    OR oid IS DISTINCT FROM to_regprocedure('public.actuator_device_batch(uuid,text,jsonb)'))) THEN
        RAISE EXCEPTION 'unexpected device owner or procedure';
    END IF;
END $install$;

ALTER TABLE public.device_telemetry ADD COLUMN IF NOT EXISTS sensor_context jsonb;
GRANT USAGE,CREATE ON SCHEMA public TO sahool_device_intake_owner;
GRANT SELECT(metadata), UPDATE(metadata) ON public.iot_devices TO sahool_device_intake_owner;

SET LOCAL ROLE sahool_device_intake_owner;
CREATE OR REPLACE FUNCTION public.actuator_device_batch(t uuid, kind text, p jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $body$
DECLARE
    device text := p->>'device_id';
    fid text := p->>'field_id';
    installation jsonb;
    receipt timestamptz;
    n int;
    added int;
    valid int;
    newest timestamptz;
    matched int;
    prior jsonb;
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
    IF kind='register_bound' THEN
        IF fid IS NULL OR num_nonnulls(p->>'outlet_id',p->>'tree_id') <> 1
           OR nullif(btrim(coalesce(p->>'outlet_id',p->>'tree_id')),'') IS NULL
           OR (p->>'channel_max_cm' IS NOT NULL AND
                (p->>'outlet_id' IS NULL OR jsonb_typeof(p->'channel_max_cm') <> 'number'
                 OR (p->>'channel_max_cm')::numeric <= 0)) THEN
            RAISE EXCEPTION 'invalid installation' USING ERRCODE='22023';
        END IF;
        PERFORM public.actuator_device_command(t,'register',p);
        installation := jsonb_strip_nulls(jsonb_build_object('field_id',fid,
            'outlet_id',p->>'outlet_id','tree_id',p->>'tree_id','channel_max_cm',p->'channel_max_cm'));
        UPDATE public.iot_devices SET metadata=jsonb_set(metadata,'{telemetry_binding}',installation)
         WHERE tenant_id=t AND device_id=device AND field_id=fid;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'installation failed' USING ERRCODE='P0002';
        END IF;
        RETURN jsonb_build_object('device_id',device,'binding',installation);
    END IF;
    IF kind IS DISTINCT FROM 'batch' OR jsonb_typeof(p->'readings') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'invalid device batch' USING ERRCODE='22023';
    END IF;
    n := jsonb_array_length(p->'readings');
    receipt := (p->>'received_at')::timestamptz;
    IF n NOT BETWEEN 1 AND 1000 OR receipt IS NULL OR NOT isfinite(receipt)
       OR receipt > clock_timestamp() + interval '60 seconds' THEN
        RAISE EXCEPTION 'invalid device batch' USING ERRCODE='22023';
    END IF;
    IF (fid IS NOT NULL AND NOT EXISTS (
           SELECT FROM public.fields WHERE field_id=fid AND tenant_id=t))
       OR public.sc_field_writable(fid) IS NOT TRUE THEN
        RAISE EXCEPTION 'unknown device field' USING ERRCODE='P0002';
    END IF;
    -- Serialize assignment, single readings, batch retries and heartbeat on the same row.
    -- NO KEY UPDATE also excludes reassignment/other writers without blocking
    -- the foreign-key KEY SHARE checks for this device's telemetry.
    SELECT metadata->'telemetry_binding' INTO installation FROM public.iot_devices
     WHERE tenant_id=t AND device_id=device AND field_id IS NOT DISTINCT FROM fid FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'device assignment changed' USING ERRCODE='P0002';
    END IF;

    WITH checked AS (
        SELECT r.* FROM jsonb_to_recordset(p->'readings') AS r(
            sensor_type text, value numeric, unit text, recorded_at timestamptz,
            depth_from_cm numeric, depth_to_cm numeric, calibration_id text, channel_id text,
            message_id text, measurement_key text, measurement_digest text, sensor_context jsonb)
         WHERE isfinite(recorded_at) AND recorded_at <= receipt + interval '60 seconds'
           AND value = round(value,4) AND abs(value) < 1e12
           AND nullif(btrim(sensor_type),'') IS NOT NULL
           AND length(measurement_key)=52 AND length(measurement_digest)=64
           AND ((depth_from_cm IS NULL AND depth_to_cm IS NULL) OR
                (depth_from_cm >= 0 AND depth_to_cm > depth_from_cm))
           AND CASE
               WHEN sensor_type IN ('channel_level','gate_position') THEN
                   fid=installation->>'field_id' AND sensor_context->>'outlet_id'=installation->>'outlet_id'
                   AND ((sensor_type='gate_position' AND unit='%' AND value BETWEEN 0 AND 100)
                     OR (sensor_type='channel_level' AND unit='cm'
                         AND value BETWEEN 0 AND (installation->>'channel_max_cm')::numeric))
               WHEN sensor_type IN ('sap_flow','fruit_diameter') THEN
                   fid=installation->>'field_id' AND sensor_context->>'tree_id'=installation->>'tree_id'
                   AND nullif(btrim(sensor_context->>'stage'),'') IS NOT NULL
                   AND ((sensor_type='sap_flow' AND unit='L/h' AND value>=0)
                     OR (sensor_type='fruit_diameter' AND unit='mm' AND value>0
                         AND nullif(btrim(sensor_context->>'fruit_id'),'') IS NOT NULL))
               ELSE sensor_context IS NULL
           END
    ), written AS (
        INSERT INTO public.device_telemetry
            (tenant_id,device_id,sensor_type,value,unit,recorded_at,received_at,
             depth_from_cm,depth_to_cm,calibration_id,channel_id,message_id,
             recorded_at_declared,measurement_key,measurement_digest,field_id,sensor_context)
        SELECT t,device,sensor_type,value,unit,recorded_at,receipt,
               depth_from_cm,depth_to_cm,calibration_id,channel_id,message_id,
               true,measurement_key,measurement_digest,fid,sensor_context
          FROM checked
        ON CONFLICT (tenant_id,device_id,measurement_key)
        WHERE measurement_key IS NOT NULL DO NOTHING
        RETURNING recorded_at
    )
    SELECT (SELECT count(*) FROM checked),count(*),max(recorded_at)
      INTO valid,added,newest FROM written;
    IF valid <> n THEN
        RAISE EXCEPTION 'invalid device reading or installation' USING ERRCODE='22023';
    END IF;
    -- Only replays pay for a second lookup. A changed value or field aborts the
    -- whole batch, including new rows. Never forward another field's evidence.
    IF added < n THEN
        SELECT count(*), jsonb_object_agg(d.measurement_key,d.received_at)
          INTO matched,prior
          FROM jsonb_to_recordset(p->'readings') AS r(measurement_key text, measurement_digest text)
          JOIN public.device_telemetry d ON d.tenant_id=t AND d.device_id=device
           AND d.measurement_key=r.measurement_key AND d.measurement_digest=r.measurement_digest
           AND d.field_id IS NOT DISTINCT FROM fid;
        IF matched <> n THEN
            RAISE EXCEPTION 'measurement conflict' USING ERRCODE='23505';
        END IF;
    END IF;
    IF newest >= receipt - interval '15 minutes' THEN
        UPDATE public.iot_devices SET last_seen_at=greatest(last_seen_at,receipt),status='online'
         WHERE tenant_id=t AND device_id=device;
    END IF;
    RETURN jsonb_build_object('device_id',device,'inserted',added,'received',prior);
END
$body$;
REVOKE ALL ON FUNCTION public.actuator_device_batch(uuid,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.actuator_device_batch(uuid,text,jsonb) TO sahool_r27_call_platform;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_device_intake_owner;
DO $verify$
BEGIN
    IF EXISTS (
        SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
         WHERE p.oid='public.actuator_device_batch(uuid,text,jsonb)'::regprocedure
           AND (a.grantee NOT IN ('sahool_device_intake_owner'::regrole,
                                  'sahool_r27_call_platform'::regrole) OR a.is_grantable)
    ) THEN
        RAISE EXCEPTION 'unexpected device batch grant';
    END IF;
END $verify$;
COMMIT;
