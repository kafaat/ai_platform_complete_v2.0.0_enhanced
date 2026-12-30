-- Retire the commands without deleting any scientific data or another database's role.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $rollback$
BEGIN
  IF to_regrole('sahool_agriai_learning_owner') IS NULL THEN RETURN; END IF;
  IF EXISTS (SELECT FROM pg_proc WHERE oid=to_regprocedure('public.agriai_record_learning(uuid,text,jsonb)')
             AND proowner <> 'sahool_agriai_learning_owner'::regrole) THEN
    RAISE EXCEPTION 'unexpected learning command owner';
  END IF;
  DROP FUNCTION IF EXISTS public.agriai_record_learning(uuid,text,jsonb);
  REVOKE ALL ON public.feature_set_specs,public.training_datasets,
    public.model_lifecycle_decisions,public.scenario_runs,
    public.feature_set_versions_runtime,public.model_versions_runtime FROM sahool_agriai_learning_owner;
  REVOKE USAGE ON SCHEMA public FROM sahool_agriai_learning_owner;
END $rollback$;
COMMIT;
