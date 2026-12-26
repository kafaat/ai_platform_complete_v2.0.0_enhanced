-- v336 rollback. Not listed in MANIFEST.txt (forward-only manifest, as for every *.down.sql).
-- Refused while a quality record or a grant of its two specialties exists: neither is ever dropped, and
-- v317's list has no room for the grant. With v336 gone raster-service refuses every drone image.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE user_specialty_events IN ACCESS EXCLUSIVE MODE;
DO $$
DECLARE recorded boolean := false;
BEGIN
    IF to_regclass('public.drone_quality_events') IS NOT NULL THEN
        EXECUTE 'LOCK TABLE public.drone_quality_events IN ACCESS EXCLUSIVE MODE';
        EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.drone_quality_events)' INTO recorded;
    END IF;
    IF recorded THEN
        RAISE EXCEPTION 'v336 rollback refused: drone quality records exist';
    END IF;
    IF EXISTS (SELECT 1 FROM user_specialty_events 
                WHERE specialty IN ('geospatial_quality', 'geospatial_lab_review')) THEN
        RAISE EXCEPTION 'v336 rollback refused: a drone quality specialty was granted';
    END IF;
END $$;
DROP TABLE IF EXISTS drone_quality_events;
DROP FUNCTION IF EXISTS drone_quality_event_guard();
DROP FUNCTION IF EXISTS drone_quality_events_immutable();
ALTER TABLE user_specialty_events
    DROP CONSTRAINT IF EXISTS user_specialty_events_specialty_check;
ALTER TABLE user_specialty_events
    ADD CONSTRAINT user_specialty_events_specialty_check
        CHECK (specialty IN ('water_quality', 'soil', 'irrigation', 'pesticides', 'energy'));
COMMIT;
