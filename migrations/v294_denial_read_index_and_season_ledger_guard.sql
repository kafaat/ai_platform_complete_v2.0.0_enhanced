-- v294: two audit findings of 2026-11-30 that need the database, not only the application.
--
-- DATA-05 — the security-denial read (core/tenant_audit.py):
--     WHERE tenant_id = $1 AND action LIKE 'denial:%' ORDER BY created_at DESC, id DESC LIMIT $2
--   had only single-column indexes (v9: action, created_at; v87: tenant_id). The partial index
--   below matches the predicate and the order. Measured before/after with EXPLAIN (ANALYZE,
--   BUFFERS) as a NOBYPASSRLS role on a synthetic 2,000,000-row table (not production data):
--   docs/evidence/data05_denial_index_explain.md. It bounds the page read; it does not make the
--   all-time GROUP BY summary constant-cost, which is why the reader now takes a time window.
--   The build takes a SHARE lock on audit_log: inserts wait for it (bounded by lock_timeout
--   for acquisition only). It indexes denial rows only, so it adds no write cost to logins.
--
-- DATA-02 — seasons cascade with their field, and v281 replaced the ledger's season foreign
--   keys with an INSERT/UPDATE trigger. A season could therefore be deleted under ledger rows
--   that name it. The application now refuses (api/field_context.py); this trigger makes the
--   same refusal hold for every other writer. A season id that still resolves through
--   farm_season_projects for the same tenant is not an orphan and is allowed, exactly as the
--   v281 insert trigger accepts either table.
BEGIN;
SET LOCAL lock_timeout = '15s';

CREATE INDEX IF NOT EXISTS idx_audit_log_tenant_denial_recent
    ON audit_log (tenant_id, created_at DESC, id DESC)
    WHERE action LIKE 'denial:%';

CREATE OR REPLACE FUNCTION seasons_refuse_delete_with_ledger_history() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY INVOKER
AS $$
DECLARE
    saved text := current_setting('app.current_tenant', true);
    t text;
    held text;
    hit boolean;
    tables text[] := ARRAY[
        'farm_operation_ledger', 'farm_season_budget_lines', 'farm_revenue_records',
        'farm_indirect_cost_pools', 'farm_ledger_inventory_projections',
        'farm_ledger_erp_projection_outbox', 'farm_ledger_economic_snapshots'
    ];
BEGIN
    -- The ledger tables are FORCE RLS: read them as the tenant that owns the season, so a
    -- service context cannot miss the rows and delete under them. Restored before returning.
    IF NULLIF(saved, '') IS DISTINCT FROM OLD.tenant_id::text THEN
        PERFORM set_config('app.current_tenant', OLD.tenant_id::text, true);
    END IF;
    IF to_regclass('public.farm_season_projects') IS NOT NULL THEN
        EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.farm_season_projects p '
                'WHERE p.season_id = $1 AND p.tenant_id = $2)'
            INTO hit USING OLD.season_id::text, OLD.tenant_id;
    END IF;
    IF NOT COALESCE(hit, false) THEN
        FOREACH t IN ARRAY tables LOOP
            IF to_regclass('public.' || t) IS NULL THEN
                CONTINUE;
            END IF;
            EXECUTE format(
                'SELECT EXISTS (SELECT 1 FROM public.%I l WHERE l.season_id = $1 AND l.tenant_id = $2)', t
            ) INTO hit USING OLD.season_id::text, OLD.tenant_id;
            IF hit THEN
                held := t;
                EXIT;
            END IF;
        END LOOP;
    END IF;
    IF NULLIF(saved, '') IS DISTINCT FROM OLD.tenant_id::text THEN
        PERFORM set_config('app.current_tenant', COALESCE(saved, ''), true);
    END IF;
    IF held IS NOT NULL THEN
        RAISE EXCEPTION 'season_has_ledger_history: % (table %)', OLD.season_id, held
            USING ERRCODE = 'foreign_key_violation', TABLE = held;
    END IF;
    RETURN OLD;
END;
$$;

COMMENT ON FUNCTION seasons_refuse_delete_with_ledger_history() IS
    'v294 (DATA-02): a season named by farm ledger rows of its tenant cannot be deleted, '
    'directly or by the cascade from its field, unless farm_season_projects still carries the id.';

DROP TRIGGER IF EXISTS trg_seasons_refuse_delete_with_ledger_history ON seasons;
CREATE TRIGGER trg_seasons_refuse_delete_with_ledger_history
    BEFORE DELETE ON seasons
    FOR EACH ROW EXECUTE FUNCTION seasons_refuse_delete_with_ledger_history();

COMMIT;
