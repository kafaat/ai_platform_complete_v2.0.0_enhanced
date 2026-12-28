-- Only roll back before accepting enriched telemetry. Retain the data if any exists.
-- Lock through DROP so a writer cannot insert an enriched row after the check.
DO $$
BEGIN
    LOCK TABLE device_telemetry IN ACCESS EXCLUSIVE MODE;
    PERFORM set_config('row_security','off',true);
    -- Missing keys allow a repeated rollback. A false clock flag or zero depth
    -- still carries evidence, even on partial imports without a measurement key.
    IF EXISTS (
        SELECT FROM device_telemetry AS t
        WHERE jsonb_strip_nulls(to_jsonb(t)) ?| ARRAY[
            'depth_from_cm', 'depth_to_cm', 'channel_id', 'calibration_id',
            'message_id', 'recorded_at_declared', 'measurement_key', 'measurement_digest',
            'field_id'
        ]
    ) THEN
        RAISE EXCEPTION 'Cannot remove recorded measurement identities';
    END IF;
    ALTER TABLE device_telemetry
        DROP COLUMN IF EXISTS field_id,
        DROP COLUMN IF EXISTS measurement_digest,
        DROP COLUMN IF EXISTS measurement_key,
        DROP COLUMN IF EXISTS recorded_at_declared,
        DROP COLUMN IF EXISTS message_id,
        DROP COLUMN IF EXISTS calibration_id,
        DROP COLUMN IF EXISTS channel_id,
        DROP COLUMN IF EXISTS depth_to_cm,
        DROP COLUMN IF EXISTS depth_from_cm;
END $$;
