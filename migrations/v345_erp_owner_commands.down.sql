-- Retire the commands without deleting any marketplace records or another database's role.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $rollback$
BEGIN
  IF to_regrole('sahool_erp_intake_owner') IS NULL THEN RETURN; END IF;
  IF EXISTS (SELECT FROM pg_proc WHERE oid=to_regprocedure('public.erp_marketplace_command(uuid,text,jsonb)')
             AND proowner <> 'sahool_erp_intake_owner'::regrole) THEN
    RAISE EXCEPTION 'unexpected marketplace command owner';
  END IF;
  DROP FUNCTION IF EXISTS public.erp_marketplace_command(uuid,text,jsonb);
  REVOKE ALL ON public.marketplace_apps,public.marketplace_installations,
    public.usage_metering_records,public.webhook_subscriptions FROM sahool_erp_intake_owner;
  REVOKE USAGE ON SCHEMA public FROM sahool_erp_intake_owner;
END $rollback$;
COMMIT;
