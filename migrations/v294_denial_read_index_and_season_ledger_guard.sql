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
--
--   Concurrency. Both triggers read with plain EXISTS, which does not wait for another
--   transaction's uncommitted write: a ledger insert and the season's deletion, each started
--   before the other committed, both passed and left a ledger row naming a deleted season
--   (reproduced on PostgreSQL 16 with two READ COMMITTED sessions). Both triggers now take one
--   transaction-scoped advisory lock keyed on (tenant, season) before they look: shared for a
--   ledger write, exclusive for the deletion. Whichever comes second waits for the first to
--   finish and then reads its result. An advisory lock needs no table privilege and is not
--   subject to row-level security, unlike SELECT ... FOR KEY SHARE on seasons under SECURITY
--   INVOKER. Limit: the concurrency witnesses explicitly select and verify READ COMMITTED.
--   Application transactions inherit the session/server default unless they select a level;
--   this migration does not enforce one. These witnesses do not certify REPEATABLE READ or
--   SERIALIZABLE, whose snapshot/serialization behavior needs its own acceptance cases.
--   A hash collision between two seasons only makes them wait for each other.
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
    -- Wait for ledger writes of this season that are in flight (farm_ledger_assert_season_ref
    -- holds the same key shared), so the reads below see what they committed.
    PERFORM pg_advisory_xact_lock(
        hashtextextended('sahool:season-ledger:' || OLD.tenant_id::text || ':' || OLD.season_id::text, 0)
    );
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


-- The v281 function, unchanged except for the advisory lock before the lookup.
CREATE OR REPLACE FUNCTION farm_ledger_assert_season_ref() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY INVOKER
AS $$
DECLARE
    -- The context row-level security reads (v122): app.current_tenant, else the legacy
    -- app.tenant_id. `saved` is app.current_tenant as found, restored after the lookup.
    ctx text := public.sahool_effective_tenant_id();
    saved text := current_setting('app.current_tenant', true);
    found boolean;
BEGIN
    IF NEW.season_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF ctx IS NOT NULL AND ctx <> NEW.tenant_id::text AND row_security_active(TG_RELID) THEN
        -- Another tenant's row under row-level security: the table's own policy (WITH CHECK)
        -- refuses it. Answering here would tell the caller whether that tenant has such a
        -- season. A role that bypasses row-level security gets no such refusal, so for it
        -- the season is checked below like any other write (it can read every tenant anyway).
        RETURN NEW;
    END IF;
    IF NULLIF(saved, '') IS DISTINCT FROM NEW.tenant_id::text THEN
        -- No tenant context (migration, system job), only the legacy app.tenant_id (some
        -- policies read app.current_tenant alone), or a bypassing role with another tenant's
        -- context: read under the row's own tenant, so row-level security applies exactly as
        -- for that tenant, then restore the caller's app.current_tenant.
        PERFORM set_config('app.current_tenant', NEW.tenant_id::text, true);
    END IF;
    -- v294: shared with other ledger writes of this season, exclusive against its deletion
    -- (seasons_refuse_delete_with_ledger_history). Taken before the lookup, so the lookup
    -- below runs after any in-flight deletion of this season has committed or rolled back.
    PERFORM pg_advisory_xact_lock_shared(
        hashtextextended('sahool:season-ledger:' || NEW.tenant_id::text || ':' || NEW.season_id::text, 0)
    );
    found := EXISTS (
        SELECT 1 FROM seasons s
        WHERE s.season_id = NEW.season_id AND s.tenant_id = NEW.tenant_id
    ) OR EXISTS (
        SELECT 1 FROM farm_season_projects p
        WHERE p.season_id = NEW.season_id AND p.tenant_id = NEW.tenant_id
    );
    IF NULLIF(saved, '') IS DISTINCT FROM NEW.tenant_id::text THEN
        PERFORM set_config('app.current_tenant', COALESCE(saved, ''), true);
    END IF;
    IF found THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'season_not_found_for_tenant: % (table %)', NEW.season_id, TG_TABLE_NAME
        USING ERRCODE = 'foreign_key_violation';
END;
$$;

COMMIT;
