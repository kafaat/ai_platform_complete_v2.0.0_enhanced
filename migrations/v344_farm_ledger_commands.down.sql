-- Withdraw only this interface. Keep ledger data and the cluster role intact.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $rollback$
BEGIN
    IF to_regrole('sahool_farm_ledger_owner') IS NULL THEN RETURN; END IF;
    IF EXISTS (SELECT FROM pg_proc WHERE oid=to_regprocedure('public.field_record_farm_ledger(uuid,text,jsonb)')
               AND proowner <> 'sahool_farm_ledger_owner'::regrole) THEN
        RAISE EXCEPTION 'unexpected ledger command owner';
    END IF;
    DROP FUNCTION IF EXISTS public.field_record_farm_ledger(uuid,text,jsonb);
    REVOKE ALL ON public.farm_energy_records,
  public.farm_equipment_records,
  public.farm_input_records,
  public.farm_labor_records,
  public.farm_operation_ledger,
  public.farm_revenue_records,
  public.farm_season_budget_lines,
  public.farm_water_records, public.seasons,public.fields,public.farms,public.field_tasks,
        public.farm_production_units,public.farm_season_projects,public.harvest_lots,
        public.custody_chain_events FROM sahool_farm_ledger_owner;
    REVOKE SELECT(tenant_id,user_id,farm_id,is_active) ON public.farm_access_grants
        FROM sahool_farm_ledger_owner;
    REVOKE USAGE ON SCHEMA public FROM sahool_farm_ledger_owner;
END $rollback$;
COMMIT;
