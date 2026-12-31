-- v353: one lock per field for "which water does this field draw on"
-- (AQUIFER-RESERVATION-ASSIGNMENT-RACE-UNSERIALIZED-01, ADR-0067). No table, column or row changes.
--
-- A reservation reads the field's assignments and the type of their sources, then writes. Row locks
-- cannot order it against a writer that inserts an assignment, so both sides take one advisory
-- transaction lock per (tenant, field). The platform takes it in
-- api/irrigation_source_binding.py lock_field_water_sources, with this key:
--     hashtextextended('field-water-source:' || tenant_id || ':' || field_id, 0)
-- These triggers take it for every other writer too, whatever its login or tool.
--
-- An INSERT waits for the lock. An UPDATE or DELETE already holds its row when a trigger runs, and
-- the other side takes the field first and rows second, so waiting there could deadlock. It never
-- waits: it is refused with 55P03 (lock_not_available), changes nothing, and is tried again.
--
-- A hand-written script that changes more than one row takes the locks of all its fields first, in
-- one statement and in the order of the key, or PostgreSQL may end it, or a reservation, as a
-- deadlock (for example: it updates a source row and then inserts an assignment, or it inserts for
-- two fields in another order than somebody else):
--     SELECT pg_advisory_xact_lock(key) FROM (
--         SELECT DISTINCT hashtextextended('field-water-source:' || tenant_id || ':' || field_id, 0)
--                AS key FROM ... ORDER BY key) AS k;
-- Each field is one lock in shared memory until the commit: run a very large erase or change of
-- type in batches. A change of a source's type runs in READ COMMITTED only.
BEGIN;
SET LOCAL lock_timeout = '2s';

CREATE OR REPLACE FUNCTION field_source_assignment_lock() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_field record;
BEGIN
    FOR v_field IN
        SELECT DISTINCT k.field_id,
               hashtextextended('field-water-source:' || k.tenant_id || ':' || k.field_id, 0) AS key
          FROM (VALUES (OLD.tenant_id, OLD.field_id), (NEW.tenant_id, NEW.field_id))
               AS k (tenant_id, field_id)
         WHERE k.tenant_id IS NOT NULL AND k.field_id IS NOT NULL
         ORDER BY key
    LOOP
        IF TG_OP = 'INSERT' THEN
            PERFORM pg_advisory_xact_lock(v_field.key);
        ELSIF NOT pg_try_advisory_xact_lock(v_field.key) THEN
            RAISE EXCEPTION 'field_water_source_in_use'
                USING ERRCODE = 'lock_not_available',
                      DETAIL = 'field ' || v_field.field_id || ' is being reserved or reassigned now',
                      HINT = 'Nothing was changed. Try again when that transaction has ended.';
        END IF;
    END LOOP;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    -- Until this commits, a change of the source's type does not see the new assignment, so it
    -- could not lock the field. Holding the source row makes that change wait instead.
    PERFORM 1 FROM public.irrigation_water_sources
     WHERE tenant_id = NEW.tenant_id AND id = NEW.water_source_id FOR SHARE;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_field_source_assignment_lock ON field_irrigation_source_assignments;
CREATE TRIGGER trg_field_source_assignment_lock
    BEFORE INSERT OR UPDATE OR DELETE ON field_irrigation_source_assignments
    FOR EACH ROW EXECUTE FUNCTION field_source_assignment_lock();

-- A source becomes, or stops being, a well: that changes every field on it. Deleting a source needs
-- no trigger of its own: the delete cascades to the assignments, and the trigger above refuses it.
CREATE OR REPLACE FUNCTION water_source_identity_lock() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_field record;
BEGIN
    -- Any other level reads the assignments of its first statement: one committed since would be
    -- missed, and its field not locked.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'water_source_change_requires_read_committed'
            USING ERRCODE = 'invalid_transaction_state',
                  DETAIL = 'this transaction is ' || current_setting('transaction_isolation'),
                  HINT = 'Nothing was changed. Run it again with ISOLATION LEVEL READ COMMITTED.';
    END IF;
    FOR v_field IN
        SELECT DISTINCT field_id,
               hashtextextended('field-water-source:' || tenant_id || ':' || field_id, 0) AS key
          FROM public.field_irrigation_source_assignments
         WHERE tenant_id = OLD.tenant_id AND water_source_id = OLD.id AND status = 'active'
         ORDER BY key
    LOOP
        IF NOT pg_try_advisory_xact_lock(v_field.key) THEN
            RAISE EXCEPTION 'field_water_source_in_use'
                USING ERRCODE = 'lock_not_available',
                      DETAIL = 'field ' || v_field.field_id || ' is being reserved or reassigned now',
                      HINT = 'Nothing was changed. Try again when that transaction has ended.';
        END IF;
    END LOOP;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_water_source_identity_lock ON irrigation_water_sources;
CREATE TRIGGER trg_water_source_identity_lock
    BEFORE UPDATE ON irrigation_water_sources
    FOR EACH ROW
    WHEN (OLD.source_type IS DISTINCT FROM NEW.source_type
          OR OLD.tenant_id IS DISTINCT FROM NEW.tenant_id OR OLD.id IS DISTINCT FROM NEW.id)
    EXECUTE FUNCTION water_source_identity_lock();
COMMIT;
