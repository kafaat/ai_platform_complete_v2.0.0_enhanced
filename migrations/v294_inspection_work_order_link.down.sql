-- v294 rollback: removes the inspection -> maintenance work order link.
-- Rollback script, not listed in MANIFEST.txt (forward-only manifest, as for every *.down.sql).
-- Roll back the code first (the platform route then no longer accepts an inspection reference).
-- Refuses once a link has been recorded: the link is the only durable statement of which
-- approved evidence version a work order was opened from, and the work orders themselves stay.
-- Idempotent. Run it before v287's down: the link table's farm-scope policy uses sc_field_visible.
BEGIN;
-- Bound the exclusive table lock waits; a busy store must fail without partial DDL.
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
DO $$ BEGIN
    IF to_regclass('public.equipment_maintenance_inspection_links') IS NOT NULL THEN
        LOCK TABLE equipment_maintenance_inspection_links IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM equipment_maintenance_inspection_links) THEN
            RAISE EXCEPTION 'cannot discard recorded inspection work order links';
        END IF;
    END IF;
END $$;
DROP TABLE IF EXISTS equipment_maintenance_inspection_links;
DROP FUNCTION IF EXISTS inspection_work_order_link_guard();
DROP FUNCTION IF EXISTS inspection_work_order_link_immutable();
DROP INDEX IF EXISTS ux_equipment_maintenance_tenant_equipment_id;
COMMIT;
