-- A durable, tenant-scoped cursor per field-season. A NULL head means no
-- season.closed has ever been processed. No outcomes, reviews or approvals are
-- rewritten. The canonical worker and the trigger lock the same cursor before
-- the worker reads evidence, including when both race to create the first row.
-- A peer farm may contribute to a previous pool. Keep the resolved raw labels
-- and all labels known at evaluation time on each cursor. This avoids copying
-- crop alias rules into SQL; a previously unseen name may be an alias.
BEGIN;
SET LOCAL lock_timeout = '15s';
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'v330 requires all-tenant visibility to seed historical season heads';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS season_learning_refresh_requests (
    tenant_id uuid NOT NULL,
    field_id text NOT NULL,
    season_id text NOT NULL,
    latest_learning_digest char(64),
    request_id uuid,
    queued_at timestamptz,
    pool_crops text[] NOT NULL DEFAULT '{}',
    known_crops text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (tenant_id, field_id, season_id),
    CHECK ((request_id IS NULL) = (queued_at IS NULL)),
    CHECK (request_id IS NULL OR latest_learning_digest IS NOT NULL),
    FOREIGN KEY (tenant_id, latest_learning_digest)
        REFERENCES decision_learning_runs (tenant_id, learning_digest) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS season_learning_refresh_pending
    ON season_learning_refresh_requests (tenant_id, queued_at, request_id)
    WHERE request_id IS NOT NULL;
ALTER TABLE season_learning_refresh_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE season_learning_refresh_requests FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON season_learning_refresh_requests;
CREATE POLICY tenant_isolation ON season_learning_refresh_requests
    USING (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid)
    WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid);

-- A second close event can yield an existing digest. Preserve its binding to
-- that exact run; replay must not consume a later correction for this season.
CREATE TABLE IF NOT EXISTS season_learning_event_aliases (
    tenant_id uuid NOT NULL,
    event_id text NOT NULL,
    learning_digest char(64) NOT NULL,
    PRIMARY KEY (tenant_id, event_id),
    FOREIGN KEY (tenant_id, learning_digest)
        REFERENCES decision_learning_runs (tenant_id, learning_digest) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS season_learning_event_alias_run
    ON season_learning_event_aliases (tenant_id, learning_digest);
ALTER TABLE season_learning_event_aliases ENABLE ROW LEVEL SECURITY;
ALTER TABLE season_learning_event_aliases FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON season_learning_event_aliases;
CREATE POLICY tenant_isolation ON season_learning_event_aliases
    USING (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid)
    WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid);

-- Trigger runs under the invoking writer. Role provisioning also grants the
-- normal table privileges when roles are created after the migration.
DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['sahool_app', 'sahool_platform'] LOOP
        IF to_regrole(r) IS NOT NULL THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE ON public.season_learning_refresh_requests TO %I', r);
            EXECUTE format('GRANT SELECT, INSERT ON public.season_learning_event_aliases TO %I', r);
        END IF;
    END LOOP;
    IF to_regrole('sahool_jobs') IS NOT NULL THEN
        GRANT SELECT (tenant_id, request_id, queued_at) ON public.season_learning_refresh_requests TO sahool_jobs;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION queue_season_learning_refresh()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE
    scope record;
    -- Only a finished result changes what another season's evaluation reads. An accept tap or an
    -- unfinished row must not send every closed season of the crop back for evaluation.
    teaches boolean := COALESCE(OLD.matured_within_lag AND OLD.predicted_yield_t_ha IS NOT NULL
                                AND OLD.actual_yield_t_ha IS NOT NULL, false)
                    OR COALESCE(NEW.matured_within_lag AND NEW.predicted_yield_t_ha IS NOT NULL
                                AND NEW.actual_yield_t_ha IS NOT NULL, false);
BEGIN
    IF TG_OP = 'UPDATE' AND
       ROW(OLD.tenant_id, OLD.field_id, OLD.season_id, OLD.farm_id, OLD.recommendation_id,
           OLD.crop, OLD.predicted_yield_t_ha, OLD.actual_yield_t_ha, OLD.matured_within_lag, OLD.accepted)
       IS NOT DISTINCT FROM
       ROW(NEW.tenant_id, NEW.field_id, NEW.season_id, NEW.farm_id, NEW.recommendation_id,
           NEW.crop, NEW.predicted_yield_t_ha, NEW.actual_yield_t_ha, NEW.matured_within_lag, NEW.accepted)
    THEN
        RETURN NULL;
    END IF;
    -- Serialize reads of the tenant crop pool with its writers before any
    -- cursor locks. The trigger runs after the outcome write, so an evaluation
    -- that saw the old row finishes first and its new cursor is invalidated.
    FOR scope IN
        SELECT DISTINCT tenant_id
        FROM (VALUES (OLD.tenant_id, OLD.season_id), (NEW.tenant_id, NEW.season_id))
          AS s(tenant_id, season_id)
        WHERE tenant_id IS NOT NULL AND season_id IS NOT NULL
        ORDER BY 1
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended('season-learning-pool:' || scope.tenant_id::text, 0));
        UPDATE public.season_learning_refresh_requests AS q
           SET request_id = gen_random_uuid(), queued_at = clock_timestamp()
         WHERE teaches AND q.tenant_id = scope.tenant_id AND q.latest_learning_digest IS NOT NULL
           AND q.request_id IS NULL AND cardinality(q.pool_crops) > 0
           AND ((OLD.tenant_id = q.tenant_id AND OLD.season_id IS NOT NULL AND OLD.crop = ANY(q.pool_crops))
                OR (NEW.tenant_id = q.tenant_id AND NEW.season_id IS NOT NULL AND NEW.crop IS NOT NULL
                    AND (NEW.crop = ANY(q.pool_crops) OR NEW.crop <> ALL(q.known_crops))));
    END LOOP;
    -- The prior scope also needs a fresh verdict when evidence is withdrawn
    -- or corrected. The order is fixed for two-scope moves.
    FOR scope IN
        SELECT DISTINCT tenant_id, field_id, season_id
        FROM (VALUES
          (OLD.tenant_id, OLD.field_id, OLD.season_id),
          (NEW.tenant_id, NEW.field_id, NEW.season_id)
        ) AS s(tenant_id, field_id, season_id)
        WHERE tenant_id IS NOT NULL AND field_id IS NOT NULL AND season_id IS NOT NULL
        ORDER BY 1, 2, 3
    LOOP
        INSERT INTO public.season_learning_refresh_requests AS q (tenant_id, field_id, season_id)
        VALUES (scope.tenant_id, scope.field_id, scope.season_id)
        ON CONFLICT (tenant_id, field_id, season_id) DO UPDATE
            SET request_id = COALESCE(q.request_id, gen_random_uuid()),
                queued_at = COALESCE(q.queued_at, clock_timestamp())
            WHERE q.latest_learning_digest IS NOT NULL;
    END LOOP;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS recommendation_outcome_learning_refresh ON recommendation_outcomes;
CREATE TRIGGER recommendation_outcome_learning_refresh
    AFTER INSERT OR UPDATE OR DELETE ON recommendation_outcomes
    FOR EACH ROW EXECUTE FUNCTION queue_season_learning_refresh();

-- Seed historical heads once. Recheck them once to recover a late result
-- recorded before this migration. Re-running v330 never requeues a clean cursor.
INSERT INTO season_learning_refresh_requests
    (tenant_id, field_id, season_id, latest_learning_digest, request_id, queued_at)
SELECT DISTINCT ON (tenant_id, field_id, season_id)
       tenant_id, field_id, season_id, learning_digest, gen_random_uuid(), clock_timestamp()
FROM decision_learning_runs
ORDER BY tenant_id, field_id, season_id, created_at DESC, id DESC
ON CONFLICT (tenant_id, field_id, season_id) DO NOTHING;
COMMIT;
