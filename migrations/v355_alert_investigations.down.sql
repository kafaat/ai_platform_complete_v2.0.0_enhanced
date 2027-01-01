-- Never discard an investigation through an automated rollback.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL row_security = off;
DO $$
BEGIN
    IF to_regclass('public.alert_investigations') IS NOT NULL THEN
        LOCK TABLE public.alert_investigations IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.alert_investigations) THEN
            RAISE EXCEPTION 'preserve_alert_investigations';
        END IF;
        DROP TABLE public.alert_investigations;
    END IF;
END; $$;
DROP FUNCTION IF EXISTS alert_investigation_immutable();
DROP INDEX IF EXISTS uq_alert_case_parent;
COMMIT;
