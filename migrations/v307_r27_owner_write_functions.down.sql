-- v307 down: remove what v307 installed in THIS database (51 routines, 10 policies, the R27
-- table, column, sequence and schema grants, the lease owners' default privileges). The 13
-- cluster-wide roles are dropped only when nothing in any database (or any shared object)
-- still depends on them; otherwise they are kept and a NOTICE names the databases.
-- A routine with an expected name but another owner is left alone, and anything that still
-- depends on an R27 role here afterwards stops the down migration instead of being dropped.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='60s';
SET LOCAL search_path=pg_catalog,public,pg_temp;

DO $v307_down$
DECLARE
    r27_roles constant text[] := ARRAY[
        'sahool_r27_owner_platform',
        'sahool_r27_owner_devices',
        'sahool_r27_owner_imagery',
        'sahool_r27_call_auth',
        'sahool_r27_call_field',
        'sahool_r27_call_actuator',
        'sahool_r27_call_platform',
        'sahool_r27_model_lease_owner',
        'sahool_r27_model_lease_caller',
        'sahool_r27_actuator_lease_owner',
        'sahool_r27_actuator_lease_caller',
        'sahool_r27_plugin_lease_owner',
        'sahool_r27_plugin_lease_caller'
    ];
    r27_oids oid[];
    this_db oid := (SELECT oid FROM pg_database WHERE datname = current_database());
    item record;
    detail text;
BEGIN
    IF NOT pg_try_advisory_xact_lock(21213311) THEN
        RAISE EXCEPTION 'v307 down: another R27 change holds advisory lock 21213311 in database %', current_database();
    END IF;
    SELECT array_agg(oid) INTO r27_oids FROM pg_roles WHERE rolname = ANY (r27_roles);
    IF r27_oids IS NULL THEN
        RAISE NOTICE 'v307 down: no R27 role in this cluster; nothing to remove';
        RETURN;
    END IF;

    FOR item IN SELECT * FROM (VALUES
        ('public.write_automation_rules_tick_automation(uuid,uuid)', 'sahool_r27_owner_platform'),
        ('public.write_users_seed_admin(character varying)', 'sahool_r27_owner_platform'),
        ('public.write_mfa_recovery_codes_clear_codes(integer)', 'sahool_r27_owner_platform'),
        ('public.write_mfa_recovery_codes_redeem_code(integer,text)', 'sahool_r27_owner_platform'),
        ('public.write_users_consume_step(bigint,integer)', 'sahool_r27_owner_platform'),
        ('public.write_users_verified(integer)', 'sahool_r27_owner_platform'),
        ('public.write_mfa_audit_events_audit_issue(integer,integer,uuid,text,text,text,text)', 'sahool_r27_owner_platform'),
        ('public.write_mfa_recovery_codes_issue_code(integer,uuid,text)', 'sahool_r27_owner_platform'),
        ('public.write_users_record_failure(integer,integer,integer)', 'sahool_r27_owner_platform'),
        ('public.write_users_rotate_secret(text,integer)', 'sahool_r27_owner_platform'),
        ('public.write_users_confirm_email(integer)', 'sahool_r27_owner_platform'),
        ('public.write_invitations_invite(text,character varying,uuid,character varying,integer,timestamp with time zone)', 'sahool_r27_owner_platform'),
        ('public.write_invitations_accept(timestamp with time zone,bigint)', 'sahool_r27_owner_platform'),
        ('public.write_invitations_revoke(bigint,uuid)', 'sahool_r27_owner_platform'),
        ('public.write_users_accept_user(character varying,character varying,character varying,character varying,uuid)', 'sahool_r27_owner_platform'),
        ('public.write_users_enroll(text,integer,boolean,text,text,uuid)', 'sahool_r27_owner_platform'),
        ('public.write_users_disable(integer)', 'sahool_r27_owner_platform'),
        ('public.write_users_activate_legacy(text,integer,text,boolean,text,text,uuid)', 'sahool_r27_owner_platform'),
        ('public.write_users_activate(integer,text,boolean,text,text,uuid)', 'sahool_r27_owner_platform'),
        ('public.write_users_change_password(character varying,integer)', 'sahool_r27_owner_platform'),
        ('public.write_users_create_owner(character varying,character varying,character varying)', 'sahool_r27_owner_platform'),
        ('public.write_users_change_role(character varying,integer,uuid)', 'sahool_r27_owner_platform'),
        ('public.write_users_deactivate(integer,uuid)', 'sahool_r27_owner_platform'),
        ('public.lock_reviewer(uuid,text)', 'sahool_r27_owner_platform'),
        ('public.lock_team_member(integer,uuid)', 'sahool_r27_owner_platform'),
        ('public.lock_invitation(text)', 'sahool_r27_owner_platform'),
        ('public.write_actuator_command_outbox_enqueue(uuid,uuid,uuid,text,text,text,text,jsonb,text)', 'sahool_r27_owner_devices'),
        ('public.write_iot_command_dispatch_dispatch(uuid,uuid,text,text,text,text,text,text,text,boolean,text,jsonb,jsonb)', 'sahool_r27_owner_devices'),
        ('public.write_device_telemetry_record_sensor(uuid,character varying,character varying,numeric,character varying,timestamp with time zone)', 'sahool_r27_owner_devices'),
        ('public.write_iot_devices_register_device(character varying,uuid,character varying,character varying,character varying,character varying)', 'sahool_r27_owner_devices'),
        ('public.write_iot_devices_mark_online(text)', 'sahool_r27_owner_devices'),
        ('public.write_field_state_snapshots_snapshot(uuid,text,text,jsonb,uuid,timestamp with time zone,bigint,integer)', 'sahool_r27_owner_imagery'),
        ('public.write_imagery_automation_fields_track(character varying,uuid,double precision,double precision,double precision,double precision)', 'sahool_r27_owner_imagery'),
        ('public.write_imagery_automation_fields_refresh(character varying,uuid,double precision,double precision,double precision,double precision,character varying,date,character varying,integer,integer)', 'sahool_r27_owner_imagery'),
        ('public.write_imagery_automation_fields_vegetation(text,double precision,date)', 'sahool_r27_owner_imagery'),
        ('public.write_imagery_automation_fields_moisture(text,double precision,date,double precision,date)', 'sahool_r27_owner_imagery'),
        ('public.lease_claim_promotions(integer,text,integer)', 'sahool_r27_model_lease_owner'),
        ('public.lease_claim_rollbacks(integer,text,integer)', 'sahool_r27_model_lease_owner'),
        ('public.lease_reclaim_promotions()', 'sahool_r27_model_lease_owner'),
        ('public.lease_reclaim_rollbacks()', 'sahool_r27_model_lease_owner'),
        ('public.lease_finalize_promotion(uuid,uuid,text,text)', 'sahool_r27_model_lease_owner'),
        ('public.lease_finalize_rollback(uuid,uuid,text)', 'sahool_r27_model_lease_owner'),
        ('public.lease_claim_dispatch(integer,text,integer)', 'sahool_r27_actuator_lease_owner'),
        ('public.lease_reclaim_dispatch()', 'sahool_r27_actuator_lease_owner'),
        ('public.lease_finalize_dispatch(uuid,uuid,text,boolean,text,jsonb)', 'sahool_r27_actuator_lease_owner'),
        ('public.lease_claim_runs(integer,text,integer)', 'sahool_r27_plugin_lease_owner'),
        ('public.lease_claim_plugin_events(integer,text,integer)', 'sahool_r27_plugin_lease_owner'),
        ('public.lease_reclaim_runs()', 'sahool_r27_plugin_lease_owner'),
        ('public.lease_reclaim_plugin_events()', 'sahool_r27_plugin_lease_owner'),
        ('public.lease_finalize_run(uuid,uuid,text)', 'sahool_r27_plugin_lease_owner'),
        ('public.lease_finalize_plugin_event(uuid,uuid,text)', 'sahool_r27_plugin_lease_owner')
    ) AS f(sig, own) LOOP
        IF EXISTS (SELECT FROM pg_proc WHERE oid = to_regprocedure(item.sig)
                    AND proowner = (SELECT oid FROM pg_roles WHERE rolname = item.own)) THEN
            EXECUTE format('DROP FUNCTION %s', item.sig);
        END IF;
    END LOOP;

    FOR item IN SELECT pol.polname, pol.polrelid::regclass AS rel FROM pg_policy pol
                 WHERE pol.polname IN (
                       'sahool_r27_model_lease_owner_read', 'sahool_r27_model_lease_owner_update',
                       'sahool_r27_actuator_lease_owner_read', 'sahool_r27_actuator_lease_owner_update',
                       'sahool_r27_plugin_lease_owner_read', 'sahool_r27_plugin_lease_owner_update')
                   AND pol.polrelid IN (
                       'public.model_promotion_history_runtime'::regclass,
                       'public.model_rollback_history_runtime'::regclass,
                       'public.iot_command_dispatch'::regclass,
                       'public.marketplace_plugin_execution_runs'::regclass,
                       'public.marketplace_plugin_runtime_events'::regclass) LOOP
        EXECUTE format('DROP POLICY %I ON %s', item.polname, item.rel);
    END LOOP;

    -- Table and sequence grants (a table REVOKE also removes the column grants).
    FOR item IN SELECT DISTINCT c.oid::regclass AS rel, c.relkind::text AS relkind, a.grantee::regrole AS grantee
                  FROM pg_class c, aclexplode(c.relacl) a WHERE a.grantee = ANY (r27_oids)
                UNION
                SELECT DISTINCT t.attrelid::regclass, 'r', a.grantee::regrole
                  FROM pg_attribute t, aclexplode(t.attacl) a WHERE a.grantee = ANY (r27_oids) LOOP
        EXECUTE format('REVOKE ALL ON %s %s FROM %s',
                       CASE WHEN item.relkind = 'S' THEN 'SEQUENCE' ELSE 'TABLE' END, item.rel, item.grantee);
    END LOOP;
    EXECUTE format('REVOKE ALL ON SCHEMA public FROM %s',
                   (SELECT string_agg(quote_ident(r), ', ') FROM unnest(r27_roles) r
                     WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = r)));
    FOR item IN SELECT defaclrole::regrole AS own FROM pg_default_acl
                 WHERE defaclrole = ANY (r27_oids) AND defaclnamespace = 0 AND defaclobjtype = 'f' LOOP
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %s GRANT EXECUTE ON FUNCTIONS TO PUBLIC', item.own);
    END LOOP;

    SELECT string_agg(DISTINCT d.classid::regclass::text || ':' || d.deptype::text || ' ' || d.refobjid::regrole::text, ', ')
      INTO detail FROM pg_shdepend d
     WHERE d.dbid = this_db AND d.refclassid = 'pg_authid'::regclass AND d.refobjid = ANY (r27_oids);
    IF detail IS NOT NULL THEN
        RAISE EXCEPTION 'v307 down: objects in database % still depend on R27 roles after removal (not created by v307): %',
            current_database(), detail;
    END IF;

    SELECT string_agg(DISTINCT coalesce(db.datname, '<shared object>'), ', ') INTO detail
      FROM pg_shdepend d LEFT JOIN pg_database db ON db.oid = d.dbid
     WHERE d.dbid <> this_db AND d.refclassid = 'pg_authid'::regclass AND d.refobjid = ANY (r27_oids);
    IF detail IS NULL AND EXISTS (SELECT FROM pg_auth_members WHERE roleid = ANY (r27_oids) OR member = ANY (r27_oids)) THEN
        detail := 'role memberships';
    END IF;
    IF detail IS NOT NULL THEN
        RAISE NOTICE 'v307 down: R27 removed from database %; the 13 roles are kept, still used by: %',
            current_database(), detail;
        RETURN;
    END IF;
    FOR item IN SELECT rolname FROM pg_roles WHERE oid = ANY (r27_oids) ORDER BY oid DESC LOOP
        EXECUTE format('DROP ROLE %I', item.rolname);
    END LOOP;
    RAISE NOTICE 'v307 down: R27 removed from database % and the 13 roles dropped', current_database();
END
$v307_down$;
COMMIT;
