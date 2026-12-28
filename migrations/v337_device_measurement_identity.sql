-- v337. Existing v24 rows have no recoverable probe/clock metadata.
-- Keep it NULL, including the key (a historical timestamp may be a receipt).
ALTER TABLE device_telemetry
    ADD COLUMN IF NOT EXISTS depth_from_cm numeric(8,2);
ALTER TABLE device_telemetry
    ADD COLUMN IF NOT EXISTS depth_to_cm numeric(8,2);
ALTER TABLE device_telemetry
    ADD COLUMN IF NOT EXISTS channel_id varchar(64);
ALTER TABLE device_telemetry
    ADD COLUMN IF NOT EXISTS calibration_id varchar(160);
ALTER TABLE device_telemetry
    ADD COLUMN IF NOT EXISTS message_id varchar(128);
ALTER TABLE device_telemetry
    ADD COLUMN IF NOT EXISTS recorded_at_declared boolean;
ALTER TABLE device_telemetry
    ADD COLUMN IF NOT EXISTS measurement_key varchar(52);
ALTER TABLE device_telemetry
    ADD COLUMN IF NOT EXISTS measurement_digest varchar(64);

CREATE UNIQUE INDEX IF NOT EXISTS uq_device_measurement_identity
    ON device_telemetry(tenant_id, device_id, measurement_key)
    WHERE measurement_key IS NOT NULL;
