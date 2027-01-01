BEGIN;
SET LOCAL lock_timeout = '15s';
LOCK TABLE market_suppliers, inventory_batches IN ACCESS EXCLUSIVE MODE;
-- Fail closed if the migration role cannot inspect all tenants.
SET LOCAL row_security = off;
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM market_suppliers
        WHERE input_approval_revision <> 0 OR input_approval_ref IS NOT NULL
            OR input_approved_from IS NOT NULL OR input_approved_until IS NOT NULL
            OR input_approved_by IS NOT NULL
    ) OR EXISTS (
        SELECT 1 FROM inventory_batches
        WHERE supplier_id IS NOT NULL OR supplier_approval IS NOT NULL
            OR lab_reports <> '[]'::jsonb OR recall_alert_id IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'inventory_assurance_requires_preservation';
    END IF;
END $$;
ALTER TABLE inventory_batches
    DROP CONSTRAINT fk_inv_batch_supplier,
    DROP CONSTRAINT ck_inv_supplier_snapshot,
    DROP CONSTRAINT ck_inv_recall_hold,
    DROP CONSTRAINT ck_inv_lab_reports,
    DROP COLUMN supplier_id,
    DROP COLUMN supplier_approval,
    DROP COLUMN lab_reports,
    DROP COLUMN recall_alert_id;
DROP INDEX uq_market_suppliers_tenant_supplier;
ALTER TABLE market_suppliers
    DROP CONSTRAINT ck_market_input_approval,
    DROP COLUMN input_approval_ref,
    DROP COLUMN input_approved_from,
    DROP COLUMN input_approved_until,
    DROP COLUMN input_approved_by,
    DROP COLUMN input_approval_revision;
COMMIT;
