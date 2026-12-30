-- Agriai owns the six tenant-scoped Phase 10 data products below. Only the
-- platform's dedicated v307 caller may submit a typed command. The surrounding
-- platform transaction still decides atomicity, including any late failure.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $install$
BEGIN
    PERFORM pg_advisory_xact_lock(342, 1);
    IF to_regrole('sahool_r27_call_platform') IS NULL THEN
        RAISE EXCEPTION 'v342 requires v307 platform caller';
    END IF;
    IF to_regrole('sahool_agriai_learning_owner') IS NULL THEN
        CREATE ROLE sahool_agriai_learning_owner NOLOGIN NOINHERIT NOSUPERUSER
            NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='sahool_agriai_learning_owner'
                AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole
                     OR rolcreatedb OR rolreplication OR rolinherit))
       OR EXISTS (SELECT FROM pg_auth_members
                  WHERE 'sahool_agriai_learning_owner'::regrole IN (roleid,member))
       OR has_schema_privilege('sahool_agriai_learning_owner','public','CREATE') THEN
        RAISE EXCEPTION 'unexpected privileges on learning owner';
    END IF;
    IF EXISTS (SELECT FROM pg_proc WHERE proname='agriai_record_learning'
               AND pronamespace='public'::regnamespace
               AND (proowner <> 'sahool_agriai_learning_owner'::regrole
                   OR oid IS DISTINCT FROM to_regprocedure('public.agriai_record_learning(uuid,text,jsonb)'))) THEN
        RAISE EXCEPTION 'unexpected learning routine owner or overload';
    END IF;
END $install$;

GRANT USAGE,CREATE ON SCHEMA public TO sahool_agriai_learning_owner;
GRANT SELECT,INSERT ON public.feature_set_specs,public.training_datasets,
    public.model_lifecycle_decisions,public.scenario_runs,
    public.feature_set_versions_runtime,public.model_versions_runtime TO sahool_agriai_learning_owner;
GRANT UPDATE(quality_gates) ON public.feature_set_specs TO sahool_agriai_learning_owner;
GRANT UPDATE(status,quality) ON public.training_datasets TO sahool_agriai_learning_owner;
GRANT UPDATE(decision,rollout) ON public.model_lifecycle_decisions TO sahool_agriai_learning_owner;
GRANT UPDATE(projected,deltas) ON public.scenario_runs TO sahool_agriai_learning_owner;
GRANT UPDATE(feature_ids,feature_names) ON public.feature_set_versions_runtime TO sahool_agriai_learning_owner;
GRANT UPDATE(metrics,status) ON public.model_versions_runtime TO sahool_agriai_learning_owner;

SET LOCAL ROLE sahool_agriai_learning_owner;
CREATE OR REPLACE FUNCTION public.agriai_record_learning(t uuid, kind text, p jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $body$
DECLARE
    written text;
    key_name text;
BEGIN
    IF t IS NULL OR current_setting('role') IS DISTINCT FROM 'sahool_r27_call_platform'
       OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
       OR t::text IS DISTINCT FROM current_setting('app.tenant_id',true)
       OR jsonb_typeof(p) IS DISTINCT FROM 'object'
       OR (p ? 'tenant_id' AND p->>'tenant_id' IS DISTINCT FROM t::text) THEN
        RAISE EXCEPTION 'learning command scope mismatch' USING ERRCODE='42501';
    END IF;
    key_name := CASE kind
        WHEN 'spec' THEN 'feature_set_id' WHEN 'dataset' THEN 'dataset_id'
        WHEN 'decision' THEN 'decision_id' WHEN 'scenario' THEN 'scenario_id'
        WHEN 'feature_set' THEN 'feature_set_id' WHEN 'model' THEN 'model_id' END;
    IF key_name IS NULL OR jsonb_typeof(p->key_name) IS DISTINCT FROM 'string'
       OR btrim(p->>key_name)='' THEN
        RAISE EXCEPTION 'invalid learning command identity' USING ERRCODE='22023';
    END IF;
    CASE kind
      WHEN 'spec' THEN
        INSERT INTO public.feature_set_specs AS s
            (tenant_id,feature_set_id,name,version,entity_type,feature_names,label_names,freshness_hours,quality_gates)
        VALUES(t,p->>'feature_set_id',p->>'name',p->>'version',p->>'entity_type',
            coalesce(p->'feature_names','[]'),coalesce(p->'label_names','[]'),
            coalesce((p->>'freshness_hours')::int,24),coalesce(p->'quality_gates','{}'))
        ON CONFLICT (tenant_id,feature_set_id) DO UPDATE SET quality_gates=excluded.quality_gates
          WHERE (s.name,s.version,s.entity_type)=(excluded.name,excluded.version,excluded.entity_type)
        RETURNING feature_set_id INTO written;
      WHEN 'dataset' THEN
        INSERT INTO public.training_datasets AS d
            (tenant_id,dataset_id,feature_set_id,entity_type,entity_count,row_count,status,quality,object_uri)
        VALUES(t,p->>'dataset_id',p->>'feature_set_id',p->>'entity_type',
            coalesce((p->>'entity_count')::int,0),coalesce((p->>'row_count')::int,0),p->>'status',
            coalesce(p->'quality','{}'),p->>'object_uri')
        ON CONFLICT (tenant_id,dataset_id) DO UPDATE SET status=excluded.status,quality=excluded.quality
          WHERE (d.feature_set_id,d.entity_type)=(excluded.feature_set_id,excluded.entity_type)
        RETURNING dataset_id INTO written;
      WHEN 'decision' THEN
        INSERT INTO public.model_lifecycle_decisions AS d
            (tenant_id,decision_id,task,champion_model_id,challenger_model_id,decision,reasons,metric_deltas,rollout)
        VALUES(t,p->>'decision_id',p->>'task',p->>'champion_model_id',p->>'challenger_model_id',
            p->>'decision',coalesce(p->'reasons','[]'),coalesce(p->'metric_deltas','{}'),coalesce(p->'rollout','{}'))
        ON CONFLICT (tenant_id,decision_id) DO UPDATE SET decision=excluded.decision,rollout=excluded.rollout
          WHERE (d.task,d.champion_model_id,d.challenger_model_id)
            IS NOT DISTINCT FROM (excluded.task,excluded.champion_model_id,excluded.challenger_model_id)
        RETURNING decision_id INTO written;
      WHEN 'scenario' THEN
        INSERT INTO public.scenario_runs AS s
            (tenant_id,scenario_id,field_id,crop,assumptions,baseline,projected,deltas,risk_flags)
        VALUES(t,p->>'scenario_id',(p->>'field_id')::uuid,p->>'crop',coalesce(p->'assumptions','{}'),
            coalesce(p->'baseline','{}'),coalesce(p->'projected','{}'),coalesce(p->'deltas','{}'),coalesce(p->'risk_flags','[]'))
        ON CONFLICT (tenant_id,scenario_id) DO UPDATE SET projected=excluded.projected,deltas=excluded.deltas
          WHERE (s.field_id,s.crop) IS NOT DISTINCT FROM (excluded.field_id,excluded.crop)
        RETURNING scenario_id INTO written;
      WHEN 'feature_set' THEN
        INSERT INTO public.feature_set_versions_runtime AS f
            (tenant_id,feature_set_id,name,version,entity_type,feature_ids,feature_names,registry_version)
        VALUES(t,p->>'feature_set_id',p->>'name',p->>'version',p->>'entity_type',
            coalesce(p->'feature_ids','[]'),coalesce(p->'feature_names','[]'),coalesce(p->>'registry_version','feature-store.v1'))
        ON CONFLICT (tenant_id,feature_set_id) DO UPDATE SET feature_ids=excluded.feature_ids,feature_names=excluded.feature_names
          WHERE (f.name,f.version,f.entity_type)=(excluded.name,excluded.version,excluded.entity_type)
        RETURNING feature_set_id INTO written;
      WHEN 'model' THEN
        INSERT INTO public.model_versions_runtime AS m
            (tenant_id,model_id,model_name,version,task,framework,artifact_uri,artifact_hash,dataset_version_id,feature_set_id,metrics,status)
        VALUES(t,p->>'model_id',p->>'model_name',p->>'version',p->>'task',coalesce(p->>'framework','python'),
            p->>'artifact_uri',p->>'artifact_hash',p->>'dataset_version_id',p->>'feature_set_id',
            coalesce(p->'metrics','{}'),coalesce(p->>'status','registered'))
        -- The same artifact judged again on corrected data is the same model. As before v342 its row
        -- keeps the dataset and feature set it was first registered with.
        ON CONFLICT (tenant_id,model_id) DO UPDATE SET metrics=excluded.metrics,status=excluded.status
          WHERE (m.model_name,m.version,m.task,m.artifact_uri,m.artifact_hash)
            IS NOT DISTINCT FROM (excluded.model_name,excluded.version,excluded.task,excluded.artifact_uri,
                                  excluded.artifact_hash)
        RETURNING model_id INTO written;
    END CASE;
    IF written IS DISTINCT FROM p->>key_name THEN
        RAISE EXCEPTION 'learning command identity conflict' USING ERRCODE='23505';
    END IF;
    RETURN written;
END
$body$;
REVOKE ALL ON FUNCTION public.agriai_record_learning(uuid,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.agriai_record_learning(uuid,text,jsonb) TO sahool_r27_call_platform;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_agriai_learning_owner;
DO $verify$
BEGIN
    IF EXISTS (
        SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
         WHERE p.oid='public.agriai_record_learning(uuid,text,jsonb)'::regprocedure
           AND (a.grantee NOT IN ('sahool_agriai_learning_owner'::regrole,
                                  'sahool_r27_call_platform'::regrole) OR a.is_grantable)
    ) THEN
        RAISE EXCEPTION 'unexpected learning command grant';
    END IF;
END $verify$;
COMMIT;
