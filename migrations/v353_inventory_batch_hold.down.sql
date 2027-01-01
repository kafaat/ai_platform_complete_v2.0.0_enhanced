BEGIN;
SET LOCAL lock_timeout = '15s';
LOCK TABLE inventory_items, inventory_batches IN ACCESS EXCLUSIVE MODE;
SET LOCAL row_security = off;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM inventory_batches WHERE on_hold) THEN
        RAISE EXCEPTION 'inventory_active_holds_require_resolution';
    END IF;
    IF EXISTS (SELECT 1 FROM inventory_batches WHERE hold_revision > 0) OR EXISTS (SELECT 1 FROM inventory_items WHERE composition IS NOT NULL)
        OR EXISTS (SELECT 1 FROM inventory_batches WHERE production_date IS NOT NULL) THEN
        RAISE EXCEPTION 'inventory_trace_metadata_requires_preservation';
    END IF;
END $$;
ALTER TABLE inventory_items DROP COLUMN composition;
ALTER TABLE inventory_batches
    DROP CONSTRAINT ck_inv_production_order,
    DROP COLUMN production_date,
    DROP CONSTRAINT ck_inv_hold_metadata,
    DROP COLUMN on_hold,
    DROP COLUMN hold_revision,
    DROP COLUMN hold_reason,
    DROP COLUMN hold_actor,
    DROP COLUMN hold_changed_at;
COMMIT;
