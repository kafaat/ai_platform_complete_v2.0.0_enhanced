-- Field-management ledger commands preserve the caller transaction and the v281/v331 guards.
-- This migration grants no login access. Retire former direct writer grants at cutover.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $install$
BEGIN
    PERFORM pg_advisory_xact_lock(344, 1);
    IF to_regrole('sahool_r27_call_platform') IS NULL THEN
        RAISE EXCEPTION 'v344 requires v307 platform caller';
    END IF;
    IF to_regrole('sahool_farm_ledger_owner') IS NULL THEN
        CREATE ROLE sahool_farm_ledger_owner NOLOGIN NOINHERIT NOSUPERUSER
            NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='sahool_farm_ledger_owner'
                AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole
                     OR rolcreatedb OR rolreplication OR rolinherit))
       OR EXISTS (SELECT FROM pg_auth_members
                  WHERE 'sahool_farm_ledger_owner'::regrole IN (roleid,member))
       OR has_schema_privilege('sahool_farm_ledger_owner','public','CREATE') THEN
        RAISE EXCEPTION 'unexpected privileges on farm ledger owner';
    END IF;
    IF EXISTS (SELECT FROM pg_proc WHERE proname='field_record_farm_ledger'
               AND pronamespace='public'::regnamespace
               AND (proowner <> 'sahool_farm_ledger_owner'::regrole
                   OR oid IS DISTINCT FROM to_regprocedure('public.field_record_farm_ledger(uuid,text,jsonb)'))) THEN
        RAISE EXCEPTION 'unexpected farm ledger routine owner or overload';
    END IF;
END $install$;

GRANT USAGE,CREATE ON SCHEMA public TO sahool_farm_ledger_owner;
GRANT INSERT ON public.farm_energy_records,
  public.farm_equipment_records,
  public.farm_input_records,
  public.farm_labor_records,
  public.farm_operation_ledger,
  public.farm_revenue_records,
  public.farm_season_budget_lines,
  public.farm_water_records TO sahool_farm_ledger_owner;
GRANT SELECT ON public.farm_operation_ledger,public.farm_season_budget_lines,
    public.farm_revenue_records,public.farm_season_projects,public.farm_production_units,
    public.fields,public.farms,public.field_tasks,public.seasons,
    public.harvest_lots,public.custody_chain_events TO sahool_farm_ledger_owner;
-- v287 sc_farm_visible checks the manager's grant under tenant RLS.
GRANT SELECT(tenant_id,user_id,farm_id,is_active) ON public.farm_access_grants
    TO sahool_farm_ledger_owner;
GRANT SELECT(operation_id) ON public.farm_water_records,public.farm_energy_records,
    public.farm_equipment_records,public.farm_input_records,public.farm_labor_records
    TO sahool_farm_ledger_owner;
-- v331 harvest_revenue_guard uses FOR SHARE. PostgreSQL requires UPDATE on one
-- column to take a row lock. There is no season mutation command.
GRANT UPDATE(season_id) ON public.seasons TO sahool_farm_ledger_owner;
GRANT UPDATE(stage,category,planned_quantity,unit,planned_unit_cost,planned_cost,currency,
    source,editable,notes,updated_at) ON public.farm_season_budget_lines TO sahool_farm_ledger_owner;
GRANT UPDATE(custody_event_id,harvest_receipt_line,harvest_linked_by,field_id,product_name,
    quantity,unit,unit_price,harvest_reversed_amount,amount,harvest_reversal_ref,
    harvest_reversal_reason,harvest_reversed_at,harvest_reversed_by,distinct_from_receipt_line)
    ON public.farm_revenue_records TO sahool_farm_ledger_owner;

-- v281/v331 invoker guards reference public relations without qualification.
-- Resolve only the controlled schema before pg_temp, including in those triggers.
SET LOCAL ROLE sahool_farm_ledger_owner;
CREATE OR REPLACE FUNCTION public.field_record_farm_ledger(t uuid, kind text, p jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $body$
DECLARE
    written text;
    v record;
    fid text := p->>'field_id';
    farm text := p->>'farm_id';
    sid text := p->>'season_id';
    unit_id text := p->>'production_unit_id';
    field_farm text;
    unit_field text;
    unit_farm text;
    season_field text;
    season_farm text;
    project_farm text;
BEGIN
    IF t IS NULL OR current_setting('role') IS DISTINCT FROM 'sahool_r27_call_platform'
       OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
       OR coalesce(nullif(current_setting('app.tenant_id',true),''),t::text) <> t::text
       OR jsonb_typeof(p) IS DISTINCT FROM 'object'
       OR p->>'tenant_id' IS DISTINCT FROM t::text THEN
        RAISE EXCEPTION 'farm ledger scope mismatch' USING ERRCODE='42501';
    END IF;
    IF kind IN ('water','energy','labor','equipment','input') THEN
        IF NOT EXISTS (SELECT FROM public.farm_operation_ledger o
                       WHERE o.operation_id=p->>'operation_id' AND o.tenant_id=t
                         AND o.operation_date=(p->>'record_date')::date
                         AND (kind<>'water' OR (o.farm_id,o.field_id) IS NOT DISTINCT FROM (farm,fid))) THEN
            RAISE EXCEPTION 'invalid ledger parent' USING ERRCODE='23503';
        END IF;
    ELSIF kind IN ('operation','revenue') THEN
        IF kind='operation' AND coalesce(fid,farm,unit_id) IS NULL THEN
            RAISE EXCEPTION 'operation requires scope' USING ERRCODE='23503';
        END IF;
        IF fid IS NOT NULL THEN
            SELECT f.farm_id INTO field_farm FROM public.fields f WHERE f.tenant_id=t AND f.field_id=fid;
            IF NOT FOUND THEN RAISE EXCEPTION 'unknown field' USING ERRCODE='23503'; END IF;
        END IF;
        IF farm IS NOT NULL AND NOT EXISTS (SELECT FROM public.farms f WHERE f.tenant_id=t AND f.farm_id=farm) THEN
            RAISE EXCEPTION 'unknown farm' USING ERRCODE='23503';
        END IF;
        IF unit_id IS NOT NULL THEN
            SELECT u.field_id,u.farm_id INTO unit_field,unit_farm FROM public.farm_production_units u
                WHERE u.tenant_id=t AND u.production_unit_id=unit_id;
            IF NOT FOUND THEN RAISE EXCEPTION 'unknown production unit' USING ERRCODE='23503'; END IF;
        END IF;
        IF sid IS NOT NULL THEN
            SELECT s.field_id,f.farm_id INTO season_field,season_farm FROM public.seasons s
                LEFT JOIN public.fields f ON f.tenant_id=t AND f.field_id=s.field_id
                WHERE s.tenant_id=t AND s.season_id=sid;
            SELECT f.farm_id INTO project_farm FROM public.farm_season_projects f
                WHERE f.tenant_id=t AND f.season_id=sid;
        END IF;
        IF fid <> season_field OR farm <> field_farm OR season_farm <> coalesce(farm,field_farm)
           OR project_farm <> coalesce(farm,field_farm) OR unit_field <> fid
           OR unit_farm <> coalesce(farm,field_farm) OR unit_field <> season_field
           OR unit_farm <> season_farm OR unit_farm <> project_farm THEN
            RAISE EXCEPTION 'ledger references disagree' USING ERRCODE='23503';
        END IF;
        IF p->>'task_id' IS NOT NULL AND NOT EXISTS (SELECT FROM public.field_tasks ft
            WHERE ft.tenant_id=t AND ft.field_id=fid AND ft.task_id=(p->>'task_id')::uuid) THEN
            RAISE EXCEPTION 'unbound task' USING ERRCODE='23503';
        END IF;
    END IF;

    CASE kind
      -- These reads must lock rows through the owner as well. PostgreSQL
      -- requires an UPDATE grant for FOR UPDATE, even on a SELECT-only API.
      WHEN 'lock_receipt' THEN
        SELECT row_to_json(locked)::text INTO written FROM (
            SELECT r.revenue_id, r.field_id, r.season_id, r.quantity, r.unit_price, r.currency,
                   r.harvest_receipt_line, r.harvest_reversal_ref, r.harvest_reversal_reason,
                   r.harvest_supersedes_line, r.harvest_linked_by
              FROM public.farm_revenue_records r
             WHERE r.tenant_id=t AND r.custody_event_id=(p->>'custody_event_id')::bigint
               AND NOT EXISTS (
                    SELECT FROM public.farm_revenue_records newer WHERE newer.tenant_id=r.tenant_id
                       AND newer.harvest_supersedes_line=r.harvest_receipt_line
               ) FOR UPDATE OF r
        ) locked;
      WHEN 'lock_typed' THEN
        SELECT row_to_json(locked)::text INTO written FROM (
            SELECT r.harvest_receipt_line, r.distinct_from_receipt_line
              FROM public.farm_revenue_records r
             WHERE r.tenant_id=t AND r.season_id=sid AND r.revenue_id=p->>'revenue_id'
               AND r.custody_event_id IS NULL FOR UPDATE OF r
        ) locked;
      WHEN 'water' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_water_records,p);
        INSERT INTO public.farm_water_records (tenant_id, operation_id, record_date, farm_id, field_id,
            well_id, pump_id, pivot_id, hours_operated, water_volume_m3, measurement_method, notes)
        VALUES (t, v.operation_id, v.record_date, v.farm_id, v.field_id, v.well_id, v.pump_id,
            v.pivot_id, v.hours_operated, v.water_volume_m3, v.measurement_method, v.notes)
        RETURNING operation_id INTO written;
      WHEN 'energy' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_energy_records,p);
        INSERT INTO public.farm_energy_records (tenant_id, operation_id, record_date, energy_source,
            kwh, diesel_liters, hours_operated, equipment_id, well_id, pivot_id, notes)
        VALUES (t, v.operation_id, v.record_date, v.energy_source, v.kwh, v.diesel_liters,
            v.hours_operated, v.equipment_id, v.well_id, v.pivot_id, v.notes)
        RETURNING operation_id INTO written;
      WHEN 'equipment' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_equipment_records,p);
        INSERT INTO public.farm_equipment_records (tenant_id, operation_id, record_date, equipment_id,
            operator_id, hours_worked, fuel_liters, maintenance_cost, notes)
        VALUES (t, v.operation_id, v.record_date, v.equipment_id, v.operator_id, v.hours_worked,
            v.fuel_liters, v.maintenance_cost, v.notes)
        RETURNING operation_id INTO written;
      WHEN 'labor' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_labor_records,p);
        INSERT INTO public.farm_labor_records (tenant_id, operation_id, record_date, worker_id,
            workers_count, hours, wage_amount, notes)
        VALUES (t, v.operation_id, v.record_date, v.worker_id, v.workers_count, v.hours, v.wage_amount,
            v.notes)
        RETURNING operation_id INTO written;
      WHEN 'input' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_input_records,p);
        INSERT INTO public.farm_input_records (tenant_id, operation_id, record_date, input_type,
            inventory_item_id, quantity, unit, estimated_cost, notes)
        VALUES (t, v.operation_id, v.record_date, v.input_type, v.inventory_item_id, v.quantity,
            v.unit, v.estimated_cost, v.notes)
        RETURNING operation_id INTO written;
      WHEN 'operation' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_operation_ledger,p);
        INSERT INTO public.farm_operation_ledger (operation_id, tenant_id, season_id,
            production_unit_id, farm_id, field_id, operation_type, operation_date, execution_mode,
            contractor_id, status, notes, cost_amount, cost_category, currency, sync_status,
            created_by, task_id, created_at, updated_at)
        VALUES (v.operation_id, t, v.season_id, v.production_unit_id, v.farm_id, v.field_id,
            v.operation_type, v.operation_date, v.execution_mode, v.contractor_id, v.status, v.notes,
            v.cost_amount, v.cost_category, v.currency, v.sync_status, v.created_by, v.task_id, now(),
            now())
        RETURNING operation_id INTO written;
      WHEN 'reverse' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_revenue_records,p);
        UPDATE public.farm_revenue_records SET harvest_reversed_amount=amount, amount=0,
            harvest_reversal_ref=v.harvest_reversal_ref,
            harvest_reversal_reason=v.harvest_reversal_reason, harvest_reversed_at=now(),
            harvest_reversed_by=v.harvest_reversed_by
        WHERE tenant_id=t
        AND custody_event_id=v.custody_event_id
        AND harvest_reversal_ref IS NULL
        AND field_id=v.field_id
        AND season_id=v.season_id
        RETURNING revenue_id INTO written;
      WHEN 'link' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_revenue_records,p);
        UPDATE public.farm_revenue_records r SET custody_event_id=v.custody_event_id,
            harvest_receipt_line=v.harvest_receipt_line,
            harvest_linked_by=v.harvest_linked_by,field_id=v.field_id,product_name=l.crop,quantity=v.quantity,unit='kg',unit_price=v.unit_price
        FROM public.harvest_lots l
        WHERE l.tenant_id=t
        AND l.harvest_lot_id=(p->>'harvest_lot_id')
        AND l.field_id=v.field_id
        AND l.season_id=v.season_id
        AND r.tenant_id=t
        AND r.season_id=v.season_id
        AND r.revenue_id=v.revenue_id
        AND r.custody_event_id IS NULL
        AND (r.revenue_date=v.revenue_date OR
            r.revenue_date=public.harvest_local_sale_day(t,v.field_id,(p->>'sold_at')::timestamptz))
        AND r.amount=v.amount
        AND r.currency=v.currency
        RETURNING r.revenue_id INTO written;
      WHEN 'custody' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_revenue_records,p);
        INSERT INTO public.farm_revenue_records
            (tenant_id,field_id,season_id,revenue_date,product_name,quantity,unit,unit_price,amount,
            currency,source,created_by,custody_event_id,harvest_receipt_line,revenue_id,harvest_supersedes_line)
        SELECT
            t,v.field_id,v.season_id,v.revenue_date,l.crop,v.quantity,'kg',v.unit_price,v.amount,v.currency,'harvest_custody',v.created_by,v.custody_event_id,v.harvest_receipt_line,v.revenue_id,v.harvest_supersedes_line
        FROM public.harvest_lots l
        WHERE l.tenant_id=t
        AND l.harvest_lot_id=(p->>'harvest_lot_id')
        AND l.field_id=v.field_id
        AND l.season_id=v.season_id
        ON CONFLICT DO NOTHING
        RETURNING revenue_id INTO written;
      WHEN 'budget' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_season_budget_lines,p);
        INSERT INTO public.farm_season_budget_lines (budget_line_id, tenant_id, season_id, stage,
            category, planned_quantity, unit, planned_unit_cost, planned_cost, currency, source,
            editable, notes, created_by, created_at, updated_at)
        VALUES (v.budget_line_id, t, v.season_id, v.stage, v.category, v.planned_quantity, v.unit,
            v.planned_unit_cost, v.planned_cost, v.currency, v.source, v.editable, v.notes,
            v.created_by, now(), now())
        ON CONFLICT (budget_line_id)
        DO UPDATE SET stage = EXCLUDED.stage, category = EXCLUDED.category, planned_quantity =
            EXCLUDED.planned_quantity, unit = EXCLUDED.unit, planned_unit_cost =
            EXCLUDED.planned_unit_cost, planned_cost = EXCLUDED.planned_cost, currency =
            EXCLUDED.currency, source = EXCLUDED.source, editable = EXCLUDED.editable, notes =
            EXCLUDED.notes, updated_at = now()
        WHERE (farm_season_budget_lines.tenant_id, farm_season_budget_lines.season_id) =
            (EXCLUDED.tenant_id, EXCLUDED.season_id)
        RETURNING budget_line_id INTO written;
      WHEN 'revenue' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_revenue_records,p);
        INSERT INTO public.farm_revenue_records (revenue_id, tenant_id, season_id, production_unit_id,
            field_id, revenue_date, product_name, quantity, unit, unit_price, amount, currency, source,
            notes, created_by, harvest_receipt_line,distinct_from_receipt_line)
        VALUES (v.revenue_id, t, v.season_id, v.production_unit_id, v.field_id, v.revenue_date,
            v.product_name, v.quantity, v.unit, v.unit_price, v.amount, v.currency, v.source, v.notes,
            v.created_by, v.harvest_receipt_line, v.distinct_from_receipt_line)
        RETURNING revenue_id INTO written;
      WHEN 'declare' THEN
        SELECT * INTO v FROM jsonb_populate_record(NULL::public.farm_revenue_records,p);
        UPDATE public.farm_revenue_records SET harvest_receipt_line=v.harvest_receipt_line,
            distinct_from_receipt_line=v.distinct_from_receipt_line,
            harvest_linked_by=v.harvest_linked_by
        WHERE tenant_id=t
        AND revenue_id=v.revenue_id
        AND custody_event_id IS NULL
        RETURNING revenue_id INTO written;
      ELSE
        RAISE EXCEPTION 'unknown ledger command' USING ERRCODE='22023';
    END CASE;
    RETURN written;
END
$body$;
REVOKE ALL ON FUNCTION public.field_record_farm_ledger(uuid,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.field_record_farm_ledger(uuid,text,jsonb) TO sahool_r27_call_platform;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_farm_ledger_owner;
DO $verify$
BEGIN
    IF EXISTS (
        SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
         WHERE p.oid='public.field_record_farm_ledger(uuid,text,jsonb)'::regprocedure
           AND (a.grantee NOT IN ('sahool_farm_ledger_owner'::regrole,
                                  'sahool_r27_call_platform'::regrole) OR a.is_grantable)
    ) THEN
        RAISE EXCEPTION 'unexpected farm ledger command grant';
    END IF;
END $verify$;
COMMIT;
