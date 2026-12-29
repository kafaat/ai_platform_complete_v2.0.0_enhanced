-- Refuse rollback if it would erase a measurement, mode change or review.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
DO $$
BEGIN
    IF to_regclass('public.field_measurement_events') IS NOT NULL THEN
        LOCK TABLE public.field_measurement_events IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM public.field_measurement_events) THEN
            RAISE EXCEPTION 'v339 rollback refused: field measurements exist';
        END IF;
    END IF;
END $$;
DROP TABLE IF EXISTS field_measurement_events;
DROP FUNCTION IF EXISTS field_measurement_guard();
COMMIT;
