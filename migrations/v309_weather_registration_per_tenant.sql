-- migrations/v309_weather_registration_per_tenant.sql
--
-- Lab receipt 1875-v2: weather_automation_locations was keyed by the rounded ~110 m cell
-- alone (PRIMARY KEY (location_key), v9) for every tenant, and registration inserted with
-- ON CONFLICT (location_key) DO NOTHING. A tenant registering a field in a cell another
-- tenant already held got registered=false, and in a free cell true: the answer revealed
-- the other tenant's occupancy.
--
-- A registration is now unique per (cell, field). fields.field_id is the primary key of
-- fields and each field has one tenant, so this is per tenant too: two tenants in one cell
-- each hold their own row and their own answer. The field-less (global) rows keep one row
-- per cell through NULLS NOT DISTINCT (PostgreSQL 15+, as v195 already requires).
--
-- weather_automation_cache stays keyed by location_key: it holds public weather for the
-- cell, fetched once per cell whatever the number of registrations in it. Its foreign key
-- to the cell's primary key cannot survive a non-unique location_key, so it is dropped;
-- its tenant_isolation policy (v73) already ties visibility to a visible registration in
-- the same cell, so a cache row without one is invisible to every tenant.
--
-- RLS: the v73 policies on both tables are unchanged (per-row, through field_id ->
-- fields.tenant_id, FORCE'd, missing_ok current_setting). No row is rewritten: the old
-- primary key already made every (location_key, field_id) pair unique, so the new index
-- builds over existing data as it is. Re-run safe: each step checks the catalog.
--
-- ROLLOUT ORDER: apply only once every running sahool-platform build inserts with a
-- target-less ON CONFLICT DO NOTHING (weather_automation._LOCATION_CONFLICT_CLAUSE, shipped
-- with this migration). An older build names ON CONFLICT (location_key), which no longer has
-- a matching unique index here: its registration endpoint returns 503 and field creation
-- (which registers weather in the same transaction) fails. The new build runs on both schemas.
-- Verify that every running Platform also rounds cell coordinates in HTTP responses and
-- writes field-independent cache payloads before authorizing application of v309.

BEGIN;
SET LOCAL lock_timeout = '15s';

-- Inspect under the same lock that protects the schema change. An owner subject to
-- FORCE must see every cache entry. The transaction restores FORCE before releasing the lock.
ALTER TABLE weather_automation_cache NO FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
    IF EXISTS (SELECT FROM weather_automation_cache WHERE data_json ?| ARRAY['field_id', 'tenant_id', 'lat', 'lon', 'latitude', 'longitude']) THEN
        RAISE EXCEPTION 'v309 requires a field-independent weather cache; legacy identifiers or coordinates remain';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'weather_automation_cache'::regclass
          AND conname = 'weather_automation_cache_public_payload'
    ) THEN
        ALTER TABLE weather_automation_cache
            ADD CONSTRAINT weather_automation_cache_public_payload
            CHECK (NOT (data_json ?| ARRAY['field_id', 'tenant_id', 'lat', 'lon', 'latitude', 'longitude']));
    END IF;
END $$;

-- 1) The cache's foreign key to the cell primary key (named by catalog, not by guess).
DO $$
DECLARE
    fk record;
BEGIN
    FOR fk IN
        SELECT conname FROM pg_constraint
        WHERE contype = 'f'
          AND conrelid = 'weather_automation_cache'::regclass
          AND confrelid = 'weather_automation_locations'::regclass
    LOOP
        EXECUTE format('ALTER TABLE weather_automation_cache DROP CONSTRAINT %I', fk.conname);
    END LOOP;
END $$;

-- 2) The per-cell primary key, only while it is exactly (location_key).
DO $$
DECLARE
    pk name;
BEGIN
    SELECT c.conname INTO pk
    FROM pg_constraint c
    WHERE c.contype = 'p'
      AND c.conrelid = 'weather_automation_locations'::regclass
      AND c.conkey = ARRAY[(
          SELECT a.attnum FROM pg_attribute a
          WHERE a.attrelid = 'weather_automation_locations'::regclass
            AND a.attname = 'location_key'
      )]::int2[];
    IF pk IS NOT NULL THEN
        EXECUTE format('ALTER TABLE weather_automation_locations DROP CONSTRAINT %I', pk);
    END IF;
END $$;

-- 3) One registration per (cell, field); one field-less row per cell. Leading column
-- location_key also serves the cache joins and the scheduler's per-cell read.
CREATE UNIQUE INDEX IF NOT EXISTS uq_weather_automation_locations_cell_field
    ON weather_automation_locations (location_key, field_id) NULLS NOT DISTINCT;

ALTER TABLE weather_automation_locations ALTER COLUMN location_key SET NOT NULL;

COMMENT ON INDEX uq_weather_automation_locations_cell_field IS
    'v309: a weather registration is unique per (rounded cell, field), so per tenant; '
    'registration answers never depend on another tenant''s rows (lab receipt 1875-v2).';

-- Preserve forced visibility (v73) and enforce the shared-cache boundaries.
ALTER TABLE weather_automation_locations ENABLE ROW LEVEL SECURITY;
ALTER TABLE weather_automation_locations FORCE ROW LEVEL SECURITY;
ALTER TABLE weather_automation_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE weather_automation_cache FORCE ROW LEVEL SECURITY;

-- Registration timestamps are the observation access boundary. Normal tenant writers
-- can insert owned registrations but cannot backdate or retarget an existing row.
ALTER TABLE weather_automation_locations ALTER COLUMN registered_at SET DEFAULT statement_timestamp();
DROP POLICY IF EXISTS weather_location_tenant_registration ON weather_automation_locations;
CREATE POLICY weather_location_tenant_registration ON weather_automation_locations
    AS RESTRICTIVE FOR INSERT WITH CHECK (
        field_id IS NOT NULL
        AND NULLIF(current_setting('app.current_tenant', true), '') IS NOT NULL
        AND registered_at = statement_timestamp()
    );
DROP POLICY IF EXISTS weather_location_no_tenant_update ON weather_automation_locations;
CREATE POLICY weather_location_no_tenant_update ON weather_automation_locations
    AS RESTRICTIVE FOR UPDATE USING (false) WITH CHECK (false);
DROP POLICY IF EXISTS weather_location_no_global_delete ON weather_automation_locations;
CREATE POLICY weather_location_no_global_delete ON weather_automation_locations
    AS RESTRICTIVE FOR DELETE USING (field_id IS NOT NULL);

-- Restricted tenant readers can only use observations taken after a visible
-- registration. The dedicated scheduler's BYPASSRLS pool is the write path.
DROP POLICY IF EXISTS weather_cache_registration_time ON weather_automation_cache;
CREATE POLICY weather_cache_registration_time ON weather_automation_cache
    AS RESTRICTIVE FOR SELECT USING (
        (data_json->>'canonical_state_id' IS NULL OR data_json->>'location_basis' = 'rounded_cell_v1')
        AND EXISTS (
            SELECT 1 FROM weather_automation_locations l
            WHERE l.location_key = weather_automation_cache.location_key
              AND l.field_id IS NOT NULL
              AND (l.registered_at IS NULL OR weather_automation_cache.fetched_at >= l.registered_at)
        )
    );
DROP POLICY IF EXISTS weather_cache_worker_insert ON weather_automation_cache;
CREATE POLICY weather_cache_worker_insert ON weather_automation_cache
    AS RESTRICTIVE FOR INSERT WITH CHECK (false);
DROP POLICY IF EXISTS weather_cache_worker_update ON weather_automation_cache;
CREATE POLICY weather_cache_worker_update ON weather_automation_cache
    AS RESTRICTIVE FOR UPDATE USING (false) WITH CHECK (false);
DROP POLICY IF EXISTS weather_cache_worker_delete ON weather_automation_cache;
CREATE POLICY weather_cache_worker_delete ON weather_automation_cache
    AS RESTRICTIVE FOR DELETE USING (false);

DO $$
DECLARE account text;
BEGIN
    FOR account IN SELECT rolname FROM pg_roles
        WHERE rolname IN ('sahool_app', 'sahool_jobs', 'sahool_platform')
    LOOP
        EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.weather_automation_cache FROM %I', account);
    END LOOP;
END $$;

COMMIT;
