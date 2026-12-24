-- v321 (ADR-0060, Farm180): a recorded place for two things an automatic irrigation run must prove:
-- the measured flow of one valve, and the soak between openings an agronomist set for a field.
--
-- Extends irrigation_commissioning_tests_v2 (v186), which has existed for commissioning evidence
-- since v186 and has no writer. No new table and no new owner: sahool-platform stays the only
-- writer (db_ownership.yml). Additive: other test types keep their rules, no row is rewritten by
-- hand, and a database without v321 keeps working (the routes answer 503, the readers find nothing).
--
-- Two test types follow the rules below; each row is one event of one record:
--   valve_flow  recorded -> approved (another person) ; withdrawn at any time
--   field_soak  recorded ; withdrawn at any time
-- outcome = 'not_graded': neither a measured flow nor a setting is a pass or a fail.
--
-- Enforced here, not only in Python:
--   * the row's author is the session's user; a recorder cannot approve their own test;
--   * a test names the valve's own field and its current actuator, is not dated ahead, and began
--     after the valve was registered and after its last change of actuator or field;
--   * one approval and one withdrawal per record, and no approval after a withdrawal;
--   * volume, duration and the flow they give are inside plausible limits (the same numbers as
--     shared/automatic_irrigation_run.py; tests_v9 fails when they drift apart);
--   * UPDATE and DELETE were refused by v186's trigger; TRUNCATE is refused too.
-- That the agronomist holds the irrigation specialty is checked by the route, inside the same
-- transaction, from the server-side grants (v317).
-- Rollback: v321_valve_flow_and_field_soak_records.down.sql.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE irrigation_commissioning_tests_v2
    ADD COLUMN IF NOT EXISTS record_event TEXT NOT NULL DEFAULT 'recorded',
    ADD COLUMN IF NOT EXISTS record_seq BIGINT GENERATED ALWAYS AS IDENTITY,
    ADD COLUMN IF NOT EXISTS refers_to_test_id TEXT
        REFERENCES irrigation_commissioning_tests_v2 (test_id),
    ADD COLUMN IF NOT EXISTS recorded_by TEXT,
    ADD COLUMN IF NOT EXISTS reason TEXT,
    ADD COLUMN IF NOT EXISTS valve_id TEXT,
    ADD COLUMN IF NOT EXISTS actuator_device_id TEXT,
    ADD COLUMN IF NOT EXISTS measured_volume_m3 NUMERIC,
    ADD COLUMN IF NOT EXISTS measured_duration_sec INTEGER,
    ADD COLUMN IF NOT EXISTS instrument TEXT,
    ADD COLUMN IF NOT EXISTS soak_sec INTEGER;

ALTER TABLE irrigation_commissioning_tests_v2
    DROP CONSTRAINT IF EXISTS irrigation_commissioning_tests_v2_outcome_check,
    DROP CONSTRAINT IF EXISTS chk_commissioning_record_event_v321,
    DROP CONSTRAINT IF EXISTS chk_commissioning_not_graded_v321,
    DROP CONSTRAINT IF EXISTS chk_commissioning_valve_flow_v321,
    DROP CONSTRAINT IF EXISTS chk_commissioning_field_soak_v321;
ALTER TABLE irrigation_commissioning_tests_v2
    ADD CONSTRAINT irrigation_commissioning_tests_v2_outcome_check
        CHECK (outcome IN ('pass', 'degraded', 'fail', 'not_graded')),
    ADD CONSTRAINT chk_commissioning_record_event_v321 CHECK ((
        CASE WHEN test_type IN ('valve_flow', 'field_soak') THEN
            btrim(recorded_by) <> ''
            AND CASE record_event
                WHEN 'recorded' THEN refers_to_test_id IS NULL
                WHEN 'approved' THEN refers_to_test_id IS NOT NULL AND test_type = 'valve_flow'
                WHEN 'withdrawn' THEN refers_to_test_id IS NOT NULL
                                      AND length(btrim(reason)) BETWEEN 10 AND 2000
            END
        ELSE record_event = 'recorded' AND refers_to_test_id IS NULL
        END) IS TRUE),
    ADD CONSTRAINT chk_commissioning_not_graded_v321
        CHECK ((outcome = 'not_graded') = (test_type IN ('valve_flow', 'field_soak'))),
    -- A CASE, so that no arithmetic runs on a duration of zero.
    ADD CONSTRAINT chk_commissioning_valve_flow_v321 CHECK ((
        test_type <> 'valve_flow' OR record_event <> 'recorded' OR (
            btrim(valve_id) <> '' AND btrim(actuator_device_id) <> '' AND btrim(instrument) <> ''
            AND soak_sec IS NULL
            AND CASE WHEN measured_duration_sec BETWEEN 60 AND 86400
                THEN measured_volume_m3 * 3600 / measured_duration_sec BETWEEN 0.1 AND 1000
                ELSE false END)) IS TRUE),
    ADD CONSTRAINT chk_commissioning_field_soak_v321 CHECK ((
        test_type <> 'field_soak' OR record_event <> 'recorded' OR (
            soak_sec BETWEEN 0 AND 86400
            AND length(btrim(reason)) BETWEEN 10 AND 2000
            AND valve_id IS NULL AND measured_volume_m3 IS NULL)) IS TRUE);

CREATE UNIQUE INDEX IF NOT EXISTS uq_irrigation_commissioning_one_event_v321
    ON irrigation_commissioning_tests_v2 (refers_to_test_id, record_event)
    WHERE refers_to_test_id IS NOT NULL;

COMMENT ON COLUMN irrigation_commissioning_tests_v2.record_event IS
    'recorded | approved | withdrawn: what this row did to a valve_flow or field_soak record (v321).';
COMMENT ON COLUMN irrigation_commissioning_tests_v2.soak_sec IS
    'field_soak only: seconds between two openings, set by an agronomist; a setting, not a test.';

-- Since when a valve stands as it does: registered (created_at), then last changed in actuator,
-- field or name (binding_changed_at). A flow measured before that is no proof, so the database's
-- clock sets both and no writer does. A row that is put back is a new row. Only a superuser or the
-- table's owner, with triggers off, can choose these times. A full pg_restore keeps them (it loads
-- rows before it creates triggers); a data-only one dates every valve anew, and its flow must be
-- tested again.
ALTER TABLE irrigation_valves ADD COLUMN IF NOT EXISTS binding_changed_at TIMESTAMPTZ;
COMMENT ON COLUMN irrigation_valves.binding_changed_at IS
    'Set by trigger when device_id, field_id or valve_id changes (v321); NULL = not changed since.';

CREATE OR REPLACE FUNCTION irrigation_valve_binding_clock_v321() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.created_at := clock_timestamp();
        NEW.binding_changed_at := NULL;
        RETURN NEW;
    END IF;
    NEW.created_at := OLD.created_at;
    IF NEW.device_id IS DISTINCT FROM OLD.device_id OR NEW.field_id IS DISTINCT FROM OLD.field_id
       OR NEW.valve_id IS DISTINCT FROM OLD.valve_id THEN
        NEW.binding_changed_at := clock_timestamp();
    ELSE
        NEW.binding_changed_at := OLD.binding_changed_at;
    END IF;
    RETURN NEW;
END
$$;
DROP TRIGGER IF EXISTS irrigation_valves_binding_clock_v321 ON irrigation_valves;
CREATE TRIGGER irrigation_valves_binding_clock_v321 BEFORE INSERT OR UPDATE ON irrigation_valves
    FOR EACH ROW EXECUTE FUNCTION irrigation_valve_binding_clock_v321();

-- Runs with the writer's own rights: another tenant's valve or record is not found under RLS.
-- pg_temp is named last: left out, it is searched FIRST, and a session's own temporary table would
-- answer in place of the valve, the record or the field.
CREATE OR REPLACE FUNCTION irrigation_commissioning_record_guard_v321() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    valve record;
    origin record;
BEGIN
    IF NEW.recorded_by IS DISTINCT FROM NULLIF(current_setting('app.current_user_id', true), '') THEN
        RAISE EXCEPTION 'commissioning record: the author must be the session user'
            USING ERRCODE = '42501';
    END IF;
    NEW.created_at := clock_timestamp();
    IF NEW.tested_at > NEW.created_at THEN
        RAISE EXCEPTION 'commissioning record: dated in the future' USING ERRCODE = '23514';
    END IF;
    IF NEW.record_event = 'recorded' THEN
        IF NEW.test_type = 'valve_flow' THEN
            -- GREATEST ignores a NULL: a valve never changed since v321 counts from its own row.
            SELECT device_id, field_id, GREATEST(created_at, binding_changed_at) AS bound_since
              INTO valve FROM irrigation_valves
             WHERE valve_id = NEW.valve_id AND tenant_id = NEW.tenant_id FOR SHARE;
            IF NOT FOUND OR valve.device_id IS DISTINCT FROM NEW.actuator_device_id
               OR valve.field_id IS DISTINCT FROM NEW.field_id
               OR NEW.tested_at - make_interval(secs => NEW.measured_duration_sec)
                  <= valve.bound_since THEN
                RAISE EXCEPTION 'commissioning record: not this valve with its present actuator'
                    USING ERRCODE = '23514';
            END IF;
        ELSIF NOT EXISTS (SELECT 1 FROM fields
                           WHERE field_id = NEW.field_id AND tenant_id = NEW.tenant_id) THEN
            RAISE EXCEPTION 'commissioning record: field not found' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    SELECT recorded_by INTO origin FROM irrigation_commissioning_tests_v2
     WHERE test_id = NEW.refers_to_test_id AND tenant_id = NEW.tenant_id
       AND record_event = 'recorded' AND test_type = NEW.test_type
       AND system_id = NEW.system_id AND field_id = NEW.field_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'commissioning record: no such record' USING ERRCODE = '23514';
    END IF;
    IF NEW.record_event = 'approved' THEN
        IF lower(btrim(origin.recorded_by)) = lower(btrim(NEW.recorded_by)) THEN
            RAISE EXCEPTION 'commissioning record: the recorder cannot approve it'
                USING ERRCODE = '42501';
        END IF;
        IF EXISTS (SELECT 1 FROM irrigation_commissioning_tests_v2
                    WHERE refers_to_test_id = NEW.refers_to_test_id
                      AND record_event = 'withdrawn') THEN
            RAISE EXCEPTION 'commissioning record: withdrawn' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
DROP TRIGGER IF EXISTS irrigation_commissioning_record_guard_v321
    ON irrigation_commissioning_tests_v2;
CREATE TRIGGER irrigation_commissioning_record_guard_v321
    BEFORE INSERT ON irrigation_commissioning_tests_v2
    FOR EACH ROW WHEN (NEW.test_type IN ('valve_flow', 'field_soak'))
    EXECUTE FUNCTION irrigation_commissioning_record_guard_v321();

DROP TRIGGER IF EXISTS irrigation_commissioning_tests_v2_no_truncate
    ON irrigation_commissioning_tests_v2;
CREATE TRIGGER irrigation_commissioning_tests_v2_no_truncate
    BEFORE TRUNCATE ON irrigation_commissioning_tests_v2
    FOR EACH STATEMENT EXECUTE FUNCTION sahool_irrx1_commissioning_append_only();

-- Unchanged from v186, stated again so that this file stands on its own.
ALTER TABLE irrigation_commissioning_tests_v2 ENABLE ROW LEVEL SECURITY;
ALTER TABLE irrigation_commissioning_tests_v2 FORCE ROW LEVEL SECURITY;

COMMIT;
