-- v320 down: refused while any row exists, because these tables are the only record of the
-- findings, the asset register and the as-built values. Run as the schema owner (BYPASSRLS).
BEGIN;
SET LOCAL lock_timeout = '15s';
DO $$
DECLARE
    t text;
    has_rows boolean;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                    WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'schema-owner role with BYPASSRLS required to see every tenant''s rows';
    END IF;
    FOREACH t IN ARRAY ARRAY['asset_as_built_versions', 'corrective_finding_events',
        'corrective_findings', 'farm_asset_revisions', 'farm_assets'] LOOP
        IF to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE format('SELECT EXISTS (SELECT 1 FROM public.%I)', t) INTO has_rows;
            IF has_rows THEN
                RAISE EXCEPTION '% holds rows; rollback requires an owner-reviewed retention plan', t;
            END IF;
        END IF;
    END LOOP;
END $$;
DROP TABLE IF EXISTS asset_as_built_versions, corrective_finding_events, corrective_findings,
    farm_asset_revisions, farm_assets;
DROP FUNCTION IF EXISTS asset_as_built_guard();
DROP FUNCTION IF EXISTS farm_asset_revision_guard();
DROP FUNCTION IF EXISTS farm_asset_guard();
DROP FUNCTION IF EXISTS irrigation_row_place(uuid, uuid, uuid, uuid, uuid);
DROP FUNCTION IF EXISTS corrective_finding_event_guard();
DROP FUNCTION IF EXISTS corrective_finding_guard();
DROP FUNCTION IF EXISTS inspection_version_approver(uuid, text, uuid, integer, text);
ALTER TABLE farms DROP CONSTRAINT IF EXISTS farms_tenant_farm_uk;
ALTER TABLE irrigation_system_specifications DROP CONSTRAINT IF EXISTS irrigation_spec_tenant_spec_uk;
COMMIT;
