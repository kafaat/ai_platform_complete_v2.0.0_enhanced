-- Reserve AC kWh on the existing, owner-scoped physical battery row (v174).
-- No new system of record, table, role, route or dispatch. Holds are append-only;
-- neither time expiry nor a refreshed BMS observation releases consumed capacity.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE irrigation_battery_systems
    ADD COLUMN IF NOT EXISTS shared_energy_reservation_ledger JSONB NOT NULL DEFAULT '{}'::jsonb;

-- An owner-declared physical identity must occur on ONE row, across every project
-- and tenant. Superseding a row is not a way to re-register the same battery.
CREATE UNIQUE INDEX IF NOT EXISTS uq_irrigation_battery_physical_identity
    ON irrigation_battery_systems ((evidence #>> '{bms_observation,physical_identity_digest}'))
    WHERE (evidence #>> '{bms_observation,physical_identity_digest}') ~ '^[0-9a-f]{64}$';

ALTER TABLE irrigation_battery_systems
    DROP CONSTRAINT IF EXISTS ck_battery_shared_energy_ledger_object,
    ADD CONSTRAINT ck_battery_shared_energy_ledger_object
        CHECK (jsonb_typeof(shared_energy_reservation_ledger) = 'object');

CREATE OR REPLACE FUNCTION guard_battery_shared_energy_ledger()
RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
    old_identity TEXT;
    new_identity TEXT;
    obs JSONB;
    entry RECORD;
    new_count INTEGER;
    held_micro NUMERIC;
    owner_project UUID;
    owner_field TEXT;
    owner_season TEXT;
    budget NUMERIC;
    new_action JSONB;
    previous_action JSONB;
    grant_start TIMESTAMPTZ;
    grant_end TIMESTAMPTZ;
    action_micro NUMERIC;
    action_sum NUMERIC;
    old_receipt JSONB;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.shared_energy_reservation_ledger IS DISTINCT FROM '{}'::jsonb THEN
            RAISE EXCEPTION 'BATTERY_RESERVATION_INSERT_NOT_EMPTY';
        END IF;
        RETURN NEW;
    END IF;
    old_identity := OLD.evidence #>> '{bms_observation,physical_identity_digest}';
    IF TG_OP = 'DELETE' THEN
        IF old_identity ~ '^[0-9a-f]{64}$'
           OR OLD.shared_energy_reservation_ledger <> '{}'::jsonb THEN
            RAISE EXCEPTION 'BATTERY_PHYSICAL_IDENTITY_OR_HOLD_IMMUTABLE';
        END IF;
        RETURN OLD;
    END IF;
    new_identity := NEW.evidence #>> '{bms_observation,physical_identity_digest}';
    IF (old_identity ~ '^[0-9a-f]{64}$' OR OLD.shared_energy_reservation_ledger <> '{}'::jsonb)
       AND (new_identity IS DISTINCT FROM old_identity OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
            OR NEW.energy_system_id IS DISTINCT FROM OLD.energy_system_id OR NEW.id IS DISTINCT FROM OLD.id) THEN
        RAISE EXCEPTION 'BATTERY_PHYSICAL_IDENTITY_OR_HOLD_IMMUTABLE';
    END IF;
    IF NEW.shared_energy_reservation_ledger IS NOT DISTINCT FROM OLD.shared_energy_reservation_ledger THEN
        RETURN NEW;
    END IF;
    -- Serialize on this row and permit a single append. Every prior receipt is
    -- immutable, including expired and prior-observation holds.
    IF NEW.evidence IS DISTINCT FROM OLD.evidence
       OR NEW.evidence_digest IS DISTINCT FROM OLD.evidence_digest
       OR jsonb_typeof(NEW.shared_energy_reservation_ledger) IS DISTINCT FROM 'object'
       OR NEW.certification_status IS DISTINCT FROM 'certified'
       OR NEW.certification_status IS DISTINCT FROM OLD.certification_status THEN
        RAISE EXCEPTION 'BATTERY_RESERVATION_OBSERVATION_CHANGED';
    END IF;
    FOR entry IN SELECT key, value FROM jsonb_each(OLD.shared_energy_reservation_ledger) LOOP
        IF NEW.shared_energy_reservation_ledger -> entry.key IS DISTINCT FROM entry.value THEN
            RAISE EXCEPTION 'BATTERY_RESERVATION_LEDGER_APPEND_ONLY';
        END IF;
    END LOOP;
    SELECT count(*) INTO new_count FROM jsonb_object_keys(NEW.shared_energy_reservation_ledger);
    IF new_count <> (SELECT count(*) + 1 FROM jsonb_object_keys(OLD.shared_energy_reservation_ledger))
       OR new_count > 128 THEN
        RAISE EXCEPTION 'BATTERY_RESERVATION_SINGLE_APPEND_REQUIRED';
    END IF;
    obs := NEW.evidence -> 'bms_observation';
    SELECT e.project_id, p.field_id, p.season_id INTO owner_project, owner_field, owner_season
      FROM irrigation_energy_systems e JOIN irrigation_projects p
        ON p.id=e.project_id AND p.tenant_id=e.tenant_id
     WHERE e.id=NEW.energy_system_id AND e.tenant_id=NEW.tenant_id;
    IF owner_project IS NULL OR owner_field IS NULL OR owner_season IS NULL
       OR new_identity IS NULL OR new_identity !~ '^[0-9a-f]{64}$'
       OR obs->>'exclusive_project_id' IS DISTINCT FROM owner_project::text
       OR obs->>'tenant_id' IS DISTINCT FROM NEW.tenant_id::text
       OR obs->>'project_id' IS DISTINCT FROM owner_project::text
       OR obs->>'energy_system_id' IS DISTINCT FROM NEW.energy_system_id::text
       OR obs->>'battery_id' IS DISTINCT FROM NEW.id::text
       OR NEW.evidence_digest IS NULL
       OR obs->>'schema_version' IS DISTINCT FROM 'owner_bms_observation.v1'
       OR obs->>'valid_until' IS NULL OR obs->>'observed_at' IS NULL
       OR jsonb_typeof(obs->'maximum_age_seconds') IS DISTINCT FROM 'number'
       OR jsonb_typeof(obs->'maximum_discharge_kw') IS DISTINCT FROM 'number'
       OR (obs->>'observed_at')::timestamptz IS DISTINCT FROM NEW.measured_at
       OR EXTRACT(EPOCH FROM ((obs->>'valid_until')::timestamptz - (obs->>'observed_at')::timestamptz))
          > (obs->>'maximum_age_seconds')::numeric
       OR (obs->>'observed_at')::timestamptz > clock_timestamp()
       OR (obs->>'valid_until')::timestamptz <= clock_timestamp()
       OR jsonb_typeof(obs->'available_discharge_energy_kwh') IS DISTINCT FROM 'number' THEN
        RAISE EXCEPTION 'BATTERY_RESERVATION_OWNER_OBSERVATION_REQUIRED';
    END IF;
    budget := floor((obs->>'available_discharge_energy_kwh')::numeric * 1000000);
    IF budget <= 0 THEN
        RAISE EXCEPTION 'BATTERY_RESERVATION_OWNER_BUDGET_REQUIRED';
    END IF;
    -- A valid old observation or a refresh does not permit a second plan on
    -- the same physical asset while the first is held.
    IF EXISTS (SELECT 1 FROM jsonb_each(OLD.shared_energy_reservation_ledger)
               WHERE (value->>'valid_until')::timestamptz > clock_timestamp()) THEN
        RAISE EXCEPTION 'BATTERY_RESERVATION_PHYSICAL_PLAN_CONFLICT';
    END IF;
    FOR entry IN SELECT key,value FROM jsonb_each(NEW.shared_energy_reservation_ledger)
                 WHERE NOT (OLD.shared_energy_reservation_ledger ? key) LOOP
        IF length(entry.key) NOT BETWEEN 1 AND 128
           OR jsonb_typeof(entry.value) IS DISTINCT FROM 'object'
           OR entry.value->>'idempotency_key' IS DISTINCT FROM entry.key
           OR entry.value->>'status' IS DISTINCT FROM 'held'
           OR entry.value->'execution_allowed' IS DISTINCT FROM 'false'::jsonb
           OR entry.value->>'tenant_id' IS DISTINCT FROM NEW.tenant_id::text
           OR entry.value->>'project_id' IS DISTINCT FROM owner_project::text
           OR entry.value->>'field_id' IS DISTINCT FROM owner_field
           OR entry.value->>'season_id' IS DISTINCT FROM owner_season
           OR entry.value->>'energy_system_id' IS DISTINCT FROM NEW.energy_system_id::text
           OR entry.value->>'battery_id' IS DISTINCT FROM NEW.id::text
           OR entry.value->>'physical_identity_digest' IS DISTINCT FROM new_identity
           OR entry.value->>'battery_evidence_digest' IS DISTINCT FROM NEW.evidence_digest::text
           OR COALESCE(entry.value->>'reservation_digest','') !~ '^[0-9a-f]{64}$'
           OR COALESCE(entry.value->>'plan_digest','') !~ '^[0-9a-f]{64}$'
           OR COALESCE(entry.value->>'energy_capability_digest','') !~ '^[0-9a-f]{64}$'
           OR COALESCE(entry.value->>'battery_observation_digest','') !~ '^[0-9a-f]{64}$'
           OR COALESCE(entry.value->>'reserved_micro_kwh','') !~ '^[1-9][0-9]*$'
           OR COALESCE(entry.value->>'minimum_off_minutes','') !~ '^[0-9]+$'
           OR entry.value->'recommendation_only' IS DISTINCT FROM 'true'::jsonb
           OR entry.value->>'request_set_digest' IS NULL
           OR entry.value->>'request_set_digest' !~ '^[0-9a-f]{64}$'
           OR entry.value->>'valid_until' IS NULL
           OR (entry.value->>'valid_until')::timestamptz <= clock_timestamp()
           OR (entry.value->>'valid_until')::timestamptz > (obs->>'valid_until')::timestamptz
           OR jsonb_typeof(entry.value->'actions') IS DISTINCT FROM 'array'
           OR jsonb_array_length(entry.value->'actions') NOT BETWEEN 1 AND 8
        THEN
            RAISE EXCEPTION 'BATTERY_RESERVATION_INVALID_RECEIPT';
        END IF;
        action_sum := 0;
        previous_action := NULL;
        FOR new_action IN SELECT value FROM jsonb_array_elements(entry.value->'actions') LOOP
            IF new_action->>'field_id' IS DISTINCT FROM owner_field
               OR new_action->>'season_id' IS DISTINCT FROM owner_season
               OR COALESCE(length(new_action->>'request_id'),0) NOT BETWEEN 1 AND 128
               OR COALESCE(new_action->>'runtime_minutes','') !~ '^[0-9]+$'
               OR (new_action->>'runtime_minutes')::numeric NOT BETWEEN 1 AND 60
               OR new_action->>'hour' IS NULL
               OR jsonb_typeof(new_action->'battery_energy_kwh') IS DISTINCT FROM 'number'
               OR jsonb_typeof(new_action->'expected_total_power_kw') IS DISTINCT FROM 'number'
               OR jsonb_typeof(new_action->'required_load_ids') IS DISTINCT FROM 'array'
               OR jsonb_array_length(new_action->'required_load_ids') < 1
            THEN
                RAISE EXCEPTION 'BATTERY_RESERVATION_INVALID_ACTION';
            END IF;
            grant_start := (new_action->>'hour')::timestamptz;
            grant_end := grant_start + make_interval(mins => (new_action->>'runtime_minutes')::integer);
            action_micro := (new_action->>'battery_energy_kwh')::numeric * 1000000;
            IF grant_start < clock_timestamp()
               OR grant_end > (entry.value->>'valid_until')::timestamptz
               OR action_micro <= 0 OR trunc(action_micro) <> action_micro
               OR (new_action->>'expected_total_power_kw')::numeric <= 0
               OR (new_action->>'expected_total_power_kw')::numeric > (obs->>'maximum_discharge_kw')::numeric
               OR action_micro < ceil((new_action->>'expected_total_power_kw')::numeric
                               * (new_action->>'runtime_minutes')::numeric * 1000000 / 60)
               OR (previous_action IS NOT NULL AND grant_start <
                    (previous_action->>'hour')::timestamptz
                    + make_interval(mins => (previous_action->>'runtime_minutes')::integer
                                           + (entry.value->>'minimum_off_minutes')::integer))
            THEN
                RAISE EXCEPTION 'BATTERY_RESERVATION_ACTION_OUTSIDE_BUDGET_OR_WINDOW';
            END IF;
            -- Request identity is charged once, even after expiry or refresh.
            IF (SELECT count(*) FROM jsonb_array_elements(entry.value->'actions') a
                WHERE a->>'request_id' = new_action->>'request_id') <> 1 THEN
                RAISE EXCEPTION 'BATTERY_RESERVATION_DUPLICATE_REQUEST';
            END IF;
            FOR old_receipt IN SELECT value FROM jsonb_each(OLD.shared_energy_reservation_ledger) LOOP
                IF EXISTS (SELECT 1 FROM jsonb_array_elements(old_receipt->'actions') a
                    WHERE a->>'request_id' = new_action->>'request_id'
                       OR grant_start < (a->>'hour')::timestamptz + make_interval(mins =>
                         (a->>'runtime_minutes')::integer + greatest(
                           (old_receipt->>'minimum_off_minutes')::integer,
                           (entry.value->>'minimum_off_minutes')::integer))) THEN
                    RAISE EXCEPTION 'BATTERY_RESERVATION_OLD_REQUEST_OR_REST_CONFLICT';
                END IF;
            END LOOP;
            action_sum := action_sum + action_micro;
            previous_action := new_action;
        END LOOP;
        IF action_sum <> (entry.value->>'reserved_micro_kwh')::numeric
           OR action_sum <> (entry.value->>'reserved_kwh')::numeric * 1000000 THEN
            RAISE EXCEPTION 'BATTERY_RESERVATION_ACTION_SUM_MISMATCH';
        END IF;
    END LOOP;
    SELECT SUM((value->>'reserved_micro_kwh')::numeric) INTO held_micro
      FROM jsonb_each(NEW.shared_energy_reservation_ledger);
    IF held_micro IS NULL OR held_micro > budget THEN
        RAISE EXCEPTION 'BATTERY_RESERVATION_BUDGET_EXCEEDED';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_battery_shared_energy_ledger ON irrigation_battery_systems;
CREATE TRIGGER trg_battery_shared_energy_ledger
    BEFORE INSERT OR UPDATE OR DELETE ON irrigation_battery_systems
    FOR EACH ROW EXECUTE FUNCTION guard_battery_shared_energy_ledger();

-- A project transfer of the parent system must not silently transfer an
-- already-bound physical battery (and any held share) to a different owner.
CREATE OR REPLACE FUNCTION guard_reserved_battery_system_owner()
RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    IF (NEW.project_id IS DISTINCT FROM OLD.project_id OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.id IS DISTINCT FROM OLD.id)
        AND EXISTS (SELECT 1 FROM irrigation_battery_systems b
             WHERE b.tenant_id=OLD.tenant_id AND b.energy_system_id=OLD.id
               AND ((b.evidence #>> '{bms_observation,physical_identity_digest}') ~ '^[0-9a-f]{64}$'
                    OR b.shared_energy_reservation_ledger <> '{}'::jsonb)) THEN
        RAISE EXCEPTION 'BATTERY_SYSTEM_OWNER_IMMUTABLE';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_reserved_battery_system_owner ON irrigation_energy_systems;
CREATE TRIGGER trg_reserved_battery_system_owner
    BEFORE UPDATE ON irrigation_energy_systems
    FOR EACH ROW EXECUTE FUNCTION guard_reserved_battery_system_owner();

COMMIT;
