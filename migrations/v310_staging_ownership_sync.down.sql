-- v310 down: remove what v310 installed in THIS database (five routines its roles own, the
-- three R45 routines R27 roles own, EXECUTE for sahool_r39_plan_owner on two R27 writers, five
-- policies, the table, column and schema grants of its roles, CONNECT for worker identities
-- that are not logins), and put set_tenant_context(text) back in its v9_foundation form (SECURITY DEFINER,
-- search_path=public, pg_catalog), as R35's undo_tenant.sql does.
-- Cluster-wide roles are dropped only when nothing in any database still depends on them. A
-- worker identity that is a login (a deploy made it one) is left as it is, with its
-- membership and CONNECT: its credentials and binding are not this migration's.
-- A routine with an expected name but another owner (or, for the three R27-owned ones, another
-- body) is left alone, and the dependency check below then stops the down migration.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='60s';
SET LOCAL search_path=pg_catalog,public,pg_temp;

DO $v310_down$
DECLARE
    v310_roles constant text[] := ARRAY[
        'sahool_r33_plugin_worker', 'sahool_r33_actuator_worker', 'sahool_r34_model_worker',
        'sahool_r34_model_context_owner', 'sahool_r39_devices', 'sahool_r39_device_call',
        'sahool_r38_history_owner', 'sahool_r39_plan_owner'];
    workers constant text[] := ARRAY['sahool_r33_plugin_worker', 'sahool_r33_actuator_worker', 'sahool_r34_model_worker'];
    this_db oid := (SELECT oid FROM pg_database WHERE datname = current_database());
    item record;
    role_name text;
    detail text;
BEGIN
    IF NOT pg_try_advisory_xact_lock(21213310) THEN
        RAISE EXCEPTION 'v310 down: another v310 run holds advisory lock 21213310 in database %', current_database();
    END IF;

    FOR item IN SELECT * FROM (VALUES
        ('public.model_claim_metadata(uuid,uuid)', 'sahool_r34_model_context_owner'),
        ('public.model_prepare_alias(uuid,uuid)', 'sahool_r34_model_context_owner'),
        ('public.record_model_history(uuid,jsonb,jsonb)', 'sahool_r38_history_owner'),
        ('public.r39_plan(uuid,uuid,jsonb)', 'sahool_r39_plan_owner'),
        ('public.r39_record_dispatch(uuid,uuid,text,text,jsonb)', 'sahool_r39_plan_owner')) AS r(sig, own)
    LOOP
        IF EXISTS (SELECT FROM pg_proc p JOIN pg_roles o ON o.oid = p.proowner
                    WHERE p.oid = to_regprocedure(item.sig) AND o.rolname = item.own) THEN
            EXECUTE format('DROP FUNCTION %s RESTRICT', item.sig);
        END IF;
    END LOOP;
    FOR item IN SELECT * FROM (VALUES
        ('public.r39_register_device(uuid,text,text,text,text,text)', 'sahool_r27_owner_devices',
         '7115b4320a29afb37fb8749c4c95f2e0'),
        ('public.r39_ingest(uuid,text,text,numeric,text,timestamp with time zone,boolean)', 'sahool_r27_owner_devices',
         '7c7d0d68d43bf60d0e0998e953d5d271'),
        ('public.confirm_imagery_tracking(character varying,uuid,double precision,double precision,double precision,double precision)',
         'sahool_r27_owner_imagery', 'e151800103006e3a4c15b28eb3da34f4')) AS r(sig, own, src_md5)
    LOOP
        IF EXISTS (SELECT FROM pg_proc p JOIN pg_roles o ON o.oid = p.proowner
                    WHERE p.oid = to_regprocedure(item.sig) AND o.rolname = item.own AND md5(p.prosrc) = item.src_md5) THEN
            EXECUTE format('DROP FUNCTION %s RESTRICT', item.sig);
        END IF;
    END LOOP;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'sahool_r39_plan_owner') THEN
        FOR item IN SELECT to_regprocedure(s) AS fn FROM unnest(ARRAY[
            'public.write_actuator_command_outbox_enqueue(uuid,uuid,uuid,text,text,text,text,jsonb,text)',
            'public.write_iot_command_dispatch_dispatch(uuid,uuid,text,text,text,text,text,text,text,boolean,text,jsonb,jsonb)']) s
         WHERE to_regprocedure(s) IS NOT NULL
        LOOP
            EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM sahool_r39_plan_owner', item.fn);
        END LOOP;
    END IF;

    FOR item IN SELECT * FROM (VALUES
        ('device_command_scope', 'public.commands'),
        ('r34_model_context_claim', 'public.model_promotion_history_runtime'),
        ('r34_model_context_lock', 'public.model_promotion_history_runtime'),
        ('r34_model_context_version', 'public.model_versions_runtime'),
        ('r34_model_context_alias', 'public.model_serving_aliases_runtime')) AS p(pol, rel)
    LOOP
        IF to_regclass(item.rel) IS NOT NULL THEN
            EXECUTE format('DROP POLICY IF EXISTS %I ON %s', item.pol, item.rel);
        END IF;
    END LOOP;

    -- Table, column and schema grants of the v310 roles in this database.
    FOR item IN
        SELECT DISTINCT c.oid::regclass AS rel, a.grantee::regrole AS who
          FROM pg_class c, aclexplode(c.relacl) a
         WHERE a.grantee IN (SELECT oid FROM pg_roles WHERE rolname = ANY (v310_roles))
        UNION
        SELECT DISTINCT t.attrelid::regclass, a.grantee::regrole
          FROM pg_attribute t, aclexplode(t.attacl) a
         WHERE a.grantee IN (SELECT oid FROM pg_roles WHERE rolname = ANY (v310_roles))
    LOOP
        EXECUTE format('REVOKE ALL ON TABLE %s FROM %s', item.rel, item.who);
    END LOOP;
    FOR item IN
        SELECT DISTINCT n.nspname, a.grantee::regrole AS who
          FROM pg_namespace n, aclexplode(n.nspacl) a
         WHERE a.grantee IN (SELECT oid FROM pg_roles WHERE rolname = ANY (v310_roles))
    LOOP
        EXECUTE format('REVOKE ALL ON SCHEMA %I FROM %s', item.nspname, item.who);
    END LOOP;
    FOREACH role_name IN ARRAY workers LOOP
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = role_name AND NOT rolcanlogin) THEN
            EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM %I', current_database(), role_name);
        END IF;
    END LOOP;

    -- R35 undo_tenant.sql: only from the exact R35 form.
    IF EXISTS (SELECT FROM pg_proc p WHERE p.oid = to_regprocedure('public.set_tenant_context(text)')
                 AND NOT p.prosecdef AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
                 AND btrim(regexp_replace(regexp_replace(p.prosrc, '--[^\n]*', '', 'g'), '[[:space:]]+', ' ', 'g'))
                     = $b$BEGIN PERFORM set_config('app.current_tenant', p_tenant_id, true); END;$b$) THEN
        ALTER FUNCTION public.set_tenant_context(text) SET search_path=public,pg_catalog;
        ALTER FUNCTION public.set_tenant_context(text) SECURITY DEFINER;
    END IF;

    -- What still depends on a v310 role in this database must be the CONNECT of a login worker;
    -- anything else stops the down migration.
    SELECT string_agg(DISTINCT d.classid::regclass::text || ':' || d.deptype::text || ' ' || d.refobjid::regrole::text, ', ')
      INTO detail FROM pg_shdepend d
     WHERE d.refclassid = 'pg_authid'::regclass
       AND d.refobjid IN (SELECT oid FROM pg_roles WHERE rolname = ANY (v310_roles))
       AND (d.dbid = this_db OR (d.dbid = 0 AND d.classid = 'pg_database'::regclass AND d.objid = this_db))
       AND NOT (d.classid = 'pg_database'::regclass
                AND d.refobjid IN (SELECT oid FROM pg_roles WHERE rolname = ANY (workers) AND rolcanlogin));
    IF detail IS NOT NULL THEN
        RAISE EXCEPTION 'v310 down: objects in database % still depend on v310 roles: %', current_database(), detail;
    END IF;

    -- Roles: drop each that nothing in any database depends on, members before the roles they
    -- belong to. Login workers stay.
    FOREACH role_name IN ARRAY ARRAY['sahool_r33_plugin_worker', 'sahool_r33_actuator_worker', 'sahool_r34_model_worker',
                                     'sahool_r39_devices', 'sahool_r39_device_call', 'sahool_r34_model_context_owner',
                                     'sahool_r38_history_owner', 'sahool_r39_plan_owner'] LOOP
        CONTINUE WHEN NOT EXISTS (SELECT FROM pg_roles WHERE rolname = role_name);
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = role_name AND rolcanlogin) THEN
            RAISE NOTICE 'v310 down: % is a login; kept with its membership and CONNECT', role_name;
            CONTINUE;
        END IF;
        SELECT string_agg(DISTINCT coalesce(db.datname, '(shared)'), ', ') INTO detail
          FROM pg_shdepend d LEFT JOIN pg_database db ON db.oid = d.dbid
         WHERE d.refclassid = 'pg_authid'::regclass AND d.refobjid = role_name::regrole;
        IF detail IS NOT NULL THEN
            RAISE NOTICE 'v310 down: % kept, still used by: %', role_name, detail;
        ELSIF EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles u ON u.oid = m.member
                       WHERE m.roleid = role_name::regrole) THEN
            RAISE NOTICE 'v310 down: % kept, it still has members', role_name;
        ELSE
            EXECUTE format('DROP ROLE %I', role_name);
            RAISE NOTICE 'v310 down: % dropped', role_name;
        END IF;
    END LOOP;
END
$v310_down$;
COMMIT;
