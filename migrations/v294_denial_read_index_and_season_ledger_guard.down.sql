-- Rollback of v294. Dropping the trigger removes a refusal and discards no data; ledger rows
-- stay as they are. Dropping the index only returns the denial read to its earlier plans.
BEGIN;
SET LOCAL lock_timeout = '15s';
DROP TRIGGER IF EXISTS trg_seasons_refuse_delete_with_ledger_history ON seasons;
DROP FUNCTION IF EXISTS seasons_refuse_delete_with_ledger_history();
DROP INDEX IF EXISTS idx_audit_log_tenant_denial_recent;

-- The v281 function as it was before v294 (no advisory lock).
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
