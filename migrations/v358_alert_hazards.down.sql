-- Validate the narrower checks atomically. Refuse rollback if any tenant uses a new value.
BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE public.alerts
    DROP CONSTRAINT IF EXISTS alerts_alert_type_check,
    DROP CONSTRAINT IF EXISTS alerts_severity_check,
    ADD CONSTRAINT alerts_alert_type_check CHECK (alert_type IN (
        'low_moisture', 'heavy_rain', 'disease_risk', 'heat_stress', 'frost_risk',
        'vegetation_stress', 'other'
    )),
    ADD CONSTRAINT alerts_severity_check CHECK (severity IN ('info', 'warning', 'critical'));
ALTER TABLE public.notification_preferences
    DROP CONSTRAINT IF EXISTS notif_pref_min_severity_chk,
    ADD CONSTRAINT notif_pref_min_severity_chk
        CHECK (min_severity IS NULL OR min_severity IN ('info', 'warning', 'critical'));
COMMIT;
