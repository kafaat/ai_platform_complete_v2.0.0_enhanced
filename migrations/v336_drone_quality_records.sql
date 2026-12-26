-- v336 (ADR-0061, owner decision 2026-12-26): the recorded inspection that may stand in place of a
-- cloud mask for ONE drone image, and for nothing else. A drone camera has no cloud mask, so raster
-- refuses its images as evidence. The record replaces the proof of the mask only: the share of the
-- field that holds valid pixels is still measured by raster-service and still has to reach 60 %.
--
-- One row per event of one record, as in v321:
--   recorded  a person who holds the 'geospatial_quality' specialty inspected the image
--   reviewed  another person, who holds the lab's own specialty 'geospatial_lab_review', passed or
--             refused that inspection (once)
--   withdrawn the record no longer counts (once)
-- Nothing is updated or deleted; a correction is a new record, and the newest record decides.
--
-- raster-service is the only writer and reader. The image's columns are copied from raster_assets
-- and measured from the stored file (digest, pixel size, reference system), never taken from the
-- request. The five checks, calibration and bands among them, are the inspector's own statement.
--
-- Enforced here, not only in Python:
--   * tenant isolation both ways, forced; the author is the session's user;
--   * the author of a record holds the inspector's specialty now, and of a review the lab's, by
--     v317's own events; neither stands in for the other. The event that proves it is kept
--     (authority_event_seq): who granted it, when and why is read there;
--   * the reviewer is not the recorder; no review after a withdrawal;
--   * the image is a drone image, and a passed record has five passed checks;
--   * UPDATE, DELETE and TRUNCATE are refused by trigger for every role, the owner included.
--
-- Adds two names to v317's list of specialties. Nobody holds either until an owner grants it, so
-- applying this file changes no behaviour. Rollback: v336_drone_quality_records.down.sql.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE user_specialty_events
    DROP CONSTRAINT IF EXISTS user_specialty_events_specialty_check;
ALTER TABLE user_specialty_events
    ADD CONSTRAINT user_specialty_events_specialty_check
        CHECK (specialty IN ('water_quality', 'soil', 'irrigation', 'pesticides', 'energy',
                             'geospatial_quality', 'geospatial_lab_review'));

CREATE TABLE IF NOT EXISTS drone_quality_events (
    event_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_seq BIGINT GENERATED ALWAYS AS IDENTITY,
    tenant_id UUID NOT NULL,
    field_id TEXT NOT NULL,
    record_event TEXT NOT NULL CHECK (record_event IN ('recorded', 'reviewed', 'withdrawn')),
    record_id UUID REFERENCES drone_quality_events (event_id),
    actor_user_id TEXT NOT NULL CHECK (btrim(actor_user_id) <> ''),
    authority_event_seq BIGINT,
    recorded_at TIMESTAMPTZ NOT NULL,
    passed BOOLEAN,
    justification TEXT NOT NULL CHECK (length(btrim(justification)) BETWEEN 10 AND 2000),
    evidence TEXT CHECK (length(btrim(evidence)) BETWEEN 5 AND 2000),
    image_source TEXT,
    scene_id TEXT,
    index_name TEXT,
    capture_date DATE,
    geometry_revision INTEGER,
    field_geometry_hash TEXT,
    product_uri TEXT,
    product_sha256 TEXT,
    field_area_m2 DOUBLE PRECISION,
    field_valid_ratio DOUBLE PRECISION,
    pixel_width_m DOUBLE PRECISION,
    pixel_height_m DOUBLE PRECISION,
    reference_system TEXT,
    checks JSONB,
    CONSTRAINT drone_quality_event_shape CHECK ((CASE record_event
        WHEN 'recorded' THEN
            record_id IS NULL AND passed IS NOT NULL AND evidence IS NOT NULL
            AND authority_event_seq IS NOT NULL
            AND image_source = 'drone_orthomosaic' AND btrim(scene_id) <> ''
            AND btrim(index_name) <> '' AND capture_date IS NOT NULL AND geometry_revision >= 0
            AND btrim(product_uri) <> '' AND product_sha256 ~ '^[0-9a-f]{64}$'
            AND field_area_m2 > 0 AND field_valid_ratio BETWEEN 0 AND 1
            AND pixel_width_m > 0 AND pixel_height_m > 0 AND btrim(reference_system) <> ''
        WHEN 'reviewed' THEN
            record_id IS NOT NULL AND passed IS NOT NULL AND evidence IS NOT NULL
            AND authority_event_seq IS NOT NULL
        ELSE record_id IS NOT NULL AND passed IS NULL
        END) IS TRUE),
    CONSTRAINT drone_quality_checks CHECK ((
        CASE WHEN record_event <> 'recorded' THEN checks IS NULL
        ELSE jsonb_typeof(checks) = 'object'
             AND jsonb_typeof(checks #> '{cloud_and_shadow,passed}') = 'boolean'
             AND jsonb_typeof(checks #> '{spatial_resolution,passed}') = 'boolean'
             AND jsonb_typeof(checks #> '{calibration,passed}') = 'boolean'
             AND jsonb_typeof(checks #> '{georeferencing,passed}') = 'boolean'
             AND jsonb_typeof(checks #> '{spectral_bands,passed}') = 'boolean'
             AND (NOT passed OR NOT jsonb_path_exists(checks, '$.*.passed ? (@ != true)'))
        END) IS TRUE)
);
COMMENT ON TABLE drone_quality_events IS
    'ADR-0061: append-only quality records of drone images; replace the cloud mask proof only';
COMMENT ON COLUMN drone_quality_events.actor_user_id IS
    'The verified JWT sub of the caller, never a value from the request body';
COMMENT ON COLUMN drone_quality_events.field_valid_ratio IS
    'What raster-service had measured when the record was made; readers use their own measurement';

COMMENT ON COLUMN drone_quality_events.reference_system IS
    'With pixel_width_m and pixel_height_m: what raster-service found in the stored file itself';

CREATE UNIQUE INDEX IF NOT EXISTS uq_drone_quality_one_event
    ON drone_quality_events (record_id, record_event) WHERE record_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_drone_quality_image
    ON drone_quality_events (tenant_id, field_id, index_name, capture_date, event_seq DESC)
    WHERE record_event = 'recorded';

ALTER TABLE drone_quality_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE drone_quality_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON drone_quality_events;
CREATE POLICY tenant_isolation ON drone_quality_events
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''));

-- Runs with the writer's own rights: another tenant's record is not found under RLS, and v317's
-- policy shows a session only its own grants. pg_temp is named last: left out, it is searched
-- first, and a session's own temporary table would answer in place of the grants.
CREATE OR REPLACE FUNCTION drone_quality_event_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    recorder text;
    needed text[] := CASE NEW.record_event
        WHEN 'recorded' THEN ARRAY['geospatial_quality']
        WHEN 'reviewed' THEN ARRAY['geospatial_lab_review']
        ELSE ARRAY['geospatial_quality', 'geospatial_lab_review'] END;  -- a withdrawal: either
BEGIN
    IF NEW.actor_user_id IS DISTINCT FROM NULLIF(current_setting('app.current_user_id', true), '')
    THEN
        RAISE EXCEPTION 'drone_quality_author_is_not_the_session_user' USING ERRCODE = '42501';
    END IF;
    IF NEW.record_event <> 'recorded' THEN
        -- Locks the record, so that a review and a withdrawal of it come one after the other.
        PERFORM pg_advisory_xact_lock(hashtextextended('drone_quality:' || NEW.record_id, 0));
        SELECT actor_user_id INTO recorder FROM drone_quality_events
         WHERE event_id = NEW.record_id AND tenant_id = NEW.tenant_id
           AND field_id = NEW.field_id AND record_event = 'recorded';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'drone_quality_record_not_found' USING ERRCODE = 'P0002';
        END IF;
    END IF;
    IF NEW.record_event = 'reviewed' THEN
        IF lower(btrim(recorder)) = lower(btrim(NEW.actor_user_id)) THEN
            RAISE EXCEPTION 'drone_quality_reviewer_is_the_recorder' USING ERRCODE = '42501';
        END IF;
        IF EXISTS (SELECT 1 FROM drone_quality_events
                    WHERE record_id = NEW.record_id AND record_event = 'withdrawn') THEN
            RAISE EXCEPTION 'drone_quality_record_withdrawn' USING ERRCODE = '23514';
        END IF;
    END IF;
    -- Wait for schema changes before taking the grant query's snapshot. A concurrent
    -- REINDEX can still block that query after the table lock. Sample the server clock
    -- once inside the query so expiry and the recorded event share the post-wait time.
    LOCK TABLE public.user_specialty_events IN ACCESS SHARE MODE;
    WITH checked AS MATERIALIZED (SELECT clock_timestamp() AS checked_at),
    newest AS (
        SELECT DISTINCT ON (specialty) event_seq, action, expires_at
          FROM user_specialty_events
         WHERE tenant_id = NEW.tenant_id AND user_id = NEW.actor_user_id
           AND specialty = ANY (needed)
         ORDER BY specialty, event_seq DESC
    )
    SELECT checked_at, (SELECT max(event_seq) FROM newest
                         WHERE action = 'grant'
                           AND (expires_at IS NULL OR expires_at > checked_at))
      INTO NEW.recorded_at, NEW.authority_event_seq
      FROM checked;
    -- A recorder may always take back their own record.
    IF NEW.authority_event_seq IS NULL
       AND NOT (NEW.record_event = 'withdrawn' AND recorder = NEW.actor_user_id) THEN
        RAISE EXCEPTION '%', CASE NEW.record_event
            WHEN 'reviewed' THEN 'drone_quality_lab_specialty_required'
            ELSE 'drone_quality_specialty_required' END USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END
$$;
DROP TRIGGER IF EXISTS drone_quality_event_guard ON drone_quality_events;
CREATE TRIGGER drone_quality_event_guard BEFORE INSERT ON drone_quality_events
    FOR EACH ROW EXECUTE FUNCTION drone_quality_event_guard();

CREATE OR REPLACE FUNCTION drone_quality_events_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'drone_quality_events is append-only (% refused)', TG_OP
        USING ERRCODE = '55000';
END
$$;
DROP TRIGGER IF EXISTS drone_quality_events_no_change ON drone_quality_events;
CREATE TRIGGER drone_quality_events_no_change BEFORE UPDATE OR DELETE ON drone_quality_events
    FOR EACH ROW EXECUTE FUNCTION drone_quality_events_immutable();
DROP TRIGGER IF EXISTS drone_quality_events_no_truncate ON drone_quality_events;
CREATE TRIGGER drone_quality_events_no_truncate BEFORE TRUNCATE ON drone_quality_events
    FOR EACH STATEMENT EXECUTE FUNCTION drone_quality_events_immutable();

-- As in v317: default privileges hand UPDATE/DELETE/TRUNCATE to the application roles; take them
-- back (the triggers refuse them anyway).
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT DISTINCT a.grantee::regrole::text AS grantee
    FROM pg_class c, aclexplode(c.relacl) a
    WHERE c.oid = 'public.drone_quality_events'::regclass
      AND a.privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE')
      AND a.grantee <> 0 AND a.grantee <> c.relowner
      AND NOT COALESCE((SELECT x.rolsuper FROM pg_roles x WHERE x.oid = a.grantee), false)
  LOOP
    EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON public.drone_quality_events FROM %s',
                   r.grantee);
  END LOOP;
END $$;

COMMIT;
