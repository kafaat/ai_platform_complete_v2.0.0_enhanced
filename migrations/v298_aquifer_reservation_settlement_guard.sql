-- v298: an aquifer-charged reservation leaves 'active' only through a proven settlement (O8).
-- Design: docs/farmland/AQUIFER_BUDGET_DESIGN.md §6 O8 (owner decision 2026-12-02).
-- Before this, active -> released|cancelled through the v205 transition function (or the
-- dispatch compensation's direct UPDATE) freed the aquifer share with no proven use recorded.
--   * The settlement is recorded on the reservation row itself (aquifer_settled_*), written by
--     settle_aquifer_reservation in the same savepoint that adds the proven use to the budget.
--     No new table: the platform shrink ratchet forbids new platform-owned domain tables.
--   * trg_aquifer_reservation_settlement:
--       - a settlement may be written or rewritten only while the reservation is 'active', only
--         with aquifer_settled_xact = the writing transaction, and is frozen once it leaves
--         'active' (a stray earlier write can be replaced, never kept past the exit);
--       - for a reservation whose evaluation charged an aquifer
--         (derating_factors.period_volume_budgets.<node>.shared_resource_id), active -> released
--         needs a settlement written by THIS transaction, and active -> cancelled is refused.
--   * Emergency stop is not water accounting: stopping the equipment never waits on this. The
--     reservation stays 'active', so its share stays counted, until a settlement (zero use
--     allowed) reconciles it.
--   * Reservations that charge no aquifer, and reserved -> expired|cancelled, are unchanged.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE irrigation_resource_reservations ADD COLUMN IF NOT EXISTS aquifer_settled_budget_id UUID;
ALTER TABLE irrigation_resource_reservations ADD COLUMN IF NOT EXISTS aquifer_settled_proven_m3 NUMERIC;
ALTER TABLE irrigation_resource_reservations ADD COLUMN IF NOT EXISTS aquifer_settled_xact xid8;
ALTER TABLE irrigation_resource_reservations ADD COLUMN IF NOT EXISTS aquifer_settled_at TIMESTAMPTZ;

ALTER TABLE irrigation_resource_reservations
    DROP CONSTRAINT IF EXISTS ck_reservation_aquifer_settlement_shape;
ALTER TABLE irrigation_resource_reservations
    ADD CONSTRAINT ck_reservation_aquifer_settlement_shape CHECK (
        (aquifer_settled_budget_id IS NULL AND aquifer_settled_proven_m3 IS NULL
         AND aquifer_settled_xact IS NULL AND aquifer_settled_at IS NULL)
        OR (aquifer_settled_budget_id IS NOT NULL AND aquifer_settled_proven_m3 >= 0
            AND aquifer_settled_xact IS NOT NULL AND aquifer_settled_at IS NOT NULL));

ALTER TABLE irrigation_resource_reservations
    DROP CONSTRAINT IF EXISTS fk_reservation_aquifer_settled_budget;
ALTER TABLE irrigation_resource_reservations
    ADD CONSTRAINT fk_reservation_aquifer_settled_budget
    FOREIGN KEY (aquifer_settled_budget_id, tenant_id)
    REFERENCES irrigation_water_allocations (id, tenant_id) ON DELETE RESTRICT;

CREATE OR REPLACE FUNCTION guard_aquifer_reservation_settlement() RETURNS trigger
    LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    shared TEXT;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.aquifer_settled_xact IS NOT NULL THEN
            RAISE EXCEPTION 'an aquifer settlement is recorded on an active reservation, never at insert'
                USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END IF;

    IF (NEW.aquifer_settled_budget_id, NEW.aquifer_settled_proven_m3,
        NEW.aquifer_settled_xact, NEW.aquifer_settled_at)
       IS DISTINCT FROM
       (OLD.aquifer_settled_budget_id, OLD.aquifer_settled_proven_m3,
        OLD.aquifer_settled_xact, OLD.aquifer_settled_at) THEN
        IF OLD.state IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'an aquifer settlement is written only while the reservation is active, and is frozen after'
                USING ERRCODE = '55000';
        END IF;
        IF NEW.aquifer_settled_xact IS DISTINCT FROM pg_current_xact_id()
           AND NEW.aquifer_settled_xact IS NOT NULL THEN
            RAISE EXCEPTION 'aquifer_settled_xact must be the transaction that writes the settlement'
                USING ERRCODE = '55000';
        END IF;
    END IF;

    IF OLD.state IS DISTINCT FROM 'active' OR NEW.state NOT IN ('released', 'cancelled') THEN
        RETURN NEW;
    END IF;
    SELECT e.derating_factors -> 'period_volume_budgets' -> (NEW.resource_node_id::text)
             ->> 'shared_resource_id'
      INTO shared
      FROM public.hydraulic_capacity_evaluations e
     WHERE e.evaluation_id = NEW.evaluation_id AND e.tenant_id = NEW.tenant_id;
    IF shared IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.state = 'released'
       AND NEW.aquifer_settled_proven_m3 IS NOT NULL
       AND NEW.aquifer_settled_xact = pg_current_xact_id() THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'an aquifer-charged reservation leaves active only through settle_aquifer_reservation'
        USING ERRCODE = '55000';
END $$;
DROP TRIGGER IF EXISTS trg_aquifer_reservation_settlement ON irrigation_resource_reservations;
CREATE TRIGGER trg_aquifer_reservation_settlement
BEFORE INSERT OR UPDATE ON irrigation_resource_reservations
FOR EACH ROW EXECUTE FUNCTION guard_aquifer_reservation_settlement();

COMMENT ON COLUMN irrigation_resource_reservations.aquifer_settled_proven_m3 IS
    'v298/O8: proven aquifer use settled for this reservation, written with the budget''s daily_used_m3 in one savepoint; frozen once the reservation leaves active.';

COMMIT;
