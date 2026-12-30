-- Switch off first. Preserve any evidence until an operator has arranged archival.
BEGIN;
SET LOCAL lock_timeout = '2s';
DO $$
BEGIN
    IF to_regclass('public.extension_events') IS NOT NULL THEN
        LOCK TABLE public.extension_events IN ACCESS EXCLUSIVE MODE;
        SET LOCAL row_security = off;
        IF EXISTS (SELECT 1 FROM public.extension_events) THEN
            RAISE EXCEPTION 'extension_events_not_empty';
        END IF;
        DROP TABLE public.extension_events;
    END IF;
END; $$;
DROP FUNCTION IF EXISTS extension_event_immutable();
COMMIT;
