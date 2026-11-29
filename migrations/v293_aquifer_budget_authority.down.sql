-- Refuse destructive rollback once any aquifer budget authority has been recorded: dropping
-- the columns would silently discard who approved which version and when it was revoked.
-- Revoked rows are budget rows too. With no budget row, the rollback restores the v170 table.
BEGIN;
-- Bound the exclusive table lock wait; a busy store must fail without partial DDL.
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE irrigation_water_allocations IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM irrigation_water_allocations WHERE budget_kind IS NOT NULL) THEN
        RAISE EXCEPTION 'cannot discard recorded aquifer budget authority';
    END IF;
END $$;
DROP TRIGGER IF EXISTS trg_water_allocation_budget_guard ON irrigation_water_allocations;
DROP FUNCTION IF EXISTS guard_water_allocation_budget_mutation();
ALTER TABLE irrigation_water_allocations
    DROP CONSTRAINT IF EXISTS ex_water_allocation_budget_source,
    DROP CONSTRAINT IF EXISTS ex_water_allocation_budget_shared_resource,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_shared_resource_canonical,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_revocation,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_synthetic_refs,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_fields,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_kind;
ALTER TABLE irrigation_water_allocations
    DROP COLUMN IF EXISTS budget_revocation_reason,
    DROP COLUMN IF EXISTS budget_revoked_at,
    DROP COLUMN IF EXISTS budget_approved_at,
    DROP COLUMN IF EXISTS budget_approved_by,
    DROP COLUMN IF EXISTS quota_period,
    DROP COLUMN IF EXISTS budget_valid_to,
    DROP COLUMN IF EXISTS budget_valid_from,
    DROP COLUMN IF EXISTS shared_resource_ref,
    DROP COLUMN IF EXISTS budget_version,
    DROP COLUMN IF EXISTS budget_authority_ref,
    DROP COLUMN IF EXISTS budget_kind;
COMMIT;
