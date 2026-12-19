-- v310: what staging received by hand in rounds R33 to R45 (16 Dec 2026), as one migration, so
-- a database built from this manifest matches staging. Only what the round reports say was
-- applied to staging is here:
--   * R34 (bind job): login identities sahool_r33_plugin_worker and sahool_r33_actuator_worker,
--     CONNECT on the database, each a member of its R27 lease caller role.
--   * R35 (model job): public.set_tenant_context(text) runs as SECURITY INVOKER with
--     search_path=pg_catalog,pg_temp (body, owner and grants kept); R34's model/apply.sql (role
--     sahool_r34_model_context_owner, its column grants and four policies, model_claim_metadata
--     and model_prepare_alias for sahool_r27_model_lease_caller); identity sahool_r34_model_worker
--     with CONNECT, a member of sahool_r27_model_lease_caller.
--   * R45 (install job): NOLOGIN roles sahool_r39_devices, sahool_r39_device_call,
--     sahool_r38_history_owner and sahool_r39_plan_owner, their grants, the RESTRICTIVE policy
--     device_command_scope on commands, record_model_history, r39_plan and r39_record_dispatch,
--     r39_register_device and r39_ingest (owned by sahool_r27_owner_devices, for
--     sahool_r39_device_call), confirm_imagery_tracking (owned by sahool_r27_owner_imagery, for
--     sahool_r27_call_platform), and EXECUTE for sahool_r39_plan_owner on two R27 writers.
-- R36 to R44 changed nothing on staging (local work, read-only probes, a rolled-back trial).
--
-- Deliberate differences from staging:
--   * The three worker identities are created NOLOGIN and without a password. Staging created
--     them LOGIN with a password; turning one into a login (ALTER ROLE ... LOGIN PASSWORD) is a
--     deploy step and never in the repository. Verify accepts either, and never reads or changes
--     LOGIN or the password.
--   * None in R45: every R45 step is here verbatim, including the five that touch R27 roles
--     (r39_register_device and r39_ingest owned by sahool_r27_owner_devices,
--     confirm_imagery_tracking owned by sahool_r27_owner_imagery, and EXECUTE for
--     sahool_r39_plan_owner on write_actuator_command_outbox_enqueue and
--     write_iot_command_dispatch_dispatch). v307's verify accepts exactly these five, in exactly
--     this form, and nothing else owned by or granted on an R27 role (see v307 and ADR-0041).
--   * No current_database() allow-list, no Railway scope checks, no owner-name check on
--     set_tenant_context.
--
-- Four outcomes, per database (option b — staging-only sync; production untouched):
--   * this database already has v310/R34-R45 objects (staging, a re-applied install): verify,
--     change nothing;
--   * nothing in this database depends on a v310 role and set_tenant_context is still in its
--     v9_foundation form (production, or a fresh database without opt-in): skip, change nothing;
--   * same empty state with explicit session opt-in SET sahool_v310.allow_install = 'on' (fresh-DB
--     certification tests only; never set by deploy runners): install (roles are created when the
--     cluster lacks them and reused when it has them; verify then checks their attributes);
--   * anything partial or different (including R35-altered set_tenant_context without R34/R45
--     objects, or v310 objects without R27): raise, naming what differs. Drift is never repaired;
--     the one exception is CONNECT on this database for the worker identities, which a copied or
--     restored database lacks and which is granted in verify/install modes when all of them lack
--     it; when only some lack it the database keeps it as found, with a WARNING (CONNECT block).
-- set_tenant_context is handled only when mode is verify or install (never on skip): in its
-- v9_foundation form (SECURITY DEFINER, search_path=public, pg_catalog, which every manifest run
-- restores) it is altered as R35 did; in the R35 form it is left alone; any other form raises.
-- Needs v307 (R27) in this database. A database without R27 (only when v307 was left out of the
-- run) gets nothing from v310 and a NOTICE; one with v310/R35 objects but no R27 raises.
-- Install needs a superuser (it creates roles and runs DDL as them). Verify only reads.
-- Grants nothing to sahool_app or sahool_jobs; the compose and bootstrap runners revoke EXECUTE
-- after their broad schema grant: on the five routines v310 roles own (v310 block), and on the
-- three owned by R27 roles (v307 block).
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='60s';
SET LOCAL search_path=pg_catalog,public,pg_temp;

DO $v310_state$
DECLARE
    v310_roles constant text[] := ARRAY[
        'sahool_r33_plugin_worker', 'sahool_r33_actuator_worker', 'sahool_r34_model_worker',
        'sahool_r34_model_context_owner', 'sahool_r39_devices', 'sahool_r39_device_call',
        'sahool_r38_history_owner', 'sahool_r39_plan_owner'];
    this_db oid := (SELECT oid FROM pg_database WHERE datname = current_database());
    r27_here boolean;
    r35_tenant_here boolean;
    allow_install boolean;
    footprint bigint;
    mode text;
BEGIN
    IF NOT pg_try_advisory_xact_lock(21213310) THEN
        RAISE EXCEPTION 'v310: another v310 run holds advisory lock 21213310 in database %', current_database();
    END IF;
    -- R27 (v307) in this database: its model lease owner owns lease_claim_promotions here.
    r27_here := EXISTS (
        SELECT FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
         WHERE p.oid = to_regprocedure('public.lease_claim_promotions(integer,text,integer)')
           AND r.rolname = 'sahool_r27_model_lease_owner');
    -- R35 trace: set_tenant_context(text) already converted to SECURITY INVOKER in this database.
    r35_tenant_here := EXISTS (
        SELECT FROM pg_proc p
         WHERE p.oid = to_regprocedure('public.set_tenant_context(text)')
           AND NOT p.prosecdef
           AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']);
    -- Fresh install is opt-in only (for live-PG certification tests); deploy runners never set it,
    -- so production databases with v307 and no R34-R45 objects skip v310 without any change.
    allow_install := current_setting('sahool_v310.allow_install', true) IS NOT DISTINCT FROM 'on';
    -- Anything in THIS database that depends on a v310 role, including CONNECT on it.
    SELECT count(*) INTO footprint FROM pg_shdepend d
     WHERE d.refclassid = 'pg_authid'::regclass
       AND d.refobjid IN (SELECT oid FROM pg_roles WHERE rolname = ANY (v310_roles))
       AND (d.dbid = this_db OR (d.dbid = 0 AND d.classid = 'pg_database'::regclass AND d.objid = this_db));
    IF NOT r27_here THEN
        IF footprint > 0 OR r35_tenant_here THEN
            RAISE EXCEPTION 'v310: database % has v310 objects but no R27 installation (v307)', current_database();
        END IF;
        mode := 'skip';
        RAISE NOTICE 'v310: database % has no R27 installation (v307); nothing to do', current_database();
    ELSIF footprint > 0 OR r35_tenant_here THEN
        mode := 'verify';
        RAISE NOTICE 'v310: database %=%', current_database(), mode;
    ELSIF allow_install THEN
        mode := 'install';
        IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
            RAISE EXCEPTION 'v310: installing in database % needs a superuser (it creates roles and runs DDL as them); % is not one',
                current_database(), current_user;
        END IF;
        RAISE NOTICE 'v310: database %=%', current_database(), mode;
    ELSE
        mode := 'skip';
        RAISE NOTICE 'v310: database % has no R34-R45 objects; skipping (staging-only sync)', current_database();
    END IF;
    PERFORM set_config('sahool_v310.mode', mode, true);
END
$v310_state$;

-- Install. The statements after the roles are the round scripts' own, byte for byte, run in
-- their order with their search_path (pg_catalog): R34 bind job, R34 model/apply.sql (as run by
-- the R35 job, after its database-name guard), then the R45 steps less the five listed above.
DO $v310_install$
DECLARE
    workers constant text[][] := ARRAY[
        ARRAY['sahool_r33_plugin_worker', 'sahool_r27_plugin_lease_caller'],
        ARRAY['sahool_r33_actuator_worker', 'sahool_r27_actuator_lease_caller'],
        ARRAY['sahool_r34_model_worker', 'sahool_r27_model_lease_caller']];
    model_context constant text[] := ARRAY[
        $v310$GRANT USAGE,CREATE ON SCHEMA public TO sahool_r34_model_context_owner;$v310$,
        $v310$-- UPDATE on one column permits a locking read of the pending promotion.
GRANT SELECT(id,tenant_id,promotion_id,created_at,status,claim_token,lease_until,decision,alias,target_model_id,previous_model_id),
 UPDATE(claim_token) ON public.model_promotion_history_runtime TO sahool_r34_model_context_owner;$v310$,
        $v310$GRANT SELECT(tenant_id,model_id,artifact_uri,artifact_hash) ON public.model_versions_runtime TO sahool_r34_model_context_owner;$v310$,
        $v310$GRANT SELECT(tenant_id,alias,promotion_id,model_id,previous_model_id),
 INSERT(tenant_id,alias,promotion_id,model_id,previous_model_id,status),
 UPDATE(promotion_id,model_id,previous_model_id,status,updated_at)
 ON public.model_serving_aliases_runtime TO sahool_r34_model_context_owner;$v310$,
        $v310$CREATE POLICY r34_model_context_claim ON public.model_promotion_history_runtime
 FOR SELECT TO sahool_r34_model_context_owner USING
 (tenant_id::text=current_setting('app.current_tenant',true) AND tenant_id::text=current_setting('app.tenant_id',true));$v310$,
        $v310$CREATE POLICY r34_model_context_lock ON public.model_promotion_history_runtime
 FOR UPDATE TO sahool_r34_model_context_owner USING
 (tenant_id::text=current_setting('app.current_tenant',true) AND tenant_id::text=current_setting('app.tenant_id',true))
 WITH CHECK (false);$v310$,
        $v310$CREATE POLICY r34_model_context_version ON public.model_versions_runtime
 FOR SELECT TO sahool_r34_model_context_owner USING
 (tenant_id::text=current_setting('app.current_tenant',true) AND tenant_id::text=current_setting('app.tenant_id',true));$v310$,
        $v310$CREATE POLICY r34_model_context_alias ON public.model_serving_aliases_runtime
 FOR ALL TO sahool_r34_model_context_owner USING
 (tenant_id::text=current_setting('app.current_tenant',true) AND tenant_id::text=current_setting('app.tenant_id',true))
 WITH CHECK (tenant_id::text=current_setting('app.current_tenant',true) AND tenant_id::text=current_setting('app.tenant_id',true));$v310$,
        $v310$SET LOCAL ROLE sahool_r34_model_context_owner;$v310$,
        $v310$CREATE FUNCTION public.model_claim_metadata(p_id uuid,p_token uuid) RETURNS TABLE(artifact_uri text,artifact_hash text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=on AS $body$
BEGIN
 RETURN QUERY SELECT v.artifact_uri::text,v.artifact_hash::text
 FROM public.model_promotion_history_runtime p
 LEFT JOIN public.model_versions_runtime v ON v.tenant_id=p.tenant_id AND v.model_id=p.target_model_id
 WHERE p.id=p_id AND p.claim_token=p_token AND p.status='pending' AND p.lease_until>clock_timestamp()
 AND p.tenant_id::text=current_setting('app.current_tenant',true)
 AND p.tenant_id::text=current_setting('app.tenant_id',true);
 IF NOT FOUND THEN RAISE EXCEPTION 'model claim unavailable' USING ERRCODE='42501'; END IF;
END $body$;$v310$,
        $v310$CREATE FUNCTION public.model_prepare_alias(p_id uuid,p_token uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=on AS $body$
DECLARE item record; active_id text; newer_id text;
BEGIN
 SELECT p.tenant_id,p.alias,p.promotion_id,p.target_model_id,p.previous_model_id,p.created_at,p.lease_until
 INTO item FROM public.model_promotion_history_runtime p
 WHERE p.id=p_id AND p.claim_token=p_token AND p.status='pending' AND p.decision='promote'
 AND p.lease_until>clock_timestamp()
 AND p.tenant_id::text=current_setting('app.current_tenant',true)
 AND p.tenant_id::text=current_setting('app.tenant_id',true)
 FOR UPDATE;
 IF NOT FOUND OR NOT EXISTS (SELECT FROM public.model_versions_runtime v
   WHERE v.tenant_id=item.tenant_id AND v.model_id=item.target_model_id
     AND v.artifact_uri::text<>'' AND v.artifact_hash::text<>'')
 THEN RAISE EXCEPTION 'model claim unavailable' USING ERRCODE='42501'; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('model-serving-alias:'||item.tenant_id::text||':'||item.alias,0));
 SELECT a.promotion_id INTO active_id FROM public.model_serving_aliases_runtime a
 WHERE a.tenant_id=item.tenant_id AND a.alias=item.alias FOR UPDATE;
 IF item.lease_until<=clock_timestamp() THEN RAISE EXCEPTION 'expired model claim' USING ERRCODE='42501'; END IF;
 IF active_id IS NOT NULL AND active_id<>item.promotion_id THEN
  SELECT p.promotion_id INTO newer_id FROM public.model_promotion_history_runtime p
  WHERE p.tenant_id=item.tenant_id AND p.promotion_id=active_id
    AND (p.created_at,p.id::text)>(item.created_at,p_id::text);
  IF FOUND THEN RETURN newer_id; END IF;
 END IF;
 INSERT INTO public.model_serving_aliases_runtime(tenant_id,alias,model_id,previous_model_id,promotion_id,status)
 VALUES(item.tenant_id,item.alias,item.target_model_id,item.previous_model_id,item.promotion_id,'pending_external_ack')
 ON CONFLICT(tenant_id,alias) DO UPDATE SET model_id=EXCLUDED.model_id,previous_model_id=EXCLUDED.previous_model_id,
   promotion_id=EXCLUDED.promotion_id,status='pending_external_ack',updated_at=now();
 RETURN NULL;
END $body$;$v310$,
        $v310$REVOKE ALL ON FUNCTION public.model_claim_metadata(uuid,uuid),public.model_prepare_alias(uuid,uuid) FROM PUBLIC;$v310$,
        $v310$GRANT EXECUTE ON FUNCTION public.model_claim_metadata(uuid,uuid),public.model_prepare_alias(uuid,uuid) TO sahool_r27_model_lease_caller;$v310$,
        $v310$RESET ROLE;$v310$,
        $v310$REVOKE CREATE ON SCHEMA public FROM sahool_r34_model_context_owner;$v310$];
    r45 constant text[] := ARRAY[
        $v310$CREATE ROLE sahool_r39_device_call NOLOGIN;$v310$,
        $v310$GRANT sahool_r39_device_call TO sahool_r39_devices;$v310$,
        $v310$GRANT SELECT, INSERT(command_id, command_type, actor_id, tenant_id, payload, source, status),
 UPDATE(status,result,error) ON public.commands TO sahool_r39_device_call;$v310$,
        $v310$CREATE POLICY device_command_scope ON public.commands AS RESTRICTIVE TO sahool_r39_device_call
 USING (command_type='device.create' AND tenant_id::text=current_setting('app.current_tenant',true))
 WITH CHECK (command_type='device.create' AND tenant_id::text=current_setting('app.current_tenant',true));$v310$,
        $v310$CREATE FUNCTION public.r39_register_device(t uuid,d text,n text,k text,f text,v text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF t IS NULL OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
  OR t::text IS DISTINCT FROM current_setting('app.tenant_id',true) THEN RAISE EXCEPTION 'missing tenant'; END IF;
 INSERT INTO public.iot_devices(device_id,tenant_id,name,type,field_id,firmware_version) VALUES(d,t,n,k,f,v);
 IF NOT FOUND THEN RAISE EXCEPTION 'device insert suppressed'; END IF;
 PERFORM 1 FROM public.iot_devices AS dev WHERE dev.tenant_id=t AND dev.device_id=d
    AND dev.name=n AND dev.type=k AND dev.field_id IS NOT DISTINCT FROM f
    AND dev.firmware_version IS NOT DISTINCT FROM v;
 IF NOT FOUND THEN RAISE EXCEPTION 'device insert mismatch'; END IF;
 RETURN true;
END $$;$v310$,
        $v310$CREATE FUNCTION public.r39_ingest(t uuid,d text,k text,x numeric,u text,stamp timestamptz,fresh boolean)
RETURNS TABLE(linked_field text) LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF t IS NULL OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
  OR t::text IS DISTINCT FROM current_setting('app.tenant_id',true) THEN RAISE EXCEPTION 'missing tenant'; END IF;
 SELECT field_id INTO linked_field FROM public.iot_devices WHERE tenant_id=t AND device_id=d FOR UPDATE;
 IF NOT FOUND THEN RETURN; END IF;
 INSERT INTO public.device_telemetry(tenant_id,device_id,sensor_type,value,unit,recorded_at) VALUES(t,d,k,x,u,stamp);
 IF NOT FOUND THEN RAISE EXCEPTION 'telemetry insert suppressed'; END IF;
 IF fresh THEN
  UPDATE public.iot_devices SET last_seen_at=now(),status='online' WHERE tenant_id=t AND device_id=d;
  IF NOT FOUND THEN RAISE EXCEPTION 'heartbeat suppressed'; END IF;
  PERFORM 1 FROM public.iot_devices AS dev WHERE dev.tenant_id=t AND dev.device_id=d
    AND dev.status='online' AND dev.last_seen_at=now();
  IF NOT FOUND THEN RAISE EXCEPTION 'heartbeat mismatch'; END IF;
 END IF;
 RETURN NEXT;
END $$;$v310$,
        $v310$ALTER FUNCTION public.r39_register_device(uuid,text,text,text,text,text) OWNER TO sahool_r27_owner_devices;$v310$,
        $v310$ALTER FUNCTION public.r39_ingest(uuid,text,text,numeric,text,timestamptz,boolean) OWNER TO sahool_r27_owner_devices;$v310$,
        $v310$REVOKE ALL ON FUNCTION public.r39_register_device(uuid,text,text,text,text,text),public.r39_ingest(uuid,text,text,numeric,text,timestamptz,boolean) FROM PUBLIC;$v310$,
        $v310$GRANT EXECUTE ON FUNCTION public.r39_register_device(uuid,text,text,text,text,text),public.r39_ingest(uuid,text,text,numeric,text,timestamptz,boolean) TO sahool_r39_device_call;$v310$,
        $v310$CREATE ROLE sahool_r38_history_owner NOLOGIN NOINHERIT NOBYPASSRLS;$v310$,
        $v310$GRANT USAGE ON SCHEMA public TO sahool_r38_history_owner;$v310$,
        $v310$GRANT SELECT, INSERT ON public.model_promotion_history_runtime,
 public.model_rollback_history_runtime, public.model_serving_aliases_runtime TO sahool_r38_history_owner;$v310$,
        $v310$GRANT UPDATE(model_id,previous_model_id,promotion_id,status,updated_at)
 ON public.model_serving_aliases_runtime TO sahool_r38_history_owner;$v310$,
        $v310$CREATE FUNCTION public.record_model_history(t uuid,p jsonb,r jsonb) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $body$
BEGIN
 IF t IS NULL OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
    OR t::text IS DISTINCT FROM current_setting('app.tenant_id',true) OR (p IS NULL AND r IS NULL)
 THEN RAISE EXCEPTION 'missing history scope'; END IF;
 IF p IS NOT NULL THEN
   IF EXISTS (SELECT FROM unnest(ARRAY['promotion_id','alias','decision']) k
              WHERE jsonb_typeof(p->k) IS DISTINCT FROM 'string' OR btrim(p->>k)='')
      OR (p->>'decision'='promote' AND (jsonb_typeof(p->'target_model_id') IS DISTINCT FROM 'string'
          OR btrim(p->>'target_model_id')=''))
   THEN RAISE EXCEPTION 'invalid promotion'; END IF;
   INSERT INTO public.model_promotion_history_runtime
      (tenant_id,promotion_id,alias,decision,target_model_id,previous_model_id,challenger_model_id,metric_delta,reasons,rollback_target_model_id)
   VALUES(t,p->>'promotion_id',p->>'alias',p->>'decision',p->>'target_model_id',p->>'previous_model_id',
          p->>'challenger_model_id',coalesce(p->'metric_delta','{}'),coalesce(p->'reasons','[]'),p->>'rollback_target_model_id')
   ON CONFLICT(tenant_id,promotion_id) DO NOTHING;
   IF FOUND THEN
     IF p->>'decision'='promote' THEN
       INSERT INTO public.model_serving_aliases_runtime(tenant_id,alias,model_id,previous_model_id,promotion_id,status)
       VALUES(t,p->>'alias',p->>'target_model_id',p->>'previous_model_id',p->>'promotion_id','pending_external_ack')
       ON CONFLICT(tenant_id,alias) DO UPDATE SET model_id=EXCLUDED.model_id,previous_model_id=EXCLUDED.previous_model_id,
          promotion_id=EXCLUDED.promotion_id,status=EXCLUDED.status,updated_at=now();
       IF NOT FOUND OR NOT EXISTS (SELECT FROM public.model_serving_aliases_runtime
          WHERE tenant_id=t AND alias=p->>'alias' AND promotion_id=p->>'promotion_id'
          AND model_id=p->>'target_model_id' AND previous_model_id IS NOT DISTINCT FROM p->>'previous_model_id'
          AND status='pending_external_ack')
       THEN RAISE EXCEPTION 'alias not recorded'; END IF;
     END IF;
   END IF;
   IF NOT EXISTS (SELECT FROM public.model_promotion_history_runtime
     WHERE tenant_id=t AND promotion_id=p->>'promotion_id' AND
     ROW(alias,decision,target_model_id,previous_model_id,challenger_model_id,metric_delta,reasons,rollback_target_model_id)
     IS NOT DISTINCT FROM ROW(p->>'alias',p->>'decision',p->>'target_model_id',p->>'previous_model_id',
       p->>'challenger_model_id',coalesce(p->'metric_delta','{}'),coalesce(p->'reasons','[]'),p->>'rollback_target_model_id'))
   THEN RAISE EXCEPTION 'promotion conflict'; END IF;
 END IF;
 IF r IS NOT NULL THEN
   IF EXISTS (SELECT FROM unnest(ARRAY['rollback_id','alias','from_model_id','to_model_id','reason']) k
              WHERE jsonb_typeof(r->k) IS DISTINCT FROM 'string' OR btrim(r->>k)='')
     OR coalesce(r->>'status','planned') NOT IN ('planned','pending')
   THEN RAISE EXCEPTION 'invalid rollback'; END IF;
   INSERT INTO public.model_rollback_history_runtime(tenant_id,rollback_id,alias,from_model_id,to_model_id,reason,status)
     VALUES(t,r->>'rollback_id',r->>'alias',r->>'from_model_id',r->>'to_model_id',r->>'reason',coalesce(r->>'status','planned'))
     ON CONFLICT(tenant_id,rollback_id) DO NOTHING;
   IF NOT EXISTS (SELECT FROM public.model_rollback_history_runtime
      WHERE tenant_id=t AND rollback_id=r->>'rollback_id' AND
       ROW(alias,from_model_id,to_model_id,reason) IS NOT DISTINCT FROM
       ROW(r->>'alias',r->>'from_model_id',r->>'to_model_id',r->>'reason'))
   THEN RAISE EXCEPTION 'rollback conflict'; END IF;
 END IF;
 RETURN true;
END
$body$;$v310$,
        $v310$ALTER FUNCTION public.record_model_history(uuid,jsonb,jsonb) OWNER TO sahool_r38_history_owner;$v310$,
        $v310$REVOKE ALL ON FUNCTION public.record_model_history(uuid,jsonb,jsonb) FROM PUBLIC;$v310$,
        $v310$GRANT EXECUTE ON FUNCTION public.record_model_history(uuid,jsonb,jsonb) TO sahool_r27_call_platform;$v310$,
        $v310$CREATE ROLE sahool_r39_plan_owner NOLOGIN NOINHERIT NOBYPASSRLS;$v310$,
        $v310$GRANT USAGE ON SCHEMA public TO sahool_r39_plan_owner;$v310$,
        $v310$GRANT SELECT, INSERT ON public.autonomous_execution_plan TO sahool_r39_plan_owner;$v310$,
        $v310$GRANT SELECT(tenant_id,field_id,execution_plan_id,command_id,actuator_type,protocol,target_id,command,idempotency_key)
 ON public.actuator_command_outbox TO sahool_r39_plan_owner;$v310$,
        $v310$GRANT SELECT(tenant_id,field_id,execution_id,dispatch_batch_id,envelope_id,command_id,protocol,target_id,status,physical_effect,reason,adapter_receipt,verification_contract)
 ON public.iot_command_dispatch TO sahool_r39_plan_owner;$v310$,
        $v310$GRANT EXECUTE ON FUNCTION public.write_actuator_command_outbox_enqueue(uuid, uuid, uuid, text, text, text, text, jsonb, text),
 public.write_iot_command_dispatch_dispatch(uuid, uuid, text, text, text, text, text, text, text, bool, text, jsonb, jsonb) TO sahool_r39_plan_owner;$v310$,
        $v310$CREATE FUNCTION public.r39_plan(t uuid,f uuid,p jsonb) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
 pid uuid; item jsonb; cmds jsonb := coalesce(p->'commands','[]'); replay boolean;
BEGIN
 IF t IS NULL OR f IS NULL OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
    OR t::text IS DISTINCT FROM current_setting('app.tenant_id',true) OR jsonb_typeof(p) IS DISTINCT FROM 'object'
    OR jsonb_typeof(cmds) IS DISTINCT FROM 'array'
 THEN RAISE EXCEPTION 'invalid plan context'; END IF;
 IF (SELECT count(DISTINCT value->>'idempotency_key') FROM jsonb_array_elements(cmds)) <> jsonb_array_length(cmds)
 THEN RAISE EXCEPTION 'missing or repeated key'; END IF;
 SELECT execution_plan_id INTO pid FROM public.actuator_command_outbox
 WHERE tenant_id=t AND idempotency_key=cmds->0->>'idempotency_key';
 replay := FOUND;
 IF replay THEN
   IF NOT EXISTS (SELECT FROM public.autonomous_execution_plan
     WHERE id=pid AND field_id=f AND tenant_id=t AND
     ROW(recommendation_id,source_state_id,mode,status,safety_gate,verification_plan) IS NOT DISTINCT FROM
     ROW(p->>'recommendation_id',p->>'source_state_id',p->>'mode',p->>'status',coalesce(p->'safety_gate','{}'),coalesce(p->'verification_plan','{}')))
     OR (SELECT count(*) FROM public.actuator_command_outbox WHERE tenant_id=t AND execution_plan_id=pid) <> jsonb_array_length(cmds)
   THEN RAISE EXCEPTION 'plan conflict'; END IF;
 ELSE
   INSERT INTO public.autonomous_execution_plan(tenant_id,field_id,recommendation_id,source_state_id,mode,status,safety_gate,verification_plan)
   VALUES(t,f,p->>'recommendation_id',p->>'source_state_id',p->>'mode',p->>'status',coalesce(p->'safety_gate','{}'),coalesce(p->'verification_plan','{}'))
   RETURNING id INTO STRICT pid;
 END IF;
 FOR item IN SELECT value FROM jsonb_array_elements(cmds) LOOP
   IF EXISTS (SELECT FROM unnest(ARRAY['command_id','actuator_type','protocol','target_id','idempotency_key']) k
              WHERE jsonb_typeof(item->k) IS DISTINCT FROM 'string' OR btrim(item->>k)='')
   THEN RAISE EXCEPTION 'invalid plan item'; END IF;
   IF NOT replay THEN
     PERFORM public.write_actuator_command_outbox_enqueue(t,f,pid,item->>'command_id',item->>'actuator_type',item->>'protocol',
      item->>'target_id',item->'command',item->>'idempotency_key');
   END IF;
   IF NOT EXISTS (SELECT FROM public.actuator_command_outbox WHERE tenant_id=t AND field_id=f AND execution_plan_id=pid
       AND idempotency_key=item->>'idempotency_key' AND command_id=item->>'command_id' AND actuator_type=item->>'actuator_type'
       AND protocol=item->>'protocol' AND target_id=item->>'target_id' AND command=item->'command')
   THEN RAISE EXCEPTION 'outbox conflict'; END IF;
 END LOOP;
 RETURN pid;
END $$;$v310$,
        $v310$CREATE FUNCTION public.r39_record_dispatch(t uuid,f uuid,e text,b text,r jsonb) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE effect boolean := coalesce((r->>'physical_effect')::boolean,false);
BEGIN
 IF t IS NULL OR f IS NULL OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
    OR t::text IS DISTINCT FROM current_setting('app.tenant_id',true) OR coalesce(btrim(e),'')='' OR coalesce(btrim(b),'')=''
    OR EXISTS (SELECT FROM unnest(ARRAY['envelope_id','command_id','protocol','target_id','status']) k
              WHERE jsonb_typeof(r->k) IS DISTINCT FROM 'string' OR btrim(r->>k)='')
    OR (r ? 'physical_effect' AND jsonb_typeof(r->'physical_effect') <> 'boolean')
 THEN RAISE EXCEPTION 'invalid dispatch context'; END IF;
 PERFORM public.write_iot_command_dispatch_dispatch(t,f,e,b,r->>'envelope_id',r->>'command_id',r->>'protocol',r->>'target_id',
   r->>'status',effect,r->>'reason',coalesce(r->'adapter_receipt','{}'),coalesce(r->'verification_contract','{}'));
 IF NOT EXISTS (SELECT FROM public.iot_command_dispatch WHERE tenant_id=t AND field_id=f AND execution_id=e AND dispatch_batch_id=b
     AND envelope_id=r->>'envelope_id' AND command_id=r->>'command_id' AND protocol=r->>'protocol' AND target_id=r->>'target_id'
     AND status=r->>'status' AND reason IS NOT DISTINCT FROM r->>'reason' AND physical_effect=effect AND adapter_receipt=coalesce(r->'adapter_receipt','{}')
     AND verification_contract=coalesce(r->'verification_contract','{}'))
 THEN RAISE EXCEPTION 'dispatch conflict'; END IF;
 RETURN true;
END $$;$v310$,
        $v310$ALTER FUNCTION public.r39_plan(uuid,uuid,jsonb) OWNER TO sahool_r39_plan_owner;$v310$,
        $v310$ALTER FUNCTION public.r39_record_dispatch(uuid,uuid,text,text,jsonb) OWNER TO sahool_r39_plan_owner;$v310$,
        $v310$REVOKE ALL ON FUNCTION public.r39_plan(uuid,uuid,jsonb),public.r39_record_dispatch(uuid,uuid,text,text,jsonb) FROM PUBLIC;$v310$,
        $v310$GRANT EXECUTE ON FUNCTION public.r39_plan(uuid,uuid,jsonb),public.r39_record_dispatch(uuid,uuid,text,text,jsonb) TO sahool_r27_call_platform;$v310$,
        $v310$CREATE FUNCTION public.confirm_imagery_tracking(varchar,uuid,float8,float8,float8,float8)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $body$
BEGIN
 IF $2 IS NULL OR $2::text IS DISTINCT FROM current_setting('app.current_tenant',true)
    OR $2::text IS DISTINCT FROM current_setting('app.tenant_id',true) THEN
    RAISE EXCEPTION 'imagery context mismatch';
 END IF;
 PERFORM public.write_imagery_automation_fields_track($1,$2,$3,$4,$5,$6);
 PERFORM 1 FROM public.imagery_automation_fields
    WHERE tenant_id=$2 AND field_id=$1
      AND bbox_west=$3 AND bbox_south=$4 AND bbox_east=$5 AND bbox_north=$6
    FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION 'unconfirmed imagery tracking'; END IF;
 RETURN true;
END
$body$;$v310$,
        $v310$ALTER FUNCTION public.confirm_imagery_tracking(varchar,uuid,float8,float8,float8,float8)
 OWNER TO sahool_r27_owner_imagery;$v310$,
        $v310$REVOKE ALL ON FUNCTION public.confirm_imagery_tracking(varchar,uuid,float8,float8,float8,float8) FROM PUBLIC;$v310$,
        $v310$GRANT EXECUTE ON FUNCTION public.confirm_imagery_tracking(varchar,uuid,float8,float8,float8,float8) TO sahool_r27_call_platform;$v310$];
    admin_name constant text := current_user;
    i integer;
    step text;
BEGIN
    IF current_setting('sahool_v310.mode', true) IS DISTINCT FROM 'install' THEN RETURN; END IF;
    PERFORM set_config('search_path', 'pg_catalog', true);
    FOR i IN 1 .. array_length(workers, 1) LOOP
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = workers[i][1]) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
                           workers[i][1]);
        END IF;
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), workers[i][1]);
        IF NOT EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid JOIN pg_roles u ON u.oid = m.member
                        WHERE g.rolname = workers[i][2] AND u.rolname = workers[i][1]) THEN
            EXECUTE format('GRANT %I TO %I', workers[i][2], workers[i][1]);
        END IF;
    END LOOP;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sahool_r34_model_context_owner') THEN
        CREATE ROLE sahool_r34_model_context_owner NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    FOREACH step IN ARRAY model_context LOOP
        EXECUTE step;
    END LOOP;
    IF current_user <> admin_name THEN
        RAISE EXCEPTION 'v310: the model context steps left role % set', current_user;
    END IF;
    -- R45 created sahool_r39_devices before its steps; its first step creates sahool_r39_device_call.
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sahool_r39_devices') THEN
        CREATE ROLE sahool_r39_devices NOLOGIN INHERIT NOBYPASSRLS;
    END IF;
    FOREACH step IN ARRAY r45 LOOP
        IF step ~ '^CREATE ROLE ([a-z0-9_]+) ' AND EXISTS (
            SELECT FROM pg_roles WHERE rolname = substring(step from '^CREATE ROLE ([a-z0-9_]+) ')) THEN
            CONTINUE;  -- created by another database of this cluster; verify checks its attributes
        END IF;
        IF step ~ '^GRANT sahool_r39_device_call TO sahool_r39_devices;$' AND EXISTS (
            SELECT FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid JOIN pg_roles u ON u.oid = m.member
             WHERE g.rolname = 'sahool_r39_device_call' AND u.rolname = 'sahool_r39_devices') THEN
            CONTINUE;
        END IF;
        EXECUTE step;
    END LOOP;
    PERFORM set_config('search_path', 'pg_catalog,public,pg_temp', true);
END
$v310_install$;

-- CONNECT is per database and the database ACL is not copied: CREATE DATABASE ... TEMPLATE, or a
-- restore under another name, leaves the workers without it. As a per-database install step
-- it is granted here, in install and in verify mode, when ALL existing worker identities lack
-- it on this database; when only some do, that is a deliberate revoke: a WARNING, no grant,
-- no raise. A grant is reported only once the database ACL shows it. Nothing else is repaired.
DO $v310_connect$
DECLARE
    present text[];
    missing text[];
    worker text;
BEGIN
    IF current_setting('sahool_v310.mode', true) IS NOT DISTINCT FROM 'skip' THEN RETURN; END IF;
    SELECT array_agg(w ORDER BY w) INTO present
      FROM unnest(ARRAY['sahool_r33_plugin_worker', 'sahool_r33_actuator_worker', 'sahool_r34_model_worker']) w
     WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = w);
    SELECT array_agg(w ORDER BY w) INTO missing FROM unnest(present) w
     WHERE NOT EXISTS (SELECT FROM pg_database db, aclexplode(db.datacl) a JOIN pg_roles g ON g.oid = a.grantee
                        WHERE db.datname = current_database() AND g.rolname = w AND a.privilege_type = 'CONNECT');
    IF missing IS NULL THEN RETURN; END IF;
    IF cardinality(missing) < cardinality(present) THEN
        -- Only some lack it: someone revoked it on purpose. Not granted, and not drift by itself.
        RAISE WARNING 'v310: CONNECT on database % is missing for % while the other worker identities have it; taken as a deliberate revoke and not granted',
            current_database(), array_to_string(missing, ', ');
        RETURN;
    END IF;
    FOREACH worker IN ARRAY missing LOOP
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), worker);
        IF EXISTS (SELECT FROM pg_database db, aclexplode(db.datacl) a JOIN pg_roles g ON g.oid = a.grantee
                    WHERE db.datname = current_database() AND g.rolname = worker AND a.privilege_type = 'CONNECT') THEN
            RAISE NOTICE 'v310: granted CONNECT on database % to %', current_database(), worker;
        END IF;  -- otherwise the grant had no effect (no privilege to grant it); verify raises below
    END LOOP;
END
$v310_connect$;

-- R35: set_tenant_context(text) runs with the caller's rights. The body, owner and grants stay.
DO $v310_tenant$
DECLARE
    f record;
    body constant text := $b$BEGIN PERFORM set_config('app.current_tenant', p_tenant_id, true); END;$b$;
BEGIN
    IF current_setting('sahool_v310.mode', true) IS NOT DISTINCT FROM 'skip' THEN RETURN; END IF;
    SELECT p.oid, p.prosecdef, p.proconfig, p.prosrc, p.proacl, p.proowner INTO f FROM pg_proc p
     WHERE p.oid = to_regprocedure('public.set_tenant_context(text)')
       AND p.prolang = (SELECT oid FROM pg_language WHERE lanname = 'plpgsql')
       AND p.prorettype = 'void'::regtype AND p.prokind = 'f' AND NOT p.proretset
       AND p.proargnames IS NOT DISTINCT FROM ARRAY['p_tenant_id']
       AND btrim(regexp_replace(regexp_replace(p.prosrc, '--[^\n]*', '', 'g'), '[[:space:]]+', ' ', 'g')) = body;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'v310: public.set_tenant_context(text) in database % is missing or not the v9_foundation function', current_database();
    END IF;
    IF NOT f.prosecdef AND f.proconfig IS NOT DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp'] THEN
        RETURN;  -- R35 form
    END IF;
    IF NOT (f.prosecdef AND f.proconfig IS NOT DISTINCT FROM ARRAY['search_path=public, pg_catalog']) THEN
        RAISE EXCEPTION 'v310: public.set_tenant_context(text) in database % is neither the v9_foundation nor the R35 form (SECURITY DEFINER=%, config=%)',
            current_database(), f.prosecdef, f.proconfig;
    END IF;
    ALTER FUNCTION public.set_tenant_context(text) SECURITY INVOKER;
    ALTER FUNCTION public.set_tenant_context(text) SET search_path=pg_catalog,pg_temp;
    IF NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid = f.oid AND p.proowner = f.proowner AND p.prosrc = f.prosrc
                     AND p.proacl IS NOT DISTINCT FROM f.proacl AND NOT p.prosecdef
                     AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']) THEN
        RAISE EXCEPTION 'v310: set_tenant_context changed beyond SECURITY INVOKER and search_path';
    END IF;
    RAISE NOTICE 'v310: set_tenant_context in database % now runs as SECURITY INVOKER (R35)', current_database();
END
$v310_tenant$;

-- Verify, in both modes. Read-only.
DO $v310_verify$
DECLARE
    v310_roles constant text[] := ARRAY[
        'sahool_r33_plugin_worker', 'sahool_r33_actuator_worker', 'sahool_r34_model_worker',
        'sahool_r34_model_context_owner', 'sahool_r39_devices', 'sahool_r39_device_call',
        'sahool_r38_history_owner', 'sahool_r39_plan_owner'];
    workers constant text[] := ARRAY['sahool_r33_plugin_worker', 'sahool_r33_actuator_worker', 'sahool_r34_model_worker'];
    this_db oid := (SELECT oid FROM pg_database WHERE datname = current_database());
    v310_oids oid[];
    problems text[] := '{}';
    detail text;
BEGIN
    IF current_setting('sahool_v310.mode', true) IS NOT DISTINCT FROM 'skip' THEN RETURN; END IF;
    PERFORM set_config('search_path', 'pg_catalog,public,pg_temp', true);
    SELECT array_agg(oid) INTO v310_oids FROM pg_roles WHERE rolname = ANY (v310_roles);

    -- Roles. LOGIN, password, connection limit and expiry of the three worker identities are a
    -- deploy concern and are not read.
    SELECT string_agg(r, ', ' ORDER BY r) INTO detail
      FROM (VALUES ('sahool_r34_model_context_owner', false), ('sahool_r39_devices', true),
                   ('sahool_r39_device_call', true), ('sahool_r38_history_owner', false),
                   ('sahool_r39_plan_owner', false), ('sahool_r33_plugin_worker', true),
                   ('sahool_r33_actuator_worker', true), ('sahool_r34_model_worker', true)) e(r, inherit)
     WHERE NOT EXISTS (
        SELECT FROM pg_roles g WHERE g.rolname = e.r AND g.rolinherit = e.inherit
           AND NOT (g.rolsuper OR g.rolcreaterole OR g.rolcreatedb OR g.rolreplication OR g.rolbypassrls)
           AND (e.r = ANY (workers) OR (NOT g.rolcanlogin AND g.rolconnlimit = -1
                                        AND g.rolvaliduntil IS NULL AND g.rolconfig IS NULL)));
    IF detail IS NOT NULL THEN problems := problems || ('roles missing or with other attributes: ' || detail); END IF;

    -- Memberships: exactly these four, without admin option, in either direction.
    WITH expected(k) AS (VALUES ('sahool_r27_plugin_lease_caller > sahool_r33_plugin_worker'),
                                ('sahool_r27_actuator_lease_caller > sahool_r33_actuator_worker'),
                                ('sahool_r27_model_lease_caller > sahool_r34_model_worker'),
                                ('sahool_r39_device_call > sahool_r39_devices')),
         actual(k) AS (
            SELECT m.roleid::regrole || ' > ' || m.member::regrole
                   || CASE WHEN m.admin_option THEN ' WITH ADMIN' ELSE '' END
              FROM pg_auth_members m WHERE m.roleid = ANY (v310_oids) OR m.member = ANY (v310_oids))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('role memberships: ' || detail); END IF;

    -- CONNECT on this database for the worker identities (R34, R35). Missing for all of them
    -- after the CONNECT block means its grant had no effect: drift. Missing for only some is the
    -- deliberate revoke that block warned about, and not drift by itself.
    SELECT string_agg(w, ', ' ORDER BY w) INTO detail FROM unnest(workers) w
     WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = w)
       AND NOT EXISTS (SELECT FROM pg_database db, aclexplode(db.datacl) a JOIN pg_roles g ON g.oid = a.grantee
                        WHERE db.oid = this_db AND g.rolname = w AND a.privilege_type = 'CONNECT');
    IF detail IS NOT NULL AND (SELECT count(*) FROM unnest(workers) w WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = w))
                              = cardinality(string_to_array(detail, ', ')) THEN
        problems := problems || ('CONNECT missing on this database: ' || detail);
    END IF;
    SELECT string_agg(DISTINCT g.rolname, ', ' ORDER BY g.rolname) INTO detail
      FROM pg_database db, aclexplode(db.datacl) a JOIN pg_roles g ON g.oid = a.grantee
     WHERE db.oid = this_db AND g.rolname = ANY (workers) AND a.privilege_type = 'CONNECT' AND a.is_grantable;
    IF detail IS NOT NULL THEN problems := problems || ('CONNECT on this database is grantable for: ' || detail); END IF;

    -- The tables these grants and policies rely on keep forced row-level security.
    SELECT string_agg(t, ', ' ORDER BY t) INTO detail
      FROM unnest(ARRAY['commands', 'autonomous_execution_plan', 'actuator_command_outbox', 'iot_command_dispatch',
                        'model_promotion_history_runtime', 'model_rollback_history_runtime',
                        'model_serving_aliases_runtime', 'model_versions_runtime']) t
     WHERE NOT EXISTS (SELECT FROM pg_class c WHERE c.oid = to_regclass('public.' || t)
                          AND c.relkind IN ('r', 'p') AND c.relrowsecurity AND c.relforcerowsecurity);
    IF detail IS NOT NULL THEN problems := problems || ('forced RLS missing: ' || detail); END IF;

    -- Schema: USAGE on public for the three owners, nothing else anywhere.
    WITH expected(k) AS (SELECT 'public ' || r || ' USAGE'
                           FROM unnest(ARRAY['sahool_r34_model_context_owner', 'sahool_r38_history_owner',
                                             'sahool_r39_plan_owner']) r),
         actual(k) AS (
            SELECT n.nspname || ' ' || a.grantee::regrole || ' ' || a.privilege_type
                   || CASE WHEN a.is_grantable THEN ' GRANTABLE' ELSE '' END
              FROM pg_namespace n, aclexplode(n.nspacl) a WHERE a.grantee = ANY (v310_oids))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('schema grants: ' || detail); END IF;

    -- Table grants.
    WITH expected(k) AS (VALUES
            ('commands sahool_r39_device_call SELECT'),
            ('model_promotion_history_runtime sahool_r38_history_owner SELECT'),
            ('model_promotion_history_runtime sahool_r38_history_owner INSERT'),
            ('model_rollback_history_runtime sahool_r38_history_owner SELECT'),
            ('model_rollback_history_runtime sahool_r38_history_owner INSERT'),
            ('model_serving_aliases_runtime sahool_r38_history_owner SELECT'),
            ('model_serving_aliases_runtime sahool_r38_history_owner INSERT'),
            ('autonomous_execution_plan sahool_r39_plan_owner SELECT'),
            ('autonomous_execution_plan sahool_r39_plan_owner INSERT')),
         actual(k) AS (
            SELECT c.oid::regclass::text || ' ' || a.grantee::regrole || ' ' || a.privilege_type
                   || CASE WHEN a.is_grantable THEN ' GRANTABLE' ELSE '' END
              FROM pg_class c, aclexplode(c.relacl) a WHERE a.grantee = ANY (v310_oids))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('table grants: ' || detail); END IF;

    -- Column grants.
    WITH cols(relation, own, priv, names) AS (VALUES
            ('public.commands', 'sahool_r39_device_call', 'INSERT',
             'command_id,command_type,actor_id,tenant_id,payload,source,status'),
            ('public.commands', 'sahool_r39_device_call', 'UPDATE', 'status,result,error'),
            ('public.model_serving_aliases_runtime', 'sahool_r38_history_owner', 'UPDATE',
             'model_id,previous_model_id,promotion_id,status,updated_at'),
            ('public.actuator_command_outbox', 'sahool_r39_plan_owner', 'SELECT',
             'tenant_id,field_id,execution_plan_id,command_id,actuator_type,protocol,target_id,command,idempotency_key'),
            ('public.iot_command_dispatch', 'sahool_r39_plan_owner', 'SELECT',
             'tenant_id,field_id,execution_id,dispatch_batch_id,envelope_id,command_id,protocol,target_id,status,physical_effect,reason,adapter_receipt,verification_contract'),
            ('public.model_promotion_history_runtime', 'sahool_r34_model_context_owner', 'SELECT',
             'id,tenant_id,promotion_id,created_at,status,claim_token,lease_until,decision,alias,target_model_id,previous_model_id'),
            ('public.model_promotion_history_runtime', 'sahool_r34_model_context_owner', 'UPDATE', 'claim_token'),
            ('public.model_versions_runtime', 'sahool_r34_model_context_owner', 'SELECT',
             'tenant_id,model_id,artifact_uri,artifact_hash'),
            ('public.model_serving_aliases_runtime', 'sahool_r34_model_context_owner', 'SELECT',
             'tenant_id,alias,promotion_id,model_id,previous_model_id'),
            ('public.model_serving_aliases_runtime', 'sahool_r34_model_context_owner', 'INSERT',
             'tenant_id,alias,promotion_id,model_id,previous_model_id,status'),
            ('public.model_serving_aliases_runtime', 'sahool_r34_model_context_owner', 'UPDATE',
             'promotion_id,model_id,previous_model_id,status,updated_at')),
         expected(k) AS (
            SELECT relation::regclass::text || '.' || c || ' ' || own || ' ' || priv
              FROM cols, unnest(string_to_array(names, ',')) c),
         actual(k) AS (
            SELECT t.attrelid::regclass::text || '.' || t.attname || ' ' || a.grantee::regrole || ' '
                   || a.privilege_type || CASE WHEN a.is_grantable THEN ' GRANTABLE' ELSE '' END
              FROM pg_attribute t, aclexplode(t.attacl) a WHERE a.grantee = ANY (v310_oids))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('column grants: ' || detail); END IF;

    -- Routines owned by v310 roles: exactly these five, plpgsql SECURITY DEFINER with the pinned
    -- body (md5 of prosrc as the round scripts create it) and settings, executable by the owner
    -- and one caller only (no PUBLIC, no grant option), no overloads.
    WITH v310_routines(sig, own, caller, cfg, src_md5) AS (VALUES
        ('public.model_claim_metadata(uuid,uuid)', 'sahool_r34_model_context_owner', 'sahool_r27_model_lease_caller',
         ARRAY['search_path=pg_catalog, pg_temp', 'row_security=on'], '07cb8d78882818674e833b8afe048f34'),
        ('public.model_prepare_alias(uuid,uuid)', 'sahool_r34_model_context_owner', 'sahool_r27_model_lease_caller',
         ARRAY['search_path=pg_catalog, pg_temp', 'row_security=on'], 'e95e606aa586397a9a7def0b8df22020'),
        ('public.record_model_history(uuid,jsonb,jsonb)', 'sahool_r38_history_owner', 'sahool_r27_call_platform',
         ARRAY['search_path=pg_catalog, pg_temp'], '052ae203b82e56e828c64ded9212fb1c'),
        ('public.r39_plan(uuid,uuid,jsonb)', 'sahool_r39_plan_owner', 'sahool_r27_call_platform',
         ARRAY['search_path=pg_catalog, pg_temp'], 'd6136cc856bf5358d337973df90741c8'),
        ('public.r39_record_dispatch(uuid,uuid,text,text,jsonb)', 'sahool_r39_plan_owner', 'sahool_r27_call_platform',
         ARRAY['search_path=pg_catalog, pg_temp'], '8f0c31d8d3a46f153d8113bd1b5904fa'))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        SELECT 'unexpected ' || p.oid::regprocedure::text FROM pg_proc p
         WHERE p.proowner = ANY (v310_oids)
           AND p.oid NOT IN (SELECT to_regprocedure(sig) FROM v310_routines WHERE to_regprocedure(sig) IS NOT NULL)
        UNION ALL
        SELECT 'missing ' || e.sig FROM v310_routines e WHERE to_regprocedure(e.sig) IS NULL
        UNION ALL
        SELECT 'differs ' || e.sig FROM v310_routines e JOIN pg_proc p ON p.oid = to_regprocedure(e.sig)
         WHERE NOT (p.proowner = e.own::regrole AND p.prosecdef AND p.prokind = 'f'
                AND p.prolang = (SELECT oid FROM pg_language WHERE lanname = 'plpgsql')
                AND md5(p.prosrc) = e.src_md5 AND p.proconfig = e.cfg
                AND p.pronargdefaults = 0 AND NOT p.proisstrict AND NOT p.proleakproof AND p.provolatile = 'v'
                AND (SELECT count(*) FROM pg_proc o WHERE o.pronamespace = p.pronamespace AND o.proname = p.proname) = 1
                AND ARRAY(SELECT a.grantee::regrole::text || '/' || a.grantor::regrole::text || '/'
                                 || a.privilege_type || '/' || a.is_grantable
                            FROM aclexplode(p.proacl) a ORDER BY 1)
                    = ARRAY(SELECT x FROM unnest(ARRAY[e.own || '/' || e.own || '/EXECUTE/false',
                                                       e.caller || '/' || e.own || '/EXECUTE/false']) x ORDER BY 1))
    ) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('routines: ' || detail); END IF;

    -- The five R45 items that touch R27 roles (see the header): the three routines R27 roles own,
    -- each exactly as R45 left it, and the two EXECUTE grants for sahool_r39_plan_owner. No
    -- other routine that a v310 role does not own grants anything to a v310 role.
    WITH r45_r27(sig, own, caller, src_md5) AS (VALUES
        ('public.r39_register_device(uuid,text,text,text,text,text)', 'sahool_r27_owner_devices',
         'sahool_r39_device_call', '7115b4320a29afb37fb8749c4c95f2e0'),
        ('public.r39_ingest(uuid,text,text,numeric,text,timestamp with time zone,boolean)', 'sahool_r27_owner_devices',
         'sahool_r39_device_call', '7c7d0d68d43bf60d0e0998e953d5d271'),
        ('public.confirm_imagery_tracking(character varying,uuid,double precision,double precision,double precision,double precision)',
         'sahool_r27_owner_imagery', 'sahool_r27_call_platform', 'e151800103006e3a4c15b28eb3da34f4')),
         plan_grants(fn) AS (VALUES
        ('write_actuator_command_outbox_enqueue(uuid,uuid,uuid,text,text,text,text,jsonb,text)'),
        ('write_iot_command_dispatch_dispatch(uuid,uuid,text,text,text,text,text,text,text,boolean,text,jsonb,jsonb)'))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        SELECT 'missing ' || e.sig FROM r45_r27 e WHERE to_regprocedure(e.sig) IS NULL
        UNION ALL
        SELECT 'differs ' || e.sig FROM r45_r27 e JOIN pg_proc p ON p.oid = to_regprocedure(e.sig)
         WHERE NOT (p.proowner = e.own::regrole AND p.prosecdef AND p.prokind = 'f'
                AND p.prolang = (SELECT oid FROM pg_language WHERE lanname = 'plpgsql')
                AND md5(p.prosrc) = e.src_md5 AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
                AND p.pronargdefaults = 0 AND NOT p.proisstrict AND NOT p.proleakproof AND p.provolatile = 'v'
                AND (SELECT count(*) FROM pg_proc o WHERE o.pronamespace = p.pronamespace AND o.proname = p.proname) = 1
                AND ARRAY(SELECT a.grantee::regrole::text || '/' || a.grantor::regrole::text || '/'
                                 || a.privilege_type || '/' || a.is_grantable
                            FROM aclexplode(p.proacl) a ORDER BY 1)
                    = ARRAY(SELECT x FROM unnest(ARRAY[e.own || '/' || e.own || '/EXECUTE/false',
                                                       e.caller || '/' || e.own || '/EXECUTE/false']) x ORDER BY 1))
        UNION ALL
        SELECT 'missing EXECUTE for sahool_r39_plan_owner on public.' || g.fn FROM plan_grants g
         WHERE NOT EXISTS (
            SELECT FROM pg_proc p, aclexplode(p.proacl) a
             WHERE p.oid = to_regprocedure('public.' || g.fn)
               AND a.grantee::regrole::text = 'sahool_r39_plan_owner' AND a.grantor = p.proowner
               AND a.privilege_type = 'EXECUTE' AND NOT a.is_grantable)
        UNION ALL
        SELECT 'unexpected EXECUTE for ' || a.grantee::regrole || ' on ' || p.oid::regprocedure
          FROM pg_proc p, aclexplode(p.proacl) a
         WHERE a.grantee = ANY (v310_oids) AND a.grantee <> p.proowner
           AND NOT (p.proowner = ANY (v310_oids))
           AND (p.oid::regprocedure::text, a.grantee::regrole::text, a.privilege_type, a.is_grantable) NOT IN (
                ('r39_register_device(uuid,text,text,text,text,text)', 'sahool_r39_device_call', 'EXECUTE', false),
                ('r39_ingest(uuid,text,text,numeric,text,timestamp with time zone,boolean)', 'sahool_r39_device_call', 'EXECUTE', false),
                ('write_actuator_command_outbox_enqueue(uuid,uuid,uuid,text,text,text,text,jsonb,text)', 'sahool_r39_plan_owner', 'EXECUTE', false),
                ('write_iot_command_dispatch_dispatch(uuid,uuid,text,text,text,text,text,text,text,boolean,text,jsonb,jsonb)', 'sahool_r39_plan_owner', 'EXECUTE', false))
    ) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('R45 items on R27 roles: ' || detail); END IF;

    -- Policies naming a v310 role: exactly these five.
    WITH expected(k) AS (VALUES
            ('commands device_command_scope RESTRICTIVE * {sahool_r39_device_call} '
             || '((command_type = ''device.create''::text) AND ((tenant_id)::text = current_setting(''app.current_tenant''::text, true))) '
             || '((command_type = ''device.create''::text) AND ((tenant_id)::text = current_setting(''app.current_tenant''::text, true)))'),
            ('model_promotion_history_runtime r34_model_context_claim r {sahool_r34_model_context_owner} '
             || '(((tenant_id)::text = current_setting(''app.current_tenant''::text, true)) AND ((tenant_id)::text = current_setting(''app.tenant_id''::text, true))) -'),
            ('model_promotion_history_runtime r34_model_context_lock w {sahool_r34_model_context_owner} '
             || '(((tenant_id)::text = current_setting(''app.current_tenant''::text, true)) AND ((tenant_id)::text = current_setting(''app.tenant_id''::text, true))) false'),
            ('model_versions_runtime r34_model_context_version r {sahool_r34_model_context_owner} '
             || '(((tenant_id)::text = current_setting(''app.current_tenant''::text, true)) AND ((tenant_id)::text = current_setting(''app.tenant_id''::text, true))) -'),
            ('model_serving_aliases_runtime r34_model_context_alias * {sahool_r34_model_context_owner} '
             || '(((tenant_id)::text = current_setting(''app.current_tenant''::text, true)) AND ((tenant_id)::text = current_setting(''app.tenant_id''::text, true))) '
             || '(((tenant_id)::text = current_setting(''app.current_tenant''::text, true)) AND ((tenant_id)::text = current_setting(''app.tenant_id''::text, true)))')),
         actual(k) AS (
            SELECT pol.polrelid::regclass::text || ' ' || pol.polname || ' '
                   || CASE WHEN pol.polpermissive THEN pol.polcmd::text ELSE 'RESTRICTIVE ' || pol.polcmd::text END || ' '
                   || (SELECT '{' || string_agg(r::regrole::text, ',' ORDER BY r::regrole::text) || '}'
                         FROM unnest(pol.polroles) r) || ' '
                   || coalesce(pg_get_expr(pol.polqual, pol.polrelid), '-') || ' '
                   || coalesce(pg_get_expr(pol.polwithcheck, pol.polrelid), '-')
              FROM pg_policy pol WHERE pol.polroles && v310_oids)
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('policies: ' || detail); END IF;

    -- Anything else in this database that depends on a v310 role (default privileges, owned
    -- objects other than the routines, grants on other kinds of object) is drift.
    SELECT string_agg(DISTINCT d.classid::regclass::text || ':' || d.deptype::text || ' ' || d.refobjid::regrole::text, ', ')
      INTO detail FROM pg_shdepend d
     WHERE d.refclassid = 'pg_authid'::regclass AND d.refobjid = ANY (v310_oids)
       AND (d.dbid = this_db OR (d.dbid = 0 AND NOT (d.classid = 'pg_database'::regclass AND d.objid <> this_db)))
       AND (d.classid, d.deptype) NOT IN (('pg_proc'::regclass, 'o'), ('pg_proc'::regclass, 'a'),
                                          ('pg_class'::regclass, 'a'), ('pg_namespace'::regclass, 'a'),
                                          ('pg_policy'::regclass, 'r'), ('pg_database'::regclass, 'a'));
    IF detail IS NOT NULL THEN problems := problems || ('other dependencies: ' || detail); END IF;

    -- set_tenant_context is in the R35 form (the block above raised on anything else).
    IF NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid = to_regprocedure('public.set_tenant_context(text)')
                     AND NOT p.prosecdef AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']) THEN
        problems := problems || 'set_tenant_context(text) is not SECURITY INVOKER with search_path=pg_catalog, pg_temp'::text;
    END IF;

    IF cardinality(problems) > 0 THEN
        RAISE EXCEPTION 'v310: staging-sync objects in database % are partial or differ from R34, R35 and R45 (this migration does not repair them): %',
            current_database(), array_to_string(problems, ' | ')
            USING HINT = 'Compare with migrations/v310_staging_ownership_sync.sql; restore the expected state or run its .down.sql on a database that should not have them.';
    END IF;
    RAISE NOTICE 'v310: checked database %: 8 roles, 5 routines, 5 policies, 3 R45 routines owned by R27 roles, 2 R45 grants on R27 writers',
        current_database();
END
$v310_verify$;
COMMIT;
