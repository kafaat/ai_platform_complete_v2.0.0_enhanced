-- v296: only the water-budget approver may write an APPROVED aquifer budget (O1).
-- Design: docs/farmland/AQUIFER_BUDGET_DESIGN.md §6 O1 (owner decision 2026-12-02).
-- v293 made an approved row name an authority, a version and a validity, but the restricted
-- app role keeps INSERT/UPDATE on irrigation_water_allocations in every environment, so any
-- holder of the app credentials could mint an approved budget and the MPC planned on it
-- (lab O1, 2026-12-02, isolated PostgreSQL). This trigger ties the write to a database role:
--   * INSERT of budget_kind = 'approved' needs membership of sahool_water_budget_approver.
--   * UPDATE of an approved row (or into one) needs it too, except proven use
--     (daily_used_m3, seasonal_used_m3), updated_at and one-way revocation: settlement and
--     revocation only lower the authority and stay with the app role.
--   * declared_synthetic and legacy rows are unchanged.
-- The role is created by migrations/helpers/provision_water_budget_approver.psql, never here.
-- Until it exists, nobody can write an approved budget, a superuser included (fail closed).
-- Once it exists, a superuser passes the membership check like any member.
-- Rows approved before this migration are not re-validated; review them (see the design doc).
BEGIN;
SET LOCAL lock_timeout = '15s';

CREATE OR REPLACE FUNCTION guard_water_allocation_budget_approver() RETURNS trigger
    LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    -- Columns whose change never adds authority. Any other column, including one added
    -- later, is approver-only on an approved row.
    neutral CONSTANT text[] := ARRAY[
        'daily_used_m3', 'seasonal_used_m3', 'updated_at',
        'budget_revoked_at', 'budget_revocation_reason'];
BEGIN
    IF NEW.budget_kind IS DISTINCT FROM 'approved' THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE'
       AND OLD.budget_kind = 'approved'
       AND (to_jsonb(NEW) - neutral) = (to_jsonb(OLD) - neutral)
       AND (OLD.budget_revoked_at IS NULL OR NEW.budget_revoked_at IS NOT DISTINCT FROM OLD.budget_revoked_at)
    THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sahool_water_budget_approver') THEN
        RAISE EXCEPTION 'approved aquifer budgets need the sahool_water_budget_approver role, which is not provisioned'
            USING ERRCODE = '42501';
    END IF;
    IF NOT pg_has_role(current_user, 'sahool_water_budget_approver', 'MEMBER') THEN
        RAISE EXCEPTION 'only sahool_water_budget_approver may write an approved aquifer budget'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;

-- Named to sort after trg_water_allocation_budget_guard (v293): the ledger-shape checks
-- keep firing first, so their SQLSTATEs are unchanged for every caller.
DROP TRIGGER IF EXISTS trg_water_allocation_budget_guard_approver ON irrigation_water_allocations;
CREATE TRIGGER trg_water_allocation_budget_guard_approver
BEFORE INSERT OR UPDATE ON irrigation_water_allocations
FOR EACH ROW EXECUTE FUNCTION guard_water_allocation_budget_approver();

COMMENT ON FUNCTION guard_water_allocation_budget_approver() IS
    'v296/O1: an approved aquifer budget is written only by a member of sahool_water_budget_approver; proven use and revocation stay with the app role.';

COMMIT;
