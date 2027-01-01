-- Review existing market suppliers. Legacy names do not establish approval.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE market_suppliers
    ADD COLUMN IF NOT EXISTS input_approval_ref TEXT,
    ADD COLUMN IF NOT EXISTS input_approved_from DATE,
    ADD COLUMN IF NOT EXISTS input_approved_until DATE,
    ADD COLUMN IF NOT EXISTS input_approved_by TEXT,
    ADD COLUMN IF NOT EXISTS input_approval_revision BIGINT NOT NULL DEFAULT 0;
ALTER TABLE market_suppliers
    DROP CONSTRAINT IF EXISTS ck_market_input_approval,
    ADD CONSTRAINT ck_market_input_approval CHECK (
        input_approval_revision >= 0 AND (
            (input_approval_ref IS NULL AND input_approved_by IS NULL
                AND input_approved_from IS NULL AND input_approved_until IS NULL)
            OR (input_approval_revision > 0
                AND NULLIF(btrim(input_approval_ref), '') IS NOT NULL
                AND NULLIF(btrim(input_approved_by), '') IS NOT NULL
                AND input_approved_from IS NOT NULL AND input_approved_until IS NOT NULL
                AND input_approved_from <= input_approved_until)
        )
    );

-- A tenant-bound FK prevents accidentally associating another tenant's supplier.
CREATE UNIQUE INDEX IF NOT EXISTS uq_market_suppliers_tenant_supplier
    ON market_suppliers (tenant_id, supplier_id);

ALTER TABLE inventory_batches
    ADD COLUMN IF NOT EXISTS supplier_id UUID,
    ADD COLUMN IF NOT EXISTS supplier_approval JSONB,
    ADD COLUMN IF NOT EXISTS lab_reports JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS recall_alert_id TEXT;
ALTER TABLE inventory_batches
    DROP CONSTRAINT IF EXISTS fk_inv_batch_supplier,
    ADD CONSTRAINT fk_inv_batch_supplier FOREIGN KEY (tenant_id, supplier_id)
        REFERENCES market_suppliers (tenant_id, supplier_id),
    DROP CONSTRAINT IF EXISTS ck_inv_supplier_snapshot,
    ADD CONSTRAINT ck_inv_supplier_snapshot CHECK (
        (supplier_id IS NULL AND supplier_approval IS NULL)
        OR (supplier_id IS NOT NULL AND supplier_approval IS NOT NULL
            AND jsonb_typeof(supplier_approval) = 'object' AND supplier_approval <> '{}'::jsonb
            AND NULLIF(btrim(supplier), '') IS NOT NULL)
    ),
    DROP CONSTRAINT IF EXISTS ck_inv_recall_hold,
    ADD CONSTRAINT ck_inv_recall_hold CHECK (
        recall_alert_id IS NULL OR (on_hold AND btrim(recall_alert_id) <> '')
    ),
    DROP CONSTRAINT IF EXISTS ck_inv_lab_reports,
    ADD CONSTRAINT ck_inv_lab_reports CHECK (jsonb_typeof(lab_reports) = 'array');
COMMIT;
