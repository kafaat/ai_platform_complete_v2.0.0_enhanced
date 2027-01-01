BEGIN;
SET LOCAL lock_timeout = '15s';
ALTER TABLE inventory_items ADD COLUMN IF NOT EXISTS composition JSONB;
ALTER TABLE inventory_batches
    ADD COLUMN IF NOT EXISTS production_date DATE,
    ADD COLUMN IF NOT EXISTS on_hold BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS hold_revision BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS hold_reason VARCHAR(500),
    ADD COLUMN IF NOT EXISTS hold_actor TEXT,
    ADD COLUMN IF NOT EXISTS hold_changed_at TIMESTAMPTZ;
ALTER TABLE inventory_batches
    DROP CONSTRAINT IF EXISTS ck_inv_production_order,
    ADD CONSTRAINT ck_inv_production_order CHECK (
        production_date IS NULL OR (
            production_date <= received_at AND (expiry_date IS NULL OR received_at <= expiry_date)
        )
    ),
    DROP CONSTRAINT IF EXISTS ck_inv_hold_metadata,
    ADD CONSTRAINT ck_inv_hold_metadata CHECK (
        (hold_revision = 0 AND NOT on_hold)
        OR (hold_revision > 0 AND hold_changed_at IS NOT NULL
            AND NULLIF(btrim(hold_reason), '') IS NOT NULL
            AND NULLIF(btrim(hold_actor), '') IS NOT NULL)
    );
COMMIT;
