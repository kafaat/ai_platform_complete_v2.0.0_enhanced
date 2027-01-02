-- Preserve recordings on rollback. A nonempty archive requires owner action.
BEGIN;
SET LOCAL row_security = off;
DO $$ BEGIN
    IF to_regclass('public.scout_incident_media') IS NOT NULL THEN
        LOCK TABLE public.scout_incident_media IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.scout_incident_media) THEN
            RAISE EXCEPTION 'incident archive is not empty';
        END IF;
        DROP TABLE public.scout_incident_media;
    END IF;
END $$;
COMMIT;
