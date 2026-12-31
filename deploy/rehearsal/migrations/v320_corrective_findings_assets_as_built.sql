-- v320 (Farmland Phase 2, wave 5, baseline §07; ADR-0057): corrective findings, the farm asset
-- register and as-built records. Owner and only writer: field-management-service.
--
-- 1. corrective_findings + corrective_finding_events: a non-conformance raised from a reviewed
--    inspection evidence version (v274/v275). The header never changes; the state is the state of
--    the last event. raise -> open, plan -> action_planned, complete -> action_done,
--    close -> closed, reopen -> reopened (then plan again). The database, not only the service,
--    refuses: a source that is not the current approved version; a completion by anyone but the
--    action's owner; a close by anyone who completed the action in any round, or without approved
--    inspection evidence recorded after the action; a finding on equipment (named by the evidence
--    or by the asset) completed without a done maintenance record (v23/v295) of that equipment
--    and of that round. The maintenance record stays the platform's: this file reads it and never
--    writes one.
-- 2. farm_assets + farm_asset_revisions: identity and the row the asset stands for
--    (equipment v23, well/pump/machine/main line v168, hydraulic node v171), which is referenced
--    and never copied. Name, parent, status and geometry are append-only revisions.
-- 3. asset_as_built_versions: what was measured on an asset, against a stored irrigation
--    specification (v185) named by id and digest. The differences the service computed are stored
--    with the version, none may be left out, and one that differs needs a written reason. Whether
--    the design is of the asset's own field, or nothing links the two, is stored by name.
--
-- maintenance_id has no foreign key on purpose: equipment_maintenance belongs to sahool-platform
-- and is deleted with its equipment, and a key here would change that. The guard checks the row
-- when the event is written.
--
-- Refusals the service answers carry SQLSTATE SH030 and a code as the message.
-- Known limit, as in v275: the actor is app.current_user_id, which the shared application role
-- can set. Timestamps are the database's: a writer cannot date an event itself.
-- Catalog-guarded and safe to apply twice.
BEGIN;
SET LOCAL lock_timeout = '15s';

-- Composite keys the tenant-safe references below need (as v216 did for equipment).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'farms_tenant_farm_uk'
                      AND conrelid = 'public.farms'::regclass) THEN
        ALTER TABLE public.farms ADD CONSTRAINT farms_tenant_farm_uk UNIQUE (tenant_id, farm_id);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'irrigation_spec_tenant_spec_uk'
                      AND conrelid = 'public.irrigation_system_specifications'::regclass) THEN
        ALTER TABLE public.irrigation_system_specifications
            ADD CONSTRAINT irrigation_spec_tenant_spec_uk UNIQUE (tenant_id, specification_id);
    END IF;
END $$;

-- ── 2. asset register ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS farm_assets (
    asset_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    farm_id varchar(50) NOT NULL,
    kind text NOT NULL CHECK (kind IN
        ('well', 'pump', 'pivot', 'valve', 'tank', 'main_line', 'road', 'building')),
    equipment_id varchar(50),
    well_id uuid,
    pump_id uuid,
    machine_id uuid,
    hydraulic_node_id uuid,
    client_operation_id uuid NOT NULL,
    request_digest char(64) NOT NULL CHECK (request_digest::text ~ '^[0-9a-f]{64}$'::text),
    registered_by text NOT NULL CHECK (length(btrim(registered_by)) > 0),
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT farm_assets_scope_uk UNIQUE (tenant_id, farm_id, asset_id),
    CONSTRAINT farm_assets_operation_uk UNIQUE (tenant_id, client_operation_id),
    CONSTRAINT farm_assets_reference_ck CHECK (
        num_nonnulls(equipment_id, well_id, pump_id, machine_id, hydraulic_node_id) <= 1
        AND (well_id IS NULL OR kind = 'well')
        AND (pump_id IS NULL OR kind = 'pump')
        AND (machine_id IS NULL OR kind = 'pivot')
        AND (hydraulic_node_id IS NULL OR kind IN ('pump', 'valve', 'tank'))
        AND (equipment_id IS NULL OR kind IN ('pump', 'pivot', 'valve'))),
    CONSTRAINT farm_assets_farm_fk FOREIGN KEY (tenant_id, farm_id)
        REFERENCES farms (tenant_id, farm_id) ON DELETE RESTRICT,
    CONSTRAINT farm_assets_equipment_fk FOREIGN KEY (tenant_id, equipment_id)
        REFERENCES equipment (tenant_id, equipment_id) ON DELETE RESTRICT,
    CONSTRAINT farm_assets_well_fk FOREIGN KEY (well_id, tenant_id)
        REFERENCES irrigation_wells (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT farm_assets_pump_fk FOREIGN KEY (pump_id, tenant_id)
        REFERENCES irrigation_pumps (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT farm_assets_machine_fk FOREIGN KEY (machine_id, tenant_id)
        REFERENCES irrigation_machines (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT farm_assets_node_fk FOREIGN KEY (hydraulic_node_id, tenant_id)
        REFERENCES irrigation_hydraulic_nodes (id, tenant_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS farm_asset_revisions (
    tenant_id uuid NOT NULL,
    farm_id varchar(50) NOT NULL,
    asset_id uuid NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 120),
    parent_asset_id uuid,
    status text NOT NULL CHECK (status IN
        ('planned', 'under_construction', 'in_service', 'out_of_service', 'retired')),
    geometry jsonb CHECK (geometry IS NULL
        OR geometry->>'type' IN ('Point', 'LineString', 'Polygon')),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 2000),
    recorded_by text NOT NULL CHECK (length(btrim(recorded_by)) > 0),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (asset_id, revision),
    CONSTRAINT farm_asset_revisions_asset_fk FOREIGN KEY (tenant_id, farm_id, asset_id)
        REFERENCES farm_assets (tenant_id, farm_id, asset_id) ON DELETE RESTRICT,
    CONSTRAINT farm_asset_revisions_parent_fk FOREIGN KEY (tenant_id, farm_id, parent_asset_id)
        REFERENCES farm_assets (tenant_id, farm_id, asset_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_farm_asset_revisions_asset
    ON farm_asset_revisions (tenant_id, farm_id, asset_id, revision DESC);

-- ── 1. corrective findings ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS corrective_findings (
    finding_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    field_id varchar(50) NOT NULL,
    farm_id varchar(50),
    source_task_id uuid NOT NULL,
    source_evidence_version integer NOT NULL,
    source_evidence_digest char(64) NOT NULL,
    equipment_id varchar(50),
    asset_id uuid,
    -- Declared by the person who raises it: the registry is soil-service's (standards_registry.py)
    -- and this service cannot resolve a clause, so nothing here says the clause exists.
    standard_ref text CHECK (standard_ref IS NULL OR length(standard_ref) BETWEEN 3 AND 160),
    clause_id text CHECK (clause_id IS NULL OR length(clause_id) BETWEEN 1 AND 120),
    severity text NOT NULL CHECK (severity IN ('critical', 'major', 'minor')),
    title text NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 200),
    client_operation_id uuid NOT NULL,
    request_digest char(64) NOT NULL CHECK (request_digest::text ~ '^[0-9a-f]{64}$'::text),
    raised_by text NOT NULL CHECK (length(btrim(raised_by)) > 0),
    raised_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT corrective_findings_scope_uk UNIQUE (tenant_id, field_id, finding_id),
    CONSTRAINT corrective_findings_operation_uk UNIQUE (tenant_id, client_operation_id),
    CONSTRAINT corrective_findings_clause_pair_ck CHECK ((standard_ref IS NULL) = (clause_id IS NULL)),
    CONSTRAINT corrective_findings_asset_farm_ck CHECK (asset_id IS NULL OR farm_id IS NOT NULL),
    CONSTRAINT corrective_findings_task_fk FOREIGN KEY (tenant_id, field_id, source_task_id)
        REFERENCES field_tasks (tenant_id, field_id, task_id) ON DELETE RESTRICT,
    CONSTRAINT corrective_findings_evidence_fk FOREIGN KEY (source_task_id, source_evidence_version)
        REFERENCES inspection_evidence_versions (task_id, version) ON DELETE RESTRICT,
    CONSTRAINT corrective_findings_equipment_fk FOREIGN KEY (tenant_id, equipment_id)
        REFERENCES equipment (tenant_id, equipment_id) ON DELETE RESTRICT,
    CONSTRAINT corrective_findings_asset_fk FOREIGN KEY (tenant_id, farm_id, asset_id)
        REFERENCES farm_assets (tenant_id, farm_id, asset_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS corrective_finding_events (
    tenant_id uuid NOT NULL,
    field_id varchar(50) NOT NULL,
    finding_id uuid NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    action text NOT NULL CHECK (action IN ('raise', 'plan', 'complete', 'close', 'reopen')),
    state text GENERATED ALWAYS AS (CASE action
        WHEN 'raise' THEN 'open' WHEN 'plan' THEN 'action_planned'
        WHEN 'complete' THEN 'action_done' WHEN 'close' THEN 'closed'
        ELSE 'reopened' END) STORED,
    owner_user_id text NOT NULL CHECK (length(btrim(owner_user_id)) > 0),
    due_at timestamptz NOT NULL,
    actor text NOT NULL CHECK (length(btrim(actor)) > 0),
    note text NOT NULL CHECK (length(btrim(note)) BETWEEN 1 AND 4000),
    maintenance_id varchar(50),
    evidence_task_id uuid,
    evidence_version integer,
    evidence_digest char(64),
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (finding_id, revision),
    CONSTRAINT corrective_events_finding_fk FOREIGN KEY (tenant_id, field_id, finding_id)
        REFERENCES corrective_findings (tenant_id, field_id, finding_id) ON DELETE RESTRICT,
    CONSTRAINT corrective_events_task_fk FOREIGN KEY (tenant_id, field_id, evidence_task_id)
        REFERENCES field_tasks (tenant_id, field_id, task_id) ON DELETE RESTRICT,
    CONSTRAINT corrective_events_evidence_fk FOREIGN KEY (evidence_task_id, evidence_version)
        REFERENCES inspection_evidence_versions (task_id, version) ON DELETE RESTRICT,
    CONSTRAINT corrective_events_first_ck CHECK ((action = 'raise') = (revision = 1)),
    CONSTRAINT corrective_events_evidence_ck CHECK (
        num_nonnulls(evidence_task_id, evidence_version, evidence_digest)
            = CASE WHEN action = 'close' THEN 3 ELSE 0 END),
    CONSTRAINT corrective_events_maintenance_ck CHECK (
        maintenance_id IS NULL OR action IN ('plan', 'complete'))
);
CREATE INDEX IF NOT EXISTS ix_corrective_finding_events_finding
    ON corrective_finding_events (tenant_id, field_id, finding_id, revision DESC);

-- ── 3. as-built versions ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS asset_as_built_versions (
    tenant_id uuid NOT NULL,
    farm_id varchar(50) NOT NULL,
    asset_id uuid NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    design_specification_id text,
    design_digest char(64),
    -- Set by the guard, never by the writer. A specification names a field, not an asset:
    -- same_field = the asset's referenced irrigation row belongs to that field;
    -- not_checkable = nothing links the asset to a field, so nobody checked the relation.
    design_relation text CHECK (design_relation IN ('same_field', 'not_checkable')),
    measurements jsonb NOT NULL CHECK (jsonb_typeof(measurements) = 'object'),
    geometry jsonb CHECK (geometry IS NULL
        OR geometry->>'type' IN ('Point', 'LineString', 'Polygon')),
    comparison jsonb NOT NULL CHECK (jsonb_typeof(comparison) = 'array'),
    difference_reason text CHECK (difference_reason IS NULL
        OR length(btrim(difference_reason)) BETWEEN 1 AND 2000),
    evidence_field_id varchar(50) NOT NULL,
    evidence_task_id uuid NOT NULL,
    evidence_version integer NOT NULL,
    evidence_digest char(64) NOT NULL,
    recorded_by text NOT NULL CHECK (length(btrim(recorded_by)) > 0),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (asset_id, version),
    CONSTRAINT asset_as_built_asset_fk FOREIGN KEY (tenant_id, farm_id, asset_id)
        REFERENCES farm_assets (tenant_id, farm_id, asset_id) ON DELETE RESTRICT,
    CONSTRAINT asset_as_built_design_fk FOREIGN KEY (tenant_id, design_specification_id)
        REFERENCES irrigation_system_specifications (tenant_id, specification_id) ON DELETE RESTRICT,
    CONSTRAINT asset_as_built_task_fk FOREIGN KEY (tenant_id, evidence_field_id, evidence_task_id)
        REFERENCES field_tasks (tenant_id, field_id, task_id) ON DELETE RESTRICT,
    CONSTRAINT asset_as_built_evidence_fk FOREIGN KEY (evidence_task_id, evidence_version)
        REFERENCES inspection_evidence_versions (task_id, version) ON DELETE RESTRICT,
    CONSTRAINT asset_as_built_design_pair_ck
        CHECK (num_nonnulls(design_specification_id, design_digest, design_relation) IN (0, 3)),
    CONSTRAINT asset_as_built_content_ck
        CHECK (measurements <> '{}'::jsonb OR geometry IS NOT NULL),
    -- A recorded difference is never silent.
    CONSTRAINT asset_as_built_difference_ck CHECK (
        NOT comparison @> '[{"status": "differs"}]'::jsonb OR difference_reason IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS ix_asset_as_built_versions_asset
    ON asset_as_built_versions (tenant_id, farm_id, asset_id, version DESC);

-- ── guards (invoker rights: every lookup runs under the caller's tenant policies) ───────────────
-- The reviewer who approved the task's current evidence version, or NULL when that version is
-- superseded, its digest is another, its last review is not an approval, or the pin's photo has
-- changed since (the rule v277 closes a task on). Locking the task serialises this with a new
-- version (v295's trigger locks it) and with a new hand-off (v275 locks it).
CREATE OR REPLACE FUNCTION inspection_version_approver(
    p_tenant uuid, p_field text, p_task uuid, p_version integer, p_digest text
) RETURNS text LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_pin text;
    v_evidence record;
    v_photo record;
    v_review record;
BEGIN
    SELECT source_scouting_pin_id INTO v_pin FROM public.field_tasks
     WHERE tenant_id = p_tenant AND field_id = p_field AND task_id = p_task FOR SHARE;
    SELECT version, digest, photo_evidence_id, photo_content_sha256 INTO v_evidence
      FROM public.inspection_evidence_versions
     WHERE tenant_id = p_tenant AND field_id = p_field AND task_id = p_task
     ORDER BY version DESC LIMIT 1;
    IF NOT FOUND OR v_evidence.version IS DISTINCT FROM p_version
       OR v_evidence.digest::text IS DISTINCT FROM p_digest THEN
        RETURN NULL;
    END IF;
    SELECT action, evidence_version, actor INTO v_review FROM public.inspection_handoffs
     WHERE tenant_id = p_tenant AND field_id = p_field AND task_id = p_task
       AND action IN ('submit', 'approve', 'return')
     ORDER BY revision DESC LIMIT 1;
    IF NOT FOUND OR v_review.action <> 'approve'
       OR v_review.evidence_version IS DISTINCT FROM p_version THEN
        RETURN NULL;
    END IF;
    SELECT evidence_id, content_sha256 INTO v_photo FROM public.scout_photo_evidence
     WHERE tenant_id = p_tenant AND field_id = p_field AND pin_id = v_pin;
    IF v_photo.evidence_id IS DISTINCT FROM v_evidence.photo_evidence_id
       OR v_photo.content_sha256::text IS DISTINCT FROM v_evidence.photo_content_sha256::text THEN
        RETURN NULL;
    END IF;
    RETURN v_review.actor;
END $$;

CREATE OR REPLACE FUNCTION corrective_finding_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_equipment text;
    v_asset_equipment text;
BEGIN
    NEW.raised_at := clock_timestamp();
    IF public.inspection_version_approver(NEW.tenant_id, NEW.field_id, NEW.source_task_id,
            NEW.source_evidence_version, NEW.source_evidence_digest::text) IS NULL THEN
        RAISE EXCEPTION 'finding_source_not_reviewed' USING ERRCODE = 'SH030';
    END IF;
    SELECT equipment_id INTO v_equipment FROM public.inspection_evidence_versions
     WHERE tenant_id = NEW.tenant_id AND task_id = NEW.source_task_id
       AND version = NEW.source_evidence_version;
    -- The equipment is what the evidence names, or what the asset stands for; two answers that
    -- disagree are refused, and a finding that leaves the known one out is refused too.
    SELECT equipment_id INTO v_asset_equipment FROM public.farm_assets
     WHERE tenant_id = NEW.tenant_id AND asset_id = NEW.asset_id;
    IF NEW.equipment_id IS DISTINCT FROM COALESCE(v_equipment, v_asset_equipment)
       OR COALESCE(v_asset_equipment, v_equipment) IS DISTINCT FROM
          COALESCE(v_equipment, v_asset_equipment) THEN
        RAISE EXCEPTION 'finding_equipment_mismatch' USING ERRCODE = 'SH030';
    END IF;
    PERFORM 1 FROM public.fields WHERE tenant_id = NEW.tenant_id AND field_id = NEW.field_id
       AND farm_id IS NOT DISTINCT FROM NEW.farm_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'finding_farm_mismatch' USING ERRCODE = 'SH030';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS corrective_finding_guard ON corrective_findings;
CREATE TRIGGER corrective_finding_guard BEFORE INSERT ON corrective_findings
    FOR EACH ROW EXECUTE FUNCTION corrective_finding_guard();

CREATE OR REPLACE FUNCTION corrective_finding_event_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_finding record;
    v_prior record;
    v_round_start timestamptz;
    v_done_at timestamptz;
    v_completers text[];
    v_maintenance_status text;
    v_performed_on date;
    v_evidence record;
    v_approver text;
BEGIN
    NEW.occurred_at := clock_timestamp();
    SELECT equipment_id, raised_at, raised_by INTO v_finding FROM public.corrective_findings
     WHERE tenant_id = NEW.tenant_id AND finding_id = NEW.finding_id;
    SELECT revision, action, owner_user_id, due_at INTO v_prior
      FROM public.corrective_finding_events
     WHERE tenant_id = NEW.tenant_id AND finding_id = NEW.finding_id
     ORDER BY revision DESC LIMIT 1;
    IF NEW.revision IS DISTINCT FROM COALESCE(v_prior.revision, 0) + 1 THEN
        RAISE EXCEPTION 'finding_revision_conflict' USING ERRCODE = 'SH030';
    END IF;
    IF NEW.action = 'raise' THEN
        IF NEW.actor IS DISTINCT FROM v_finding.raised_by THEN
            RAISE EXCEPTION 'finding_transition_not_allowed' USING ERRCODE = 'SH030';
        END IF;
        RETURN NEW;
    END IF;
    IF (CASE NEW.action
        WHEN 'plan' THEN v_prior.action IN ('raise', 'plan', 'reopen')
        WHEN 'complete' THEN v_prior.action = 'plan'
        WHEN 'close' THEN v_prior.action = 'complete'
        WHEN 'reopen' THEN v_prior.action IN ('complete', 'close')
        ELSE false END) IS NOT TRUE THEN
        RAISE EXCEPTION 'finding_transition_not_allowed' USING ERRCODE = 'SH030';
    END IF;
    IF NEW.action <> 'plan' AND (NEW.owner_user_id IS DISTINCT FROM v_prior.owner_user_id
                                 OR NEW.due_at IS DISTINCT FROM v_prior.due_at) THEN
        RAISE EXCEPTION 'owner_and_due_date_change_only_in_a_plan' USING ERRCODE = 'SH030';
    END IF;
    IF NEW.action = 'complete' AND NEW.actor IS DISTINCT FROM v_prior.owner_user_id THEN
        RAISE EXCEPTION 'action_owner_required' USING ERRCODE = 'SH030';
    END IF;

    IF NEW.maintenance_id IS NOT NULL THEN
        SELECT status, performed_date INTO v_maintenance_status, v_performed_on
          FROM public.equipment_maintenance
         WHERE tenant_id = NEW.tenant_id AND maintenance_id = NEW.maintenance_id
           AND equipment_id = v_finding.equipment_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'maintenance_not_for_finding_equipment' USING ERRCODE = 'SH030';
        END IF;
    END IF;
    -- A reopened finding says the earlier work was not enough, so its record does not count again.
    IF NEW.action = 'complete' AND EXISTS (
        SELECT 1 FROM public.corrective_finding_events
         WHERE tenant_id = NEW.tenant_id AND finding_id = NEW.finding_id AND action = 'complete'
           AND maintenance_id = NEW.maintenance_id) THEN
        RAISE EXCEPTION 'maintenance_already_used' USING ERRCODE = 'SH030';
    END IF;
    v_round_start := COALESCE(
        (SELECT max(occurred_at) FROM public.corrective_finding_events
          WHERE tenant_id = NEW.tenant_id AND finding_id = NEW.finding_id AND action = 'reopen'),
        v_finding.raised_at);
    -- The work on equipment is the platform's maintenance record: no second work order here.
    IF NEW.action = 'complete' AND v_finding.equipment_id IS NOT NULL
       AND (NEW.maintenance_id IS NULL OR v_maintenance_status IS DISTINCT FROM 'done'
            OR v_performed_on IS NULL
            OR v_performed_on < (v_round_start AT TIME ZONE 'UTC')::date) THEN
        RAISE EXCEPTION 'done_maintenance_required' USING ERRCODE = 'SH030';
    END IF;

    IF NEW.action = 'close' THEN
        -- Whoever completed any round of this finding verifies none of them.
        SELECT array_agg(actor), max(occurred_at) INTO v_completers, v_done_at
          FROM public.corrective_finding_events
         WHERE tenant_id = NEW.tenant_id AND finding_id = NEW.finding_id AND action = 'complete';
        IF (NEW.actor <> ALL (v_completers)) IS NOT TRUE THEN
            RAISE EXCEPTION 'self_verification_refused' USING ERRCODE = 'SH030';
        END IF;
        v_approver := public.inspection_version_approver(NEW.tenant_id, NEW.field_id,
            NEW.evidence_task_id, NEW.evidence_version, NEW.evidence_digest::text);
        IF v_approver IS NULL THEN
            RAISE EXCEPTION 'closing_evidence_not_reviewed' USING ERRCODE = 'SH030';
        END IF;
        IF (v_approver <> ALL (v_completers)) IS NOT TRUE THEN
            RAISE EXCEPTION 'closing_evidence_reviewed_by_action_owner' USING ERRCODE = 'SH030';
        END IF;
        SELECT recorded_at, equipment_id INTO v_evidence FROM public.inspection_evidence_versions
         WHERE tenant_id = NEW.tenant_id AND task_id = NEW.evidence_task_id
           AND version = NEW.evidence_version;
        IF (v_evidence.recorded_at > v_done_at) IS NOT TRUE THEN
            RAISE EXCEPTION 'closing_evidence_predates_action' USING ERRCODE = 'SH030';
        END IF;
        IF v_finding.equipment_id IS NOT NULL
           AND v_evidence.equipment_id IS DISTINCT FROM v_finding.equipment_id THEN
            RAISE EXCEPTION 'closing_evidence_other_equipment' USING ERRCODE = 'SH030';
        END IF;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS corrective_finding_event_guard ON corrective_finding_events;
CREATE TRIGGER corrective_finding_event_guard BEFORE INSERT ON corrective_finding_events
    FOR EACH ROW EXECUTE FUNCTION corrective_finding_event_guard();

-- Where the irrigation row behind an asset is, by the project it belongs to: every farm that its
-- project, the project's field or the machine's own field names, and that field. No row: the asset
-- references none (or names one that does not exist, which its foreign key refuses).
CREATE OR REPLACE FUNCTION irrigation_row_place(
    p_tenant uuid, p_node uuid, p_pump uuid, p_machine uuid, p_well uuid
) RETURNS TABLE (farm_ids text[], field_id text, field_known boolean)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT array_remove(ARRAY[p.farm_id, pf.farm_id, mf.farm_id]::text[], NULL),
           COALESCE(r.field_id, p.field_id),
           (p.field_id IS NULL OR pf.field_id IS NOT NULL)
               AND (r.field_id IS NULL OR mf.field_id IS NOT NULL)
      FROM (
        SELECT n.project_id, NULL::text AS field_id FROM public.irrigation_hydraulic_nodes n
         WHERE n.tenant_id = p_tenant AND n.id = p_node
        UNION ALL
        SELECT u.project_id, NULL FROM public.irrigation_pumps u
         WHERE u.tenant_id = p_tenant AND u.id = p_pump
        UNION ALL
        SELECT m.project_id, m.field_id FROM public.irrigation_machines m
         WHERE m.tenant_id = p_tenant AND m.id = p_machine
        UNION ALL
        SELECT s.project_id, NULL FROM public.irrigation_wells w
          LEFT JOIN public.irrigation_water_sources s
            ON s.tenant_id = w.tenant_id AND s.id = w.water_source_id
         WHERE w.tenant_id = p_tenant AND w.id = p_well
      ) r
      LEFT JOIN public.irrigation_projects p ON p.tenant_id = p_tenant AND p.id = r.project_id
      LEFT JOIN public.fields pf ON pf.tenant_id = p_tenant AND pf.field_id = p.field_id
      LEFT JOIN public.fields mf ON mf.tenant_id = p_tenant AND mf.field_id = r.field_id
$$;

-- What a foreign key cannot say: the node is of the asset's kind; the irrigation row is on this
-- farm, by its project and by that project's field, and a row whose farm nothing names is refused;
-- and one row stands behind one asset that is not retired. The advisory lock serialises two
-- registrations.
-- This guard alone reads across the tenant's farms: a row that stands behind an asset of a farm the
-- caller cannot see is taken all the same. It puts the caller's own scope back before it returns, so
-- the insert itself is still checked against it, and a refusal undoes the change with the rest of the
-- statement. Tenant isolation is not touched. (A setting on the function would need a superuser.)
CREATE OR REPLACE FUNCTION farm_asset_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_scope text := COALESCE(current_setting('app.enforce_farm_scope', true), '');
    v_place record;
    v_node text;
BEGIN
    NEW.registered_at := clock_timestamp();
    PERFORM set_config('app.enforce_farm_scope', 'off', true);
    IF NEW.hydraulic_node_id IS NOT NULL THEN
        SELECT node_type INTO v_node FROM public.irrigation_hydraulic_nodes
         WHERE tenant_id = NEW.tenant_id AND id = NEW.hydraulic_node_id;
        IF FOUND AND v_node IS DISTINCT FROM (CASE NEW.kind WHEN 'tank' THEN 'reservoir' ELSE NEW.kind END) THEN
            RAISE EXCEPTION 'asset_reference_kind_mismatch' USING ERRCODE = 'SH030';
        END IF;
    END IF;
    SELECT * INTO v_place FROM public.irrigation_row_place(NEW.tenant_id, NEW.hydraulic_node_id,
        NEW.pump_id, NEW.machine_id, NEW.well_id);
    IF FOUND THEN
        IF NEW.farm_id <> ANY (v_place.farm_ids) THEN
            RAISE EXCEPTION 'asset_reference_other_farm' USING ERRCODE = 'SH030';
        END IF;
        IF v_place.farm_ids = '{}' OR NOT v_place.field_known THEN
            RAISE EXCEPTION 'asset_reference_farm_unknown' USING ERRCODE = 'SH030';
        END IF;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('farm-assets:' || NEW.tenant_id::text, 0));
    PERFORM 1 FROM public.farm_assets a
     WHERE a.tenant_id = NEW.tenant_id
       AND (a.equipment_id = NEW.equipment_id OR a.well_id = NEW.well_id OR a.pump_id = NEW.pump_id
            OR a.machine_id = NEW.machine_id
            OR a.hydraulic_node_id = NEW.hydraulic_node_id)
       AND (SELECT r.status FROM public.farm_asset_revisions r
             WHERE r.tenant_id = a.tenant_id AND r.asset_id = a.asset_id
             ORDER BY r.revision DESC LIMIT 1) IS DISTINCT FROM 'retired';
    IF FOUND THEN
        RAISE EXCEPTION 'asset_reference_already_registered' USING ERRCODE = 'SH030';
    END IF;
    PERFORM set_config('app.enforce_farm_scope', v_scope, true);
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS farm_asset_guard ON farm_assets;
CREATE TRIGGER farm_asset_guard BEFORE INSERT ON farm_assets
    FOR EACH ROW EXECUTE FUNCTION farm_asset_guard();

CREATE OR REPLACE FUNCTION farm_asset_revision_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_prior record;
    v_ancestor uuid := NEW.parent_asset_id;
BEGIN
    NEW.recorded_at := clock_timestamp();
    -- One hierarchy change at a time per tenant, so two concurrent ones cannot close a cycle.
    PERFORM pg_advisory_xact_lock(hashtextextended('farm-assets:' || NEW.tenant_id::text, 0));
    SELECT revision, status, parent_asset_id INTO v_prior FROM public.farm_asset_revisions
     WHERE tenant_id = NEW.tenant_id AND asset_id = NEW.asset_id ORDER BY revision DESC LIMIT 1;
    IF NEW.revision IS DISTINCT FROM COALESCE(v_prior.revision, 0) + 1 THEN
        RAISE EXCEPTION 'asset_revision_conflict' USING ERRCODE = 'SH030';
    END IF;
    IF v_prior.status = 'retired' THEN
        RAISE EXCEPTION 'asset_retired' USING ERRCODE = 'SH030';
    END IF;
    -- A child it already had keeps its parent until it is moved; a new one is refused.
    IF NEW.parent_asset_id IS DISTINCT FROM v_prior.parent_asset_id
       AND (SELECT r.status FROM public.farm_asset_revisions r
             WHERE r.tenant_id = NEW.tenant_id AND r.asset_id = NEW.parent_asset_id
             ORDER BY r.revision DESC LIMIT 1) = 'retired' THEN
        RAISE EXCEPTION 'asset_parent_retired' USING ERRCODE = 'SH030';
    END IF;
    WHILE v_ancestor IS NOT NULL LOOP
        IF v_ancestor = NEW.asset_id THEN
            RAISE EXCEPTION 'asset_parent_cycle' USING ERRCODE = 'SH030';
        END IF;
        v_ancestor := (SELECT r.parent_asset_id FROM public.farm_asset_revisions r
                        WHERE r.tenant_id = NEW.tenant_id AND r.asset_id = v_ancestor
                        ORDER BY r.revision DESC LIMIT 1);
    END LOOP;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS farm_asset_revision_guard ON farm_asset_revisions;
CREATE TRIGGER farm_asset_revision_guard BEFORE INSERT ON farm_asset_revisions
    FOR EACH ROW EXECUTE FUNCTION farm_asset_revision_guard();

CREATE OR REPLACE FUNCTION asset_as_built_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_asset record;
    v_design jsonb;
    v_design_field text;
    v_asset_field text;
BEGIN
    NEW.recorded_at := clock_timestamp();
    NEW.design_relation := NULL;
    -- The register's lock, so the asset is not retired while this is written.
    PERFORM pg_advisory_xact_lock(hashtextextended('farm-assets:' || NEW.tenant_id::text, 0));
    SELECT a.kind, a.hydraulic_node_id, a.pump_id, a.machine_id, a.well_id, r.status, r.geometry
      INTO v_asset FROM public.farm_assets a
      JOIN public.farm_asset_revisions r ON r.tenant_id = a.tenant_id AND r.asset_id = a.asset_id
     WHERE a.tenant_id = NEW.tenant_id AND a.asset_id = NEW.asset_id
     ORDER BY r.revision DESC LIMIT 1;
    IF v_asset.status = 'retired' THEN
        RAISE EXCEPTION 'asset_retired' USING ERRCODE = 'SH030';
    END IF;
    IF NEW.version IS DISTINCT FROM (
        SELECT COALESCE(max(version), 0) + 1 FROM public.asset_as_built_versions
         WHERE tenant_id = NEW.tenant_id AND asset_id = NEW.asset_id) THEN
        RAISE EXCEPTION 'as_built_version_conflict' USING ERRCODE = 'SH030';
    END IF;
    IF NEW.design_specification_id IS NOT NULL THEN
        SELECT s.specification, s.field_id INTO v_design, v_design_field
          FROM public.irrigation_system_specifications s
          JOIN public.fields f ON f.tenant_id = s.tenant_id AND f.field_id = s.field_id
         WHERE s.tenant_id = NEW.tenant_id AND s.specification_id = NEW.design_specification_id
           AND s.content_digest = NEW.design_digest::text AND f.farm_id = NEW.farm_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'design_reference_mismatch' USING ERRCODE = 'SH030';
        END IF;
        SELECT p.field_id INTO v_asset_field FROM public.irrigation_row_place(NEW.tenant_id,
            v_asset.hydraulic_node_id, v_asset.pump_id, v_asset.machine_id, v_asset.well_id) p;
        -- An irrigation specification is not the design of a road or a building.
        IF v_asset.kind IN ('road', 'building') OR v_asset_field <> v_design_field THEN
            RAISE EXCEPTION 'design_not_for_asset' USING ERRCODE = 'SH030';
        END IF;
        NEW.design_relation := CASE WHEN v_asset_field IS NULL THEN 'not_checkable'
                                    ELSE 'same_field' END;
    END IF;
    -- Every measured value is in the comparison, and one that is not the design's (or, for the
    -- geometry, the register's) says 'differs', which the table then refuses without a reason.
    PERFORM 1 FROM (
        SELECT m.key, v_design -> m.key AS expected, m.value -> 'value' AS measured
          FROM jsonb_each(NEW.measurements) m
        UNION ALL
        SELECT 'geometry', v_asset.geometry, NEW.geometry WHERE NEW.geometry IS NOT NULL) v
     WHERE NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(NEW.comparison) c
         WHERE c ->> 'key' = v.key AND (c ->> 'status' = 'differs') = COALESCE(
            NULLIF(v.expected, 'null'::jsonb) <> NULLIF(v.measured, 'null'::jsonb), false));
    IF FOUND THEN
        RAISE EXCEPTION 'as_built_comparison_incomplete' USING ERRCODE = 'SH030';
    END IF;
    PERFORM 1 FROM public.fields WHERE tenant_id = NEW.tenant_id
       AND field_id = NEW.evidence_field_id AND farm_id = NEW.farm_id;
    IF NOT FOUND OR public.inspection_version_approver(NEW.tenant_id, NEW.evidence_field_id,
            NEW.evidence_task_id, NEW.evidence_version, NEW.evidence_digest::text) IS NULL THEN
        RAISE EXCEPTION 'as_built_evidence_not_reviewed' USING ERRCODE = 'SH030';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS asset_as_built_guard ON asset_as_built_versions;
CREATE TRIGGER asset_as_built_guard BEFORE INSERT ON asset_as_built_versions
    FOR EACH ROW EXECUTE FUNCTION asset_as_built_guard();

-- ── isolation, append-only and grants, the same for the five tables ─────────
-- tenant_isolation is permissive; the writer binding and the farm scope (v287, asked only while
-- app.enforce_farm_scope is on) are RESTRICTIVE, so no later permissive policy can widen them.
ALTER TABLE corrective_findings ENABLE ROW LEVEL SECURITY;
ALTER TABLE corrective_findings FORCE ROW LEVEL SECURITY;
ALTER TABLE corrective_finding_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE corrective_finding_events FORCE ROW LEVEL SECURITY;
ALTER TABLE farm_assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE farm_assets FORCE ROW LEVEL SECURITY;
ALTER TABLE farm_asset_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE farm_asset_revisions FORCE ROW LEVEL SECURITY;
ALTER TABLE asset_as_built_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE asset_as_built_versions FORCE ROW LEVEL SECURITY;
DO $$
DECLARE
    t record;
    r record;
BEGIN
    FOR t IN SELECT * FROM (VALUES
        ('corrective_findings', 'raised_by', 'sc_field_visible(field_id::text)', 'sc_field_writable(field_id::text)'),
        ('corrective_finding_events', 'actor', 'sc_field_visible(field_id::text)', 'sc_field_writable(field_id::text)'),
        ('farm_assets', 'registered_by', 'sc_farm_visible(farm_id::text)', 'sc_farm_writable(farm_id::text)'),
        ('farm_asset_revisions', 'recorded_by', 'sc_farm_visible(farm_id::text)', 'sc_farm_writable(farm_id::text)'),
        ('asset_as_built_versions', 'recorded_by', 'sc_farm_visible(farm_id::text)', 'sc_farm_writable(farm_id::text)')
    ) AS v(tbl, writer, visible, writable)
    LOOP
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON public.%I', t.tbl);
        EXECUTE format($p$CREATE POLICY tenant_isolation ON public.%I
            USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))
            WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))$p$, t.tbl);
        EXECUTE format('DROP POLICY IF EXISTS writer_is_the_caller ON public.%I', t.tbl);
        EXECUTE format($p$CREATE POLICY writer_is_the_caller ON public.%I AS RESTRICTIVE FOR INSERT
            WITH CHECK (%I = current_setting('app.current_user_id', true))$p$, t.tbl, t.writer);
        EXECUTE format('DROP POLICY IF EXISTS sc_farm_scope ON public.%I', t.tbl);
        -- Without v287 there is no scope to ask about; its functions create the policy when v320
        -- runs again after it. The routes read farm_access_grants themselves and fail closed.
        IF to_regprocedure('public.sc_field_writable(text)') IS NOT NULL THEN
            EXECUTE format($p$CREATE POLICY sc_farm_scope ON public.%I AS RESTRICTIVE FOR ALL
                USING (current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on' OR %s)
                WITH CHECK (current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on' OR %s)$p$,
                t.tbl, t.visible, t.writable);
        END IF;
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON public.%I', t.tbl || '_append_only', t.tbl);
        EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON public.%I '
            'FOR EACH ROW EXECUTE FUNCTION field_mgmt_append_only()', t.tbl || '_append_only', t.tbl);
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON public.%I', t.tbl || '_no_truncate', t.tbl);
        EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON public.%I '
            'FOR EACH STATEMENT EXECUTE FUNCTION field_mgmt_append_only()', t.tbl || '_no_truncate', t.tbl);
        -- Default privileges hand these to the application and jobs roles; take them back.
        FOR r IN
            SELECT DISTINCT a.grantee::regrole::text AS grantee
              FROM pg_class c, aclexplode(c.relacl) a
             WHERE c.oid = format('public.%I', t.tbl)::regclass
               AND a.privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE')
               AND a.grantee <> 0 AND a.grantee <> c.relowner
               AND NOT COALESCE((SELECT x.rolsuper FROM pg_roles x WHERE x.oid = a.grantee), false)
        LOOP
            EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON public.%I FROM %s', t.tbl, r.grantee);
        END LOOP;
    END LOOP;
END $$;

COMMENT ON TABLE corrective_findings IS
    'Non-conformance raised from a reviewed inspection evidence version; immutable (v320, ADR-0057)';
COMMENT ON TABLE corrective_finding_events IS
    'Append-only life of a corrective finding; the last event''s state is the finding''s state (v320)';
COMMENT ON TABLE farm_assets IS
    'Farm infrastructure identity; references equipment and irrigation rows, never copies them (v320)';
COMMENT ON TABLE farm_asset_revisions IS
    'Append-only name, status and geometry of a farm asset; the last revision is current (v320)';
COMMENT ON TABLE asset_as_built_versions IS
    'Append-only measured values of an asset against a design digest, differences included (v320)';
COMMIT;
