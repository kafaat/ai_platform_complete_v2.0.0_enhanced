BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL row_security = off;
DO $$
BEGIN
    LOCK TABLE inventory_batches IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT FROM inventory_batches WHERE lab_reports @? '$[*].evidence.content_sha256') THEN
        RAISE EXCEPTION 'Rollback would remove byte verification of lab releases';
    END IF;
    IF to_regclass('public.inventory_lab_artifacts') IS NOT NULL THEN
        LOCK TABLE inventory_lab_artifacts IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT FROM inventory_lab_artifacts) THEN
            RAISE EXCEPTION 'Rollback would discard trusted lab evidence';
        END IF;
    END IF;
END $$;
DROP TRIGGER IF EXISTS inventory_lab_binding ON inventory_batches;
DROP FUNCTION IF EXISTS inventory_lab_binding_guard();
DROP TABLE IF EXISTS inventory_lab_artifacts;
DROP FUNCTION IF EXISTS inventory_lab_import_guard();
COMMIT;
