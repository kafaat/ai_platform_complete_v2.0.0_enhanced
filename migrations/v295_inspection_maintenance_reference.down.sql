-- Refuse destructive rollback while provenance-bearing plans exist.
BEGIN;
SET LOCAL lock_timeout = '15s';
LOCK TABLE public.equipment_maintenance IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = current_user AND (rolsuper OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'schema-owner role with BYPASSRLS required to check linked provenance';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
        WHERE attrelid = to_regclass('public.equipment_maintenance')
          AND attname = 'inspection_reference' AND attnum > 0 AND NOT attisdropped
    ) THEN
        IF EXISTS (SELECT 1 FROM public.equipment_maintenance WHERE inspection_reference IS NOT NULL) THEN
            RAISE EXCEPTION 'linked maintenance provenance exists; rollback requires owner-reviewed retention plan';
        END IF;
    END IF;
END $$;
DROP TRIGGER IF EXISTS equipment_maintenance_inspection_guard ON public.equipment_maintenance;
DROP FUNCTION IF EXISTS public.equipment_maintenance_inspection_guard();
DROP TRIGGER IF EXISTS inspection_evidence_lock_task ON public.inspection_evidence_versions;
DROP FUNCTION IF EXISTS public.inspection_evidence_lock_task();
DROP INDEX IF EXISTS public.uq_equipment_maintenance_inspection_version;
ALTER TABLE public.equipment_maintenance DROP COLUMN IF EXISTS inspection_reference;
COMMIT;
