-- Roll back v298. It removes the settlement guard and reopens O8: an aquifer-charged
-- reservation could again leave 'active' with no proven use. Refused once any settlement is
-- recorded, because dropping the columns would discard which reservation consumed what.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE irrigation_resource_reservations IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM irrigation_resource_reservations WHERE aquifer_settled_xact IS NOT NULL) THEN
        RAISE EXCEPTION 'cannot discard recorded aquifer settlements';
    END IF;
END $$;
DROP TRIGGER IF EXISTS trg_aquifer_reservation_settlement ON irrigation_resource_reservations;
DROP FUNCTION IF EXISTS guard_aquifer_reservation_settlement();
ALTER TABLE irrigation_resource_reservations DROP CONSTRAINT IF EXISTS fk_reservation_aquifer_settled_budget;
ALTER TABLE irrigation_resource_reservations DROP CONSTRAINT IF EXISTS ck_reservation_aquifer_settlement_shape;
ALTER TABLE irrigation_resource_reservations DROP COLUMN IF EXISTS aquifer_settled_at;
ALTER TABLE irrigation_resource_reservations DROP COLUMN IF EXISTS aquifer_settled_xact;
ALTER TABLE irrigation_resource_reservations DROP COLUMN IF EXISTS aquifer_settled_proven_m3;
ALTER TABLE irrigation_resource_reservations DROP COLUMN IF EXISTS aquifer_settled_budget_id;
COMMIT;
