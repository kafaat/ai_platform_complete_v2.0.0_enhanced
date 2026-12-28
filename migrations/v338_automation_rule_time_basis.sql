-- v338 (ADR-0063). The clock the hours, the days and the daily limit of a rule are written on.
-- Rules that exist were read in UTC and stay so until a person reviews and converts them;
-- a rule written from now on is on the clock of the farm its field stands on (farms.timezone).
-- What happened and how long it lasted (last_triggered, cooldown_sec) stays UTC and elapsed time.
--
-- While it waits for the table, everything behind it waits too, a reading that closes a valve
-- included; actuator-service gives up on a step after 5 s. So it waits 2 s at most: run it again.
-- One transaction, so that no rule is written between the two statements.
BEGIN;
SET LOCAL lock_timeout = '2s';
ALTER TABLE automation_rules
    ADD COLUMN IF NOT EXISTS time_basis TEXT NOT NULL DEFAULT 'utc'
        CONSTRAINT automation_rules_time_basis_known CHECK (time_basis IN ('utc', 'farm_local'));
ALTER TABLE automation_rules ALTER COLUMN time_basis SET DEFAULT 'farm_local';

COMMENT ON COLUMN automation_rules.time_basis IS
    'Clock of time_window_*, days_of_week and max_daily_runs: utc (rules from before v338) or farm_local (farms.timezone).';
COMMIT;
