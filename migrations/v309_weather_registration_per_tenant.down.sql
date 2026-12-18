-- migrations/v309_weather_registration_per_tenant.down.sql
--
-- Restores the per-cell key of v9. LOSSY by construction: the per-cell key holds one
-- registration per cell, so every cell keeps its earliest registration (the field-less row
-- first, then the oldest registered_at, then field_id) and the others are deleted. Cache rows
-- whose cell no longer has a registration are deleted so the foreign key can be restored.
--
-- Runs as the migration owner. FORCE RLS would hide rows from the owner (no tenant set), so
-- FORCE is lifted for the rewrite and restored before COMMIT; the ALTERs hold the tables'
-- locks until then, so no session sees them unforced.

BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE weather_automation_locations NO FORCE ROW LEVEL SECURITY;
ALTER TABLE weather_automation_cache NO FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS weather_location_tenant_registration ON weather_automation_locations;
DROP POLICY IF EXISTS weather_location_no_tenant_update ON weather_automation_locations;
DROP POLICY IF EXISTS weather_location_no_global_delete ON weather_automation_locations;
ALTER TABLE weather_automation_locations ALTER COLUMN registered_at SET DEFAULT now();
DROP POLICY IF EXISTS weather_cache_registration_time ON weather_automation_cache;
DROP POLICY IF EXISTS weather_cache_worker_insert ON weather_automation_cache;
DROP POLICY IF EXISTS weather_cache_worker_update ON weather_automation_cache;
DROP POLICY IF EXISTS weather_cache_worker_delete ON weather_automation_cache;
ALTER TABLE weather_automation_cache DROP CONSTRAINT IF EXISTS weather_automation_cache_public_payload;

DELETE FROM weather_automation_locations l
USING (
    SELECT ctid, row_number() OVER (
        PARTITION BY location_key
        ORDER BY (field_id IS NOT NULL), registered_at NULLS LAST, field_id
    ) AS rank
    FROM weather_automation_locations
) ranked
WHERE l.ctid = ranked.ctid AND ranked.rank > 1;

DELETE FROM weather_automation_cache c
WHERE NOT EXISTS (
    SELECT 1 FROM weather_automation_locations l WHERE l.location_key = c.location_key
);

DROP INDEX IF EXISTS uq_weather_automation_locations_cell_field;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE contype = 'p' AND conrelid = 'weather_automation_locations'::regclass
    ) THEN
        ALTER TABLE weather_automation_locations
            ADD CONSTRAINT weather_automation_locations_pkey PRIMARY KEY (location_key);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE contype = 'f'
          AND conrelid = 'weather_automation_cache'::regclass
          AND confrelid = 'weather_automation_locations'::regclass
    ) THEN
        ALTER TABLE weather_automation_cache
            ADD CONSTRAINT weather_automation_cache_location_key_fkey
            FOREIGN KEY (location_key) REFERENCES weather_automation_locations (location_key)
            ON DELETE CASCADE;
    END IF;
END $$;

ALTER TABLE weather_automation_locations FORCE ROW LEVEL SECURITY;
ALTER TABLE weather_automation_cache FORCE ROW LEVEL SECURITY;

COMMIT;
