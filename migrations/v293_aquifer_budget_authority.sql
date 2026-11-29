-- v293: shared-aquifer budget authority on the EXISTING allocation source (v170).
-- Design: docs/farmland/AQUIFER_BUDGET_DESIGN.md. ADR-IRR-F01 keeps
-- irrigation_water_allocations as the only allocation system of record; these are benign
-- ADD COLUMNs (no flow/priority/per-field entitlement column) plus constraints.
--   * budget_kind NULL      = legacy quota row, behaviour unchanged (wells stay blocked).
--   * budget_kind approved  = issued by a water authority (authority, version, validity).
--   * declared_synthetic    = a test budget, explicitly marked with synthetic: references.
-- One budget row per aquifer and per source per instant (revoked rows included), one-way
-- revocation, no delete, proven use never decreases, and every material change needs a new
-- budget_version. RLS: the existing v170 tenant_isolation policy covers the new columns.
BEGIN;
-- Bound the exclusive table lock wait; a busy store must fail without partial DDL.
SET LOCAL lock_timeout = '15s';

CREATE EXTENSION IF NOT EXISTS btree_gist;

ALTER TABLE irrigation_water_allocations
    ADD COLUMN IF NOT EXISTS budget_kind TEXT,
    ADD COLUMN IF NOT EXISTS budget_authority_ref TEXT,
    ADD COLUMN IF NOT EXISTS budget_version TEXT,
    ADD COLUMN IF NOT EXISTS shared_resource_ref TEXT,
    ADD COLUMN IF NOT EXISTS budget_valid_from TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS budget_valid_to TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS quota_period TSTZRANGE,
    ADD COLUMN IF NOT EXISTS budget_approved_by TEXT,
    ADD COLUMN IF NOT EXISTS budget_approved_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS budget_revoked_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS budget_revocation_reason TEXT;

ALTER TABLE irrigation_water_allocations
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_kind,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_fields,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_synthetic_refs,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_revocation,
    DROP CONSTRAINT IF EXISTS ck_water_allocation_budget_shared_resource_canonical,
    DROP CONSTRAINT IF EXISTS ex_water_allocation_budget_shared_resource,
    DROP CONSTRAINT IF EXISTS ex_water_allocation_budget_source;

ALTER TABLE irrigation_water_allocations
    ADD CONSTRAINT ck_water_allocation_budget_kind
        CHECK (budget_kind IS NULL OR budget_kind IN ('approved', 'declared_synthetic')),
    -- A legacy row carries no budget column; a budget row carries every authority column.
    ADD CONSTRAINT ck_water_allocation_budget_fields CHECK (
        (budget_kind IS NULL
         AND budget_authority_ref IS NULL AND budget_version IS NULL
         AND shared_resource_ref IS NULL AND budget_valid_from IS NULL
         AND budget_valid_to IS NULL AND quota_period IS NULL
         AND budget_approved_by IS NULL AND budget_approved_at IS NULL
         AND budget_revoked_at IS NULL AND budget_revocation_reason IS NULL)
        OR
        (budget_kind IS NOT NULL
         AND btrim(coalesce(budget_authority_ref, '')) <> ''
         AND btrim(coalesce(budget_version, '')) <> ''
         AND btrim(coalesce(shared_resource_ref, '')) <> ''
         AND btrim(coalesce(budget_approved_by, '')) <> ''
         AND budget_approved_at IS NOT NULL
         AND budget_valid_from IS NOT NULL AND budget_valid_to IS NOT NULL
         AND budget_valid_to > budget_valid_from
         AND quota_period IS NOT NULL AND NOT isempty(quota_period)
         AND NOT lower_inf(quota_period) AND NOT upper_inf(quota_period)
         AND lower_inc(quota_period) AND NOT upper_inc(quota_period)
         AND upper(quota_period) - lower(quota_period) <= INTERVAL '25 hours'
         AND valid_date BETWEEN (lower(quota_period) AT TIME ZONE 'UTC')::date - 1
                            AND (lower(quota_period) AT TIME ZONE 'UTC')::date + 1
         -- v170 keeps a seasonal pair per daily row; it cannot express one season-wide
         -- aquifer ceiling, so a budget row carries only its period quota.
         AND seasonal_allocation_m3 IS NULL)
    ),
    -- Synthetic budgets are unmistakable: EACH reference is synthetic: if and only if the row
    -- is declared so. Checked per reference, so an approved row cannot carry even one.
    ADD CONSTRAINT ck_water_allocation_budget_synthetic_refs CHECK (
        budget_kind IS NULL
        OR ((budget_kind = 'declared_synthetic') = (budget_authority_ref LIKE 'synthetic:%')
            AND (budget_kind = 'declared_synthetic') = (shared_resource_ref LIKE 'synthetic:%'))
    ),
    ADD CONSTRAINT ck_water_allocation_budget_revocation CHECK (
        (budget_revoked_at IS NULL AND budget_revocation_reason IS NULL)
        OR (budget_revoked_at IS NOT NULL AND btrim(coalesce(budget_revocation_reason, '')) <> '')
    ),
    -- The aquifer identity is canonical (lower case, no whitespace), so the exclusion below and
    -- the aquifer advisory lock (aquifer_budget.aquifer_lock_key, same pattern) see exactly one
    -- identity per aquifer: 'Aquifer-Saq' and ' aquifer-saq' cannot each hold the full share.
    ADD CONSTRAINT ck_water_allocation_budget_shared_resource_canonical CHECK (
        shared_resource_ref IS NULL OR shared_resource_ref ~ '^[a-z0-9][a-z0-9:._-]*$'
    ),
    -- One budget row per aquifer per instant, revoked rows included: proven use for an
    -- aquifer and period lives in exactly one row, so the same share cannot be granted to
    -- each well's source and a revocation cannot be replaced by a fresh row with zero use.
    ADD CONSTRAINT ex_water_allocation_budget_shared_resource
        EXCLUDE USING gist (tenant_id WITH =, shared_resource_ref WITH =, quota_period WITH &&)
        WHERE (budget_kind IS NOT NULL),
    -- One budget row per water source per instant: a field's well source resolves one budget.
    ADD CONSTRAINT ex_water_allocation_budget_source
        EXCLUDE USING gist (tenant_id WITH =, water_source_id WITH =, quota_period WITH &&)
        WHERE (budget_kind IS NOT NULL);

CREATE OR REPLACE FUNCTION guard_water_allocation_budget_mutation() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.budget_kind IS NOT NULL THEN
            RAISE EXCEPTION 'aquifer budget rows are revoked, never deleted' USING ERRCODE = '55000';
        END IF;
        RETURN OLD;
    END IF;
    IF OLD.budget_kind IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.budget_kind IS NULL THEN
        RAISE EXCEPTION 'an aquifer budget row cannot be demoted to a legacy quota'
            USING ERRCODE = '55000';
    END IF;
    IF NEW.daily_used_m3 < OLD.daily_used_m3 OR NEW.seasonal_used_m3 < OLD.seasonal_used_m3 THEN
        RAISE EXCEPTION 'proven use on an aquifer budget never decreases' USING ERRCODE = '55000';
    END IF;
    -- Reservations and settlement identify the ledger by tenant, aquifer and period.
    -- Re-versioning must not move that ledger or turn synthetic use into approved use.
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.water_source_id IS DISTINCT FROM OLD.water_source_id
       OR NEW.shared_resource_ref IS DISTINCT FROM OLD.shared_resource_ref
       OR NEW.quota_period IS DISTINCT FROM OLD.quota_period
       OR NEW.budget_kind IS DISTINCT FROM OLD.budget_kind
    THEN
        RAISE EXCEPTION 'aquifer budget ledger identity is immutable' USING ERRCODE = '55000';
    END IF;
    IF NEW.budget_version IS NOT DISTINCT FROM OLD.budget_version AND (
           NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.water_source_id IS DISTINCT FROM OLD.water_source_id
        OR NEW.season_id IS DISTINCT FROM OLD.season_id
        OR NEW.valid_date IS DISTINCT FROM OLD.valid_date
        OR NEW.daily_allocation_m3 IS DISTINCT FROM OLD.daily_allocation_m3
        OR NEW.seasonal_allocation_m3 IS DISTINCT FROM OLD.seasonal_allocation_m3
        OR NEW.budget_kind IS DISTINCT FROM OLD.budget_kind
        OR NEW.budget_authority_ref IS DISTINCT FROM OLD.budget_authority_ref
        OR NEW.shared_resource_ref IS DISTINCT FROM OLD.shared_resource_ref
        OR NEW.budget_valid_from IS DISTINCT FROM OLD.budget_valid_from
        OR NEW.budget_valid_to IS DISTINCT FROM OLD.budget_valid_to
        OR NEW.quota_period IS DISTINCT FROM OLD.quota_period
        OR NEW.budget_approved_by IS DISTINCT FROM OLD.budget_approved_by
        OR NEW.budget_approved_at IS DISTINCT FROM OLD.budget_approved_at
        -- Revocation is one-way: clearing or rewriting it is a reinstatement (new version).
        OR (OLD.budget_revoked_at IS NOT NULL AND (
               NEW.budget_revoked_at IS DISTINCT FROM OLD.budget_revoked_at
            OR NEW.budget_revocation_reason IS DISTINCT FROM OLD.budget_revocation_reason))
    ) THEN
        RAISE EXCEPTION 'a material change to an aquifer budget needs a new budget_version'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_water_allocation_budget_guard ON irrigation_water_allocations;
CREATE TRIGGER trg_water_allocation_budget_guard
BEFORE UPDATE OR DELETE ON irrigation_water_allocations
FOR EACH ROW EXECUTE FUNCTION guard_water_allocation_budget_mutation();

COMMENT ON COLUMN irrigation_water_allocations.budget_kind IS
    'NULL = legacy quota (no aquifer authority). approved = water-authority budget. declared_synthetic = declared test budget, never operational.';
COMMENT ON COLUMN irrigation_water_allocations.shared_resource_ref IS
    'Authority aquifer identifier: the shared-resource identity every well on this source draws on.';
COMMENT ON COLUMN irrigation_water_allocations.quota_period IS
    'Explicit [start, end) instant interval of this row''s quota; valid_date has no time zone.';

COMMIT;
