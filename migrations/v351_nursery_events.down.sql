BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL row_security = off;
DO $$
BEGIN
    IF to_regclass('public.nursery_events') IS NOT NULL THEN
        LOCK TABLE nursery_events IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT FROM nursery_events) THEN
            RAISE EXCEPTION 'Rollback would discard nursery evidence';
        END IF;
    END IF;
END $$;
DROP TABLE IF EXISTS nursery_events;
DROP FUNCTION IF EXISTS nursery_event_immutable();
COMMIT;
