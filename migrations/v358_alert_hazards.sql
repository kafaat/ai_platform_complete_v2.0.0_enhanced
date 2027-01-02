-- Add advisory watches without remapping existing warnings or changing user defaults.
BEGIN;
SET LOCAL lock_timeout = '3s';
DO $migration$
BEGIN
    -- Supersets of the v36/v38 checks. No table scans on rollout or manifest replay.
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'public.alerts'::regclass
          AND conname = 'alerts_alert_type_check'
          AND pg_get_constraintdef(oid) LIKE '%''drought_risk''%'
          AND pg_get_constraintdef(oid) LIKE '%''flood_risk''%'
    ) THEN
        ALTER TABLE public.alerts
            DROP CONSTRAINT IF EXISTS alerts_alert_type_check,
            ADD CONSTRAINT alerts_alert_type_check CHECK (alert_type IN (
                'low_moisture', 'heavy_rain', 'disease_risk', 'heat_stress', 'frost_risk',
                'vegetation_stress', 'drought_risk', 'flood_risk', 'other'
            )) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'public.alerts'::regclass
          AND conname = 'alerts_severity_check' AND pg_get_constraintdef(oid) LIKE '%''watch''%'
    ) THEN
        ALTER TABLE public.alerts
            DROP CONSTRAINT IF EXISTS alerts_severity_check,
            ADD CONSTRAINT alerts_severity_check
                CHECK (severity IN ('info', 'watch', 'warning', 'critical')) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'public.notification_preferences'::regclass
          AND conname = 'notif_pref_min_severity_chk' AND pg_get_constraintdef(oid) LIKE '%''watch''%'
    ) THEN
        ALTER TABLE public.notification_preferences
            DROP CONSTRAINT IF EXISTS notif_pref_min_severity_chk,
            ADD CONSTRAINT notif_pref_min_severity_chk CHECK (
                min_severity IS NULL OR min_severity IN ('info', 'watch', 'warning', 'critical')
            ) NOT VALID;
    END IF;
END $migration$;
COMMIT;
