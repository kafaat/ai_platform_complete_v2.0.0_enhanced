-- v295 candidate: consume the field-management owner's reviewed inspection in the
-- existing sahool-platform equipment maintenance store. No new service or route.
-- The optional pointer is historical provenance, not permission to execute maintenance.
-- A linked plan is created once per immutable task evidence version; a later review
-- or photo does not retroactively erase the plan. No cross-domain row is written.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE public.equipment_maintenance
    ADD COLUMN IF NOT EXISTS inspection_reference jsonb;

CREATE UNIQUE INDEX IF NOT EXISTS uq_equipment_maintenance_inspection_version
    ON public.equipment_maintenance (
        tenant_id,
        (inspection_reference->>'task_id'),
        (inspection_reference->>'evidence_version')
    ) WHERE inspection_reference IS NOT NULL;

-- Field-management owner: serialise direct evidence appends with reference
-- creation, as its v275 hand-off guard already serialises reviews on the task.
CREATE OR REPLACE FUNCTION public.inspection_evidence_lock_task() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM 1 FROM public.field_tasks
     WHERE tenant_id = NEW.tenant_id AND field_id = NEW.field_id AND task_id = NEW.task_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inspection task unavailable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS inspection_evidence_lock_task ON public.inspection_evidence_versions;
CREATE TRIGGER inspection_evidence_lock_task
    BEFORE INSERT ON public.inspection_evidence_versions
    FOR EACH ROW EXECUTE FUNCTION public.inspection_evidence_lock_task();

-- Invoker rights: no security definer and no cross-tenant RLS bypass. The
-- caller's permission and tenant context are already set by tenant_connection.
-- Under READ COMMITTED, lock the task before reading the current owner records.
-- Lock the pin too: v260's immediate photo FK needs a conflicting key-share lock.
-- This serialises late photo insertion with the no-photo approval case.
CREATE OR REPLACE FUNCTION public.equipment_maintenance_inspection_guard() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ref jsonb := NEW.inspection_reference;
    field_key text;
    task_key uuid;
    evidence_no integer;
    approval_no integer;
    evidence_hash text;
    task_row record;
    evidence_row record;
    review_row record;
    latest_submit integer;
    photo_row record;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.inspection_reference IS DISTINCT FROM OLD.inspection_reference
            OR (OLD.inspection_reference IS NOT NULL AND (
                NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
                OR NEW.equipment_id IS DISTINCT FROM OLD.equipment_id
            )) THEN
            RAISE EXCEPTION 'inspection reference is immutable' USING ERRCODE = 'SH020';
        END IF;
        RETURN NEW;
    END IF;
    IF ref IS NULL THEN
        RETURN NEW;
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed'
        OR NEW.tenant_id::text IS DISTINCT FROM NULLIF(current_setting('app.current_tenant', true), '')
        OR NEW.status <> 'planned' OR NEW.kind NOT IN ('scheduled', 'repair')
        OR NEW.performed_date IS NOT NULL
        OR jsonb_typeof(ref) <> 'object' THEN
        RAISE EXCEPTION 'invalid inspection maintenance plan' USING ERRCODE = 'SH020';
    END IF;
    BEGIN
        field_key := ref->>'field_id';
        task_key := (ref->>'task_id')::uuid;
        evidence_no := (ref->>'evidence_version')::integer;
        approval_no := (ref->>'approval_revision')::integer;
        evidence_hash := ref->>'digest';
    EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
        RAISE EXCEPTION 'malformed inspection reference' USING ERRCODE = 'SH020';
    END;
    IF field_key IS NULL OR length(field_key) NOT BETWEEN 1 AND 50
        OR task_key IS NULL OR evidence_no IS NULL OR evidence_no < 1
        OR approval_no IS NULL OR approval_no < 1
        OR evidence_hash IS NULL OR evidence_hash !~ '^[0-9a-f]{64}$'
        OR ref IS DISTINCT FROM jsonb_build_object(
            'field_id', field_key, 'task_id', task_key::text,
            'evidence_version', evidence_no, 'digest', evidence_hash,
            'approval_revision', approval_no
        ) THEN
        RAISE EXCEPTION 'malformed inspection reference' USING ERRCODE = 'SH020';
    END IF;

    PERFORM 1 FROM public.equipment
     WHERE tenant_id = NEW.tenant_id AND equipment_id = NEW.equipment_id FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inspection equipment unavailable' USING ERRCODE = 'SH020';
    END IF;
    PERFORM 1 FROM public.fields
     WHERE tenant_id = NEW.tenant_id AND field_id = field_key;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inspection field unavailable' USING ERRCODE = 'SH020';
    END IF;
    SELECT source_scouting_pin_id, status INTO task_row FROM public.field_tasks
     WHERE tenant_id = NEW.tenant_id AND field_id = field_key AND task_id = task_key
     FOR UPDATE;
    IF NOT FOUND OR task_row.source_scouting_pin_id IS NULL
        OR lower(btrim(coalesce(task_row.status, ''))) NOT IN ('pending', 'in_progress', 'completed') THEN
        RAISE EXCEPTION 'inspection task unavailable' USING ERRCODE = 'SH020';
    END IF;
    PERFORM 1 FROM public.scouting_pins WHERE tenant_id = NEW.tenant_id
     AND field_id = field_key AND pin_id = task_row.source_scouting_pin_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inspection pin unavailable' USING ERRCODE = 'SH020';
    END IF;

    SELECT version, digest, equipment_id, photo_evidence_id, photo_content_sha256
      INTO evidence_row FROM public.inspection_evidence_versions
     WHERE tenant_id = NEW.tenant_id AND field_id = field_key AND task_id = task_key
     ORDER BY version DESC LIMIT 1;
    IF NOT FOUND OR evidence_row.version IS DISTINCT FROM evidence_no
        OR evidence_row.digest::text IS DISTINCT FROM evidence_hash
        OR evidence_row.equipment_id IS DISTINCT FROM NEW.equipment_id THEN
        RAISE EXCEPTION 'inspection evidence unavailable or superseded' USING ERRCODE = 'SH020';
    END IF;
    SELECT revision, action, evidence_version INTO review_row FROM public.inspection_handoffs
     WHERE tenant_id = NEW.tenant_id AND field_id = field_key AND task_id = task_key
     ORDER BY revision DESC LIMIT 1;
    IF NOT FOUND OR review_row.action <> 'approve'
        OR review_row.revision IS DISTINCT FROM approval_no
        OR review_row.evidence_version IS DISTINCT FROM evidence_no THEN
        RAISE EXCEPTION 'inspection approval unavailable or superseded' USING ERRCODE = 'SH020';
    END IF;
    SELECT evidence_version INTO latest_submit FROM public.inspection_handoffs
     WHERE tenant_id = NEW.tenant_id AND field_id = field_key AND task_id = task_key
       AND action = 'submit' ORDER BY revision DESC LIMIT 1;
    IF latest_submit IS DISTINCT FROM evidence_no THEN
        RAISE EXCEPTION 'inspection submission superseded' USING ERRCODE = 'SH020';
    END IF;
    SELECT evidence_id, content_sha256 INTO photo_row FROM public.scout_photo_evidence
     WHERE tenant_id = NEW.tenant_id AND field_id = field_key
       AND pin_id = task_row.source_scouting_pin_id;
    IF photo_row.evidence_id IS DISTINCT FROM evidence_row.photo_evidence_id
        OR photo_row.content_sha256::text IS DISTINCT FROM evidence_row.photo_content_sha256::text THEN
        RAISE EXCEPTION 'inspection photo changed' USING ERRCODE = 'SH020';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS equipment_maintenance_inspection_guard ON public.equipment_maintenance;
CREATE TRIGGER equipment_maintenance_inspection_guard
    BEFORE INSERT OR UPDATE OF inspection_reference, tenant_id, equipment_id
    ON public.equipment_maintenance
    FOR EACH ROW EXECUTE FUNCTION public.equipment_maintenance_inspection_guard();

COMMENT ON COLUMN public.equipment_maintenance.inspection_reference IS
    'Immutable source pointer for a planned maintenance created from a current reviewed inspection; not authorization to execute.';
COMMIT;
