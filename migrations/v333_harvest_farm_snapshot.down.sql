BEGIN;
SET LOCAL lock_timeout = '15s';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'rollback requires visibility of all tenants';
    END IF;
    LOCK TABLE seasons IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM seasons s WHERE to_jsonb(s)->>'harvest_snapshot_at' IS NOT NULL) THEN
        RAISE EXCEPTION 'harvest snapshots present, retain audited scope before rollback';
    END IF;
END $$;
DROP TRIGGER IF EXISTS harvest_farm_snapshot ON seasons;
DROP FUNCTION IF EXISTS harvest_farm_snapshot_guard();
ALTER TABLE seasons DROP COLUMN IF EXISTS harvest_farm_id,
    DROP COLUMN IF EXISTS harvest_field_area_ha, DROP COLUMN IF EXISTS harvest_snapshot_at;
COMMIT;
