BEGIN;
SET LOCAL lock_timeout = '15s';
DO $$
BEGIN
    IF to_regclass('public.harvest_outcome_links') IS NOT NULL THEN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=current_user AND (rolsuper OR rolbypassrls)) THEN
            RAISE EXCEPTION 'rollback requires visibility of all tenants';
        END IF;
        LOCK TABLE public.harvest_outcome_links IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM harvest_outcome_links) THEN
            RAISE EXCEPTION 'Archive harvest links and drain pending deliveries before rollback';
        END IF;
        DROP TABLE harvest_outcome_links;
    END IF;
END $$;
COMMIT;
