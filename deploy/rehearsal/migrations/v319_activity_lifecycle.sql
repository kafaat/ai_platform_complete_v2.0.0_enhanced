-- ACTIVITY-LIFECYCLE-CREATE-ONLY-01: a field activity has a lifecycle on its own row.
--
-- Before: an activity could only be created. Marking a planned activity done meant a second
-- row, so the plan and its execution were two activities, and nothing recorded who executed
-- it, when, or with what actual quantity. This adds, on the same row:
--   * status planned -> in_progress -> done; planned|in_progress -> cancelled
--     (planned -> skipped stays readable and allowed for older clients);
--   * version, bumped by exactly one on every lifecycle change (optimistic concurrency);
--   * started_*/completed_*/cancelled_* (who and when), actuals (what was applied);
--   * input_journal: append-only movements of the inputs this activity consumed - one
--     "completion" entry at most, then "correction" entries carrying the delta.
-- Existing rows keep their status and details; every new column is nullable or defaulted, no
-- row is rewritten. An executed activity is not deleted on its own (its field's cascade still
-- removes it). A row's lifecycle change from any writer is checked here as well as in the
-- platform (api/field_aggregate.py), so a second completion, a terminal status moving again or
-- a cancelled activity consuming inputs is refused by the database.
--
-- Locks: the ALTERs take ACCESS EXCLUSIVE on activities until COMMIT, so its readers wait too
-- while the four CHECKs scan the table once (the new columns rewrite nothing). It waits at most
-- 15 s for that lock, as v237 onwards do; past that it fails, nothing of it stays, and it can be
-- run again. No other table is locked.
BEGIN;
SET LOCAL lock_timeout = '15s';

-- Keep each ADD discoverable by the read-only migration schema probe.
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ;
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS started_by VARCHAR(100);
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ;
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS completed_by VARCHAR(100);
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS cancelled_by VARCHAR(100);
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS status_reason TEXT;
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS actuals JSONB;
ALTER TABLE activities
    ADD COLUMN IF NOT EXISTS input_journal JSONB NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE activities
    DROP CONSTRAINT IF EXISTS activities_status_check,
    DROP CONSTRAINT IF EXISTS ck_activities_version_positive,
    DROP CONSTRAINT IF EXISTS ck_activities_input_journal_array,
    DROP CONSTRAINT IF EXISTS ck_activities_one_completion,
    DROP CONSTRAINT IF EXISTS ck_activities_only_done_consumes;

ALTER TABLE activities
    ADD CONSTRAINT activities_status_check
        CHECK (status IN ('planned', 'in_progress', 'done', 'skipped', 'cancelled')),
    ADD CONSTRAINT ck_activities_version_positive CHECK (version >= 1),
    ADD CONSTRAINT ck_activities_input_journal_array
        CHECK (jsonb_typeof(input_journal) = 'array'),
    -- An activity's inputs are consumed by one completion; later changes are corrections.
    ADD CONSTRAINT ck_activities_one_completion
        CHECK (jsonb_array_length(
            jsonb_path_query_array(input_journal, '$[*] ? (@.kind == "completion")')) <= 1),
    -- Only an executed activity consumes inputs: planned, started, skipped or cancelled none.
    ADD CONSTRAINT ck_activities_only_done_consumes
        CHECK (status = 'done' OR input_journal = '[]'::jsonb);

CREATE OR REPLACE FUNCTION activities_lifecycle_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    i INTEGER;
    old_len INTEGER := jsonb_array_length(OLD.input_journal);
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
        (OLD.status = 'planned' AND NEW.status IN ('in_progress', 'done', 'skipped', 'cancelled'))
        OR (OLD.status = 'in_progress' AND NEW.status IN ('done', 'cancelled'))
    ) THEN
        RAISE EXCEPTION 'activity_transition_refused: % -> %', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    -- Any change but updated_at (a version jump included) needs the version bump of exactly one,
    -- so no column of a lifecycle row moves unseen. The one exception is a foreign-key action from another table (depth > 1): a
    -- deleted season sets season_id to NULL, and nothing else may change with it.
    IF (to_jsonb(NEW) - 'updated_at') IS DISTINCT FROM (to_jsonb(OLD) - 'updated_at')
       AND NEW.version IS DISTINCT FROM OLD.version + 1
       AND NOT (pg_trigger_depth() > 1
                AND (to_jsonb(NEW) - 'updated_at' - 'season_id')
                    = (to_jsonb(OLD) - 'updated_at' - 'season_id')) THEN
        RAISE EXCEPTION 'activity_version_not_bumped: % -> %', OLD.version, NEW.version
            USING ERRCODE = 'check_violation';
    END IF;
    -- An execution is recorded by its completion entry, whoever writes it.
    IF NEW.status = 'done' AND OLD.status <> 'done'
       AND NOT NEW.input_journal @> '[{"kind": "completion"}]'::jsonb THEN
        RAISE EXCEPTION 'activity_completion_requires_journal_entry'
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.status = 'done'
       AND (NEW.details, NEW.actuals, NEW.performed_on, NEW.activity_type, NEW.field_id,
            NEW.tenant_id, NEW.completed_at, NEW.completed_by)
           IS DISTINCT FROM (OLD.details, OLD.actuals, OLD.performed_on, OLD.activity_type,
            OLD.field_id, OLD.tenant_id, OLD.completed_at, OLD.completed_by)
       AND jsonb_array_length(NEW.input_journal) <= old_len THEN
        RAISE EXCEPTION 'activity_done_change_requires_correction'
            USING ERRCODE = 'check_violation';
    END IF;
    -- A moved execution date keeps both dates in the entry that moved it: the pre-harvest
    -- interval gate reads them.
    IF OLD.status = 'done' AND NEW.performed_on IS DISTINCT FROM OLD.performed_on
       AND NOT (NEW.input_journal -> -1) @> jsonb_build_object(
           'performed_on_from', OLD.performed_on, 'performed_on_to', NEW.performed_on) THEN
        RAISE EXCEPTION 'activity_moved_date_requires_both_dates'
            USING ERRCODE = 'check_violation';
    END IF;
    IF jsonb_array_length(NEW.input_journal) < old_len THEN
        RAISE EXCEPTION 'activity_input_journal_is_append_only' USING ERRCODE = 'check_violation';
    END IF;
    FOR i IN 0 .. old_len - 1 LOOP
        IF NEW.input_journal -> i IS DISTINCT FROM OLD.input_journal -> i THEN
            RAISE EXCEPTION 'activity_input_journal_is_append_only'
                USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_activities_lifecycle_guard ON activities;
CREATE TRIGGER trg_activities_lifecycle_guard
    BEFORE UPDATE ON activities
    FOR EACH ROW EXECUTE FUNCTION activities_lifecycle_guard();

-- An executed activity (or one with input movements) is a record of what was applied: it is
-- not deleted on its own. Deleting its field (ON DELETE CASCADE, depth > 1) still removes it.
CREATE OR REPLACE FUNCTION activities_executed_delete_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF pg_trigger_depth() = 1
       AND (OLD.status = 'done' OR jsonb_array_length(OLD.input_journal) > 0) THEN
        RAISE EXCEPTION 'activity_executed_is_not_deleted: %', OLD.activity_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN OLD;
END;
$$;

DROP TRIGGER IF EXISTS trg_activities_executed_delete_guard ON activities;
CREATE TRIGGER trg_activities_executed_delete_guard
    BEFORE DELETE ON activities
    FOR EACH ROW EXECUTE FUNCTION activities_executed_delete_guard();

COMMENT ON COLUMN activities.version IS
    'Lifecycle version; every lifecycle change bumps it by one (optimistic concurrency). v319.';
COMMENT ON COLUMN activities.input_journal IS
    'Append-only input movements: at most one completion, then corrections carrying deltas. v319.';

COMMIT;
