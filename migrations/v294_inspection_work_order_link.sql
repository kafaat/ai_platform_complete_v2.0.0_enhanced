-- v294: an approved inspection evidence version opens at most one maintenance work order.
-- ════════════════════════════════════════════════════════════════════════
-- Farmland wave 5 (Madar #321). v292 binds the inspector's equipment declaration into the
-- immutable evidence version (v274, owner field-management-service); nothing turned that approved
-- finding into maintenance. The maintenance work order is an equipment_maintenance row (v23,
-- owner sahool-platform), written by the platform's POST /api/v1/equipment/{id}/maintenance when
-- the request names the inspection version. This table is the durable link:
--   (tenant, equipment, maintenance work order) -> (field, task, evidence version, its digest).
--
-- * UNIQUE (tenant_id, task_id, evidence_version): one approved version, one work order, whatever
--   the writer (replay, concurrent double submit, a direct INSERT).
-- * PRIMARY KEY maintenance_id: a work order is linked to at most one inspection version.
-- * Composite foreign keys keep every column honest without a read of another tenant:
--   (tenant, field, task) is the inspection task, (task, version) the evidence version,
--   (tenant, equipment) the equipment of the same tenant, and (tenant, equipment, maintenance) the
--   work order of that equipment in that tenant (the unique index below, added to v23's table).
-- * inspection_work_order_link_guard (BEFORE INSERT) refuses what a key cannot express, under the
--   caller's role and tenant (no SECURITY DEFINER), reading the inspection task row FOR SHARE so a
--   concurrent hand-off, reopen or new evidence version (all of which lock or update that row)
--   cannot interleave with the check:
--     SH012 inspection_work_order_reference_mismatch — no such version of a pin inspection task in
--           that field, or its digest or declared equipment is not the one the link names
--           (on a store without v292's column, no version declares equipment, so all refuse);
--     SH011 inspection_version_superseded — a newer evidence version exists;
--     SH009 inspection_approval_required  — this version was never approved;
--     SH010 inspection_approval_revoked   — it was approved, but a later hand-off event (return,
--           reassign, reopen, a new submit), a cancelled task, or a change of the pin's scout photo
--           evidence (v277's SH002 condition) means the approval no longer stands.
-- * Append-only: the link is evidence; UPDATE and DELETE are refused by trigger, and there are no
--   UPDATE/DELETE policies. RLS: read and insert in the current tenant only, and the creator is the
--   connection's app.current_user_id (as v274/v275 bind their writers); where v287 is applied, a
--   RESTRICTIVE farm-scope policy (sc_farm_scope) follows the field as field_tasks does.
--
-- Idempotent on a re-applied MANIFEST. The index on equipment_maintenance takes a SHARE lock on an
-- existing table, so its wait is bounded first.
BEGIN;
-- Bound the table lock wait on equipment_maintenance; a busy store must fail without partial DDL.
SET LOCAL lock_timeout = '15s';
CREATE UNIQUE INDEX IF NOT EXISTS ux_equipment_maintenance_tenant_equipment_id
    ON equipment_maintenance (tenant_id, equipment_id, maintenance_id);

CREATE TABLE IF NOT EXISTS equipment_maintenance_inspection_links (
    maintenance_id varchar(50) PRIMARY KEY,
    tenant_id uuid NOT NULL,
    equipment_id varchar(50) NOT NULL,
    field_id varchar(50) NOT NULL,
    task_id uuid NOT NULL,
    evidence_version integer NOT NULL CHECK (evidence_version > 0),
    evidence_digest char(64) NOT NULL CHECK (evidence_digest::text ~ '^[0-9a-f]{64}$'::text),
    created_by text NOT NULL CHECK (length(btrim(created_by)) > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT inspection_work_order_once_uq UNIQUE (tenant_id, task_id, evidence_version),
    CONSTRAINT inspection_work_order_maintenance_fk
        FOREIGN KEY (tenant_id, equipment_id, maintenance_id)
        REFERENCES equipment_maintenance (tenant_id, equipment_id, maintenance_id)
        ON DELETE RESTRICT,
    CONSTRAINT inspection_work_order_equipment_fk FOREIGN KEY (tenant_id, equipment_id)
        REFERENCES equipment (tenant_id, equipment_id) ON DELETE RESTRICT,
    CONSTRAINT inspection_work_order_task_fk FOREIGN KEY (tenant_id, field_id, task_id)
        REFERENCES field_tasks (tenant_id, field_id, task_id) ON DELETE RESTRICT,
    CONSTRAINT inspection_work_order_evidence_fk FOREIGN KEY (task_id, evidence_version)
        REFERENCES inspection_evidence_versions (task_id, version) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_inspection_work_order_links_equipment
    ON equipment_maintenance_inspection_links (tenant_id, equipment_id, created_at);

ALTER TABLE equipment_maintenance_inspection_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE equipment_maintenance_inspection_links FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS inspection_work_order_read ON equipment_maintenance_inspection_links;
CREATE POLICY inspection_work_order_read ON equipment_maintenance_inspection_links FOR SELECT
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''));
DROP POLICY IF EXISTS inspection_work_order_append ON equipment_maintenance_inspection_links;
CREATE POLICY inspection_work_order_append ON equipment_maintenance_inspection_links FOR INSERT
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), '')
            AND created_by = current_setting('app.current_user_id', true));
-- Farm scope as on field_tasks (v287): under app.enforce_farm_scope = 'on' a caller sees and
-- writes a link only for a field it can see, so a farm-blind caller's replay finds no row and
-- cannot learn the work order of another farm's inspection. RESTRICTIVE: it narrows the tenant
-- policies above and passes every row while enforcement is off. Created only where v287's
-- sc_field_visible(text) exists, so a store without v287 still applies this file. The policy
-- depends on that function, so v287's down refuses until this file's down has run (reverse order).
DO $$ BEGIN
    IF to_regprocedure('public.sc_field_visible(text)') IS NOT NULL THEN
        EXECUTE 'DROP POLICY IF EXISTS sc_farm_scope ON equipment_maintenance_inspection_links';
        EXECUTE $p$CREATE POLICY sc_farm_scope ON equipment_maintenance_inspection_links
            AS RESTRICTIVE FOR ALL
            USING (current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on'
                   OR sc_field_visible(field_id::text))$p$;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION inspection_work_order_link_immutable() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = '55000';
END $$;
DROP TRIGGER IF EXISTS inspection_work_order_link_immutable ON equipment_maintenance_inspection_links;
CREATE TRIGGER inspection_work_order_link_immutable
    BEFORE UPDATE OR DELETE ON equipment_maintenance_inspection_links
    FOR EACH ROW EXECUTE FUNCTION inspection_work_order_link_immutable();

CREATE OR REPLACE FUNCTION inspection_work_order_link_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    task record;
    ver jsonb;
    newest integer;
    last_event record;
    photo record;
BEGIN
    SELECT source_scouting_pin_id AS pin_id, status INTO task FROM public.field_tasks
     WHERE tenant_id = NEW.tenant_id AND field_id = NEW.field_id AND task_id = NEW.task_id
       FOR SHARE;
    IF NOT FOUND OR task.pin_id IS NULL THEN
        RAISE EXCEPTION 'inspection_work_order_reference_mismatch' USING ERRCODE = 'SH012';
    END IF;
    -- jsonb, not a column list: on a store without v292's equipment_id the key is absent (NULL),
    -- so the function compiles and refuses there instead of failing on a missing column.
    SELECT to_jsonb(v) INTO ver FROM public.inspection_evidence_versions v
     WHERE v.tenant_id = NEW.tenant_id AND v.field_id = NEW.field_id AND v.task_id = NEW.task_id
       AND v.version = NEW.evidence_version;
    IF ver IS NULL OR btrim(ver ->> 'digest') <> NEW.evidence_digest::text
       OR (ver ->> 'equipment_id') IS DISTINCT FROM NEW.equipment_id::text THEN
        RAISE EXCEPTION 'inspection_work_order_reference_mismatch' USING ERRCODE = 'SH012';
    END IF;
    SELECT max(version) INTO newest FROM public.inspection_evidence_versions
     WHERE tenant_id = NEW.tenant_id AND task_id = NEW.task_id;
    IF newest > NEW.evidence_version THEN
        RAISE EXCEPTION 'inspection_version_superseded' USING ERRCODE = 'SH011';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.inspection_handoffs
                    WHERE tenant_id = NEW.tenant_id AND task_id = NEW.task_id
                      AND action = 'approve' AND evidence_version = NEW.evidence_version) THEN
        RAISE EXCEPTION 'inspection_approval_required' USING ERRCODE = 'SH009';
    END IF;
    SELECT action, evidence_version INTO last_event FROM public.inspection_handoffs
     WHERE tenant_id = NEW.tenant_id AND task_id = NEW.task_id
     ORDER BY revision DESC LIMIT 1;
    IF last_event.action <> 'approve' OR last_event.evidence_version <> NEW.evidence_version
       OR lower(btrim(COALESCE(task.status, ''))) = 'cancelled' THEN
        RAISE EXCEPTION 'inspection_approval_revoked' USING ERRCODE = 'SH010';
    END IF;
    SELECT evidence_id, content_sha256 INTO photo FROM public.scout_photo_evidence
     WHERE tenant_id = NEW.tenant_id AND field_id = NEW.field_id AND pin_id = task.pin_id;
    IF photo.evidence_id::text IS DISTINCT FROM (ver ->> 'photo_evidence_id')
       OR btrim(photo.content_sha256::text) IS DISTINCT FROM btrim(ver ->> 'photo_content_sha256') THEN
        RAISE EXCEPTION 'inspection_approval_revoked' USING ERRCODE = 'SH010';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS inspection_work_order_link_guard ON equipment_maintenance_inspection_links;
CREATE TRIGGER inspection_work_order_link_guard
    BEFORE INSERT ON equipment_maintenance_inspection_links
    FOR EACH ROW EXECUTE FUNCTION inspection_work_order_link_guard();

COMMENT ON TABLE equipment_maintenance_inspection_links IS
    'Append-only link from a maintenance work order to the approved inspection evidence version (and digest) it was opened from; one work order per version (v294, owner sahool-platform).';
COMMIT;
