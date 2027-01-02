BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
LOCK TABLE public.iot_devices,public.device_telemetry IN ACCESS EXCLUSIVE MODE;
DO $preserve$
BEGIN
    IF EXISTS (SELECT FROM public.iot_devices WHERE metadata ? 'telemetry_binding')
       OR EXISTS (SELECT FROM public.device_telemetry d WHERE to_jsonb(d)->>'sensor_context' IS NOT NULL) THEN
        RAISE EXCEPTION 'Cannot remove recorded device installations or measurements';
    END IF;
END $preserve$;
DROP FUNCTION IF EXISTS public.actuator_device_batch(uuid,text,jsonb);
REVOKE SELECT(metadata), UPDATE(metadata) ON public.iot_devices FROM sahool_device_intake_owner;
ALTER TABLE public.device_telemetry DROP COLUMN IF EXISTS sensor_context;
COMMIT;
