-- v298: an aquifer-charged reservation leaves 'active' only through a proven settlement (O8).
-- Design: docs/farmland/AQUIFER_BUDGET_DESIGN.md §6 O8 (owner decision 2026-12-02).
-- Before this, active -> released|cancelled through the v205 transition function (or the
-- dispatch compensation's direct UPDATE) freed the aquifer share with no proven use recorded.
--   * The settlement is recorded on the reservation row itself (aquifer_settled_*). Writing it
--     books its proven use into the charged budget's daily_used_m3 in the same statement, so a
--     settlement can never exist without its booking.
--     No new table: the platform shrink ratchet forbids new platform-owned domain tables.
--   * trg_aquifer_reservation_settlement (INSERT, UPDATE, DELETE), for a reservation whose stored
--     evaluation charged an aquifer (derating_factors.period_volume_budgets.<node>.shared_resource_id):
--       - while it is 'active' it changes only its settlement and its release; it leaves 'active'
--         only as 'released', and only once its settlement is written (booked). Every other exit
--         (cancelled, expired, back to reserved) and any other column change is refused;
--       - an active or settled one is never deleted;
--       - a settlement is written once, only while the reservation is 'active', stamped with the
--         writing transaction, naming the budget of the charged aquifer (tenant, aquifer, period
--         covering the reservation); it books its proven use and is never changed afterwards.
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
        OR (aquifer_settled_budget_id IS NOT NULL
            AND aquifer_settled_proven_m3 IS NOT NULL AND aquifer_settled_proven_m3 >= 0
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
    -- Columns an active aquifer-charged reservation may change: its settlement, and the release
    -- written by the v205 transition function. Anything else (volume, interval, evaluation,
    -- node, ...) would change what is counted against the aquifer, so it is refused.
    exit_columns CONSTANT text[] := ARRAY[
        'state', 'released_at', 'release_reason',
        'aquifer_settled_budget_id', 'aquifer_settled_proven_m3',
        'aquifer_settled_xact', 'aquifer_settled_at'];
    shared TEXT;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.aquifer_settled_xact IS NOT NULL THEN
            RAISE EXCEPTION 'an aquifer settlement is recorded on an active reservation, never at insert'
                USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END IF;

    -- The aquifer charge is read from the stored row (OLD): re-pointing the evaluation or the
    -- node cannot remove it. Evaluations are immutable (v205).
    SELECT e.derating_factors -> 'period_volume_budgets' -> (OLD.resource_node_id::text)
             ->> 'shared_resource_id'
      INTO shared
      FROM public.hydraulic_capacity_evaluations e
     WHERE e.evaluation_id = OLD.evaluation_id AND e.tenant_id = OLD.tenant_id;

    IF TG_OP = 'DELETE' THEN
        IF OLD.aquifer_settled_xact IS NOT NULL
           OR (OLD.state = 'active' AND shared IS NOT NULL) THEN
            RAISE EXCEPTION 'an active or settled aquifer-charged reservation is never deleted'
                USING ERRCODE = '55000';
        END IF;
        RETURN OLD;
    END IF;

    IF (NEW.aquifer_settled_budget_id, NEW.aquifer_settled_proven_m3,
        NEW.aquifer_settled_xact, NEW.aquifer_settled_at)
       IS DISTINCT FROM
       (OLD.aquifer_settled_budget_id, OLD.aquifer_settled_proven_m3,
        OLD.aquifer_settled_xact, OLD.aquifer_settled_at) THEN
        -- A settlement is written once: rewriting or clearing it would unbook or double-book.
        IF OLD.aquifer_settled_xact IS NOT NULL THEN
            RAISE EXCEPTION 'an aquifer settlement is written once and never changed'
                USING ERRCODE = '55000';
        END IF;
        IF OLD.state IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'an aquifer settlement is written only while the reservation is active'
                USING ERRCODE = '55000';
        END IF;
        IF NEW.aquifer_settled_xact IS NOT NULL THEN
            IF NEW.aquifer_settled_xact IS DISTINCT FROM pg_current_xact_id() THEN
                RAISE EXCEPTION 'aquifer_settled_xact must be the transaction that writes the settlement'
                    USING ERRCODE = '55000';
            END IF;
            -- The settlement names the budget the reservation was charged to: same tenant, the
            -- evaluation's aquifer, a period covering the reservation (as settle_aquifer_reservation
            -- selects it).
            IF shared IS NULL OR NOT EXISTS (
                SELECT 1 FROM public.irrigation_water_allocations b
                 WHERE b.id = NEW.aquifer_settled_budget_id AND b.tenant_id = OLD.tenant_id
                   AND b.budget_kind IS NOT NULL AND b.shared_resource_ref = shared
                   AND b.quota_period @> tstzrange(lower(OLD.active_interval),
                                                   upper(OLD.active_interval), '[)')
            ) THEN
                RAISE EXCEPTION 'an aquifer settlement must name the budget of the aquifer the reservation was charged to'
                    USING ERRCODE = '55000';
            END IF;
            -- Writing the settlement books its proven use: the claim and the budget move together,
            -- in this statement. v170's share CHECK still refuses use above the share (23514).
            -- A settlement without a volume is left to ck_reservation_aquifer_settlement_shape.
            IF NEW.aquifer_settled_proven_m3 IS NOT NULL THEN
                UPDATE public.irrigation_water_allocations
                   SET daily_used_m3 = daily_used_m3 + NEW.aquifer_settled_proven_m3,
                       updated_at = NOW()
                 WHERE id = NEW.aquifer_settled_budget_id AND tenant_id = OLD.tenant_id;
            END IF;
        END IF;
    END IF;

    IF OLD.state IS DISTINCT FROM 'active' OR shared IS NULL THEN
        RETURN NEW;
    END IF;
    -- OLD is an active aquifer-charged reservation from here on.
    IF (to_jsonb(NEW) - exit_columns) IS DISTINCT FROM (to_jsonb(OLD) - exit_columns) THEN
        RAISE EXCEPTION 'an active aquifer-charged reservation changes only its settlement and its release'
            USING ERRCODE = '55000';
    END IF;
    IF NEW.state = 'active' THEN
        RETURN NEW;
    END IF;
    -- A written settlement has booked its proven use, so the reservation may be released.
    IF NEW.state = 'released' AND NEW.aquifer_settled_proven_m3 IS NOT NULL THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'an aquifer-charged reservation leaves active only through settle_aquifer_reservation'
        USING ERRCODE = '55000';
END $$;
DROP TRIGGER IF EXISTS trg_aquifer_reservation_settlement ON irrigation_resource_reservations;
CREATE TRIGGER trg_aquifer_reservation_settlement
BEFORE INSERT OR UPDATE OR DELETE ON irrigation_resource_reservations
FOR EACH ROW EXECUTE FUNCTION guard_aquifer_reservation_settlement();

COMMENT ON COLUMN irrigation_resource_reservations.aquifer_settled_proven_m3 IS
    'v298/O8: proven aquifer use settled for this reservation, written with the budget''s daily_used_m3 in one savepoint; frozen once the reservation leaves active.';

COMMIT;
