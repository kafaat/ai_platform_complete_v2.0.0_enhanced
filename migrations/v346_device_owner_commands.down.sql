-- Retire the commands without deleting any device records or another database's role.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $rollback$
BEGIN
  IF to_regrole('sahool_device_intake_owner') IS NULL THEN RETURN; END IF;
  IF EXISTS (SELECT FROM pg_proc WHERE oid=to_regprocedure('public.actuator_device_command(uuid,text,jsonb)')
             AND proowner <> 'sahool_device_intake_owner'::regrole) THEN
    RAISE EXCEPTION 'unexpected device command owner';
  END IF;
  DROP FUNCTION IF EXISTS public.actuator_device_command(uuid,text,jsonb);
  REVOKE ALL ON public.iot_devices,public.device_telemetry,public.fields,public.farm_access_grants
    FROM sahool_device_intake_owner;
  REVOKE ALL ON SEQUENCE public.device_telemetry_telemetry_id_seq FROM sahool_device_intake_owner;
  REVOKE USAGE ON SCHEMA public FROM sahool_device_intake_owner;
END $rollback$;
COMMIT;
