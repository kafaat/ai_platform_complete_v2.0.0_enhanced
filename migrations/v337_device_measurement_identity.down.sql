-- Only roll back before accepting enriched telemetry. Retain the data if any exists.
DO $$
BEGIN
    PERFORM set_config('row_security','off',true);
    IF EXISTS (SELECT FROM device_telemetry WHERE recorded_at_declared IS NOT NULL) THEN
        RAISE EXCEPTION 'Cannot remove recorded measurement identities';
    END IF;
END $$;
ALTER TABLE device_telemetry
    DROP COLUMN IF EXISTS measurement_digest,
    DROP COLUMN IF EXISTS measurement_key,
    DROP COLUMN IF EXISTS recorded_at_declared,
    DROP COLUMN IF EXISTS message_id,
    DROP COLUMN IF EXISTS calibration_id,
    DROP COLUMN IF EXISTS channel_id,
    DROP COLUMN IF EXISTS depth_to_cm,
    DROP COLUMN IF EXISTS depth_from_cm;
