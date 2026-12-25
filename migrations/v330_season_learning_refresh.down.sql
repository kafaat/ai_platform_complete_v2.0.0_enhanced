-- Retain all evaluations and reviews. Do not lose a pending refresh.
BEGIN;
SET LOCAL lock_timeout = '15s';
DROP TRIGGER IF EXISTS recommendation_outcome_learning_refresh ON recommendation_outcomes;
DO $$
BEGIN
    IF to_regclass('public.season_learning_refresh_requests') IS NOT NULL THEN
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
            RAISE EXCEPTION 'schema-owner role with BYPASSRLS required to check pending refreshes';
        END IF;
        LOCK TABLE public.season_learning_refresh_requests IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT FROM public.season_learning_refresh_requests WHERE request_id IS NOT NULL) THEN
            RAISE EXCEPTION 'season refresh requests pending, drain before rollback';
        END IF;
    END IF;
    -- Preserve durable event identities across a downgrade and re-upgrade.
    -- A fresh installation without any aliases still rolls back completely.
    IF to_regclass('public.season_learning_event_aliases') IS NOT NULL THEN
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
            RAISE EXCEPTION 'schema-owner role with BYPASSRLS required to check event aliases';
        END IF;
        LOCK TABLE public.season_learning_event_aliases IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT FROM public.season_learning_event_aliases) THEN
            RAISE NOTICE 'preserving season_learning_event_aliases for historical event identities';
        ELSE
            DROP TABLE public.season_learning_event_aliases;
        END IF;
    END IF;
END $$;
DROP FUNCTION IF EXISTS queue_season_learning_refresh();
DROP TABLE IF EXISTS season_learning_refresh_requests;
COMMIT;
