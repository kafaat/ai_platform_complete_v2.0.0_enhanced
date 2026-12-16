-- v307: R27 owner-write, lock and lease routines (installed by hand on staging, 16 Dec 2026).
--
-- Converted from the reviewed R27 install script (install27.sql, sha256 dd5b8110c9f8...).
-- It creates 13 NOLOGIN roles, 51 SECURITY DEFINER routines owned by six of them, each
-- executable only by its owner and one caller role, 10 policies for the three lease owners,
-- and narrow table, column, sequence and schema grants. It grants nothing to sahool_app or
-- sahool_jobs and revokes none of their grants. Application code that calls these routines
-- ships in later changes, after every database built from this manifest has them.
--
-- Roles are cluster-wide; everything else is per database. Three outcomes, per database:
--   * no R27 dependency in this database: install (create the roles first if the cluster
--     has none of them, reuse them if it has all 13 with the expected attributes);
--   * this database already has R27 (staging, a re-applied manifest): verify, change nothing;
--   * anything partial or different (some roles, missing or altered routines, grants or
--     policies): raise, naming what differs. This migration never repairs drift.
-- Install needs a superuser (it creates roles and runs DDL as them). Verify only reads.
--
-- Differences from install27.sql (statements, routine bodies and grants are otherwise copied
-- byte for byte; see the PR for the list): no current_database() allow-list; the "roles
-- already present" refusal is replaced by the three outcomes above; the 13 CREATE ROLE
-- statements run first, once per cluster; the statements after the first block run through
-- EXECUTE only in install mode; ALTER DEFAULT PRIVILEGES names the lease owner it was already
-- scoped to (FOR ROLE), never the role running migrations; the closing SELECT is a NOTICE.
--
-- R31 (staging, 16 Dec 2026): write_imagery_automation_fields_vegetation and _moisture are
-- created in the form the owner applied on staging (apply_imagery31.sql): LANGUAGE plpgsql,
-- the same UPDATE, then RAISE P0002 'imagery target unavailable' when no row matched. A
-- database that still has their exact install27 body gets the same CREATE OR REPLACE.
--
-- R45 (staging, 16 Dec 2026, after this migration ran there): the R45 install made
-- sahool_r27_owner_devices own r39_register_device and r39_ingest (EXECUTE for
-- sahool_r39_device_call), made sahool_r27_owner_imagery own confirm_imagery_tracking
-- (EXECUTE for sahool_r27_call_platform), and granted sahool_r39_plan_owner EXECUTE on
-- write_actuator_command_outbox_enqueue and write_iot_command_dispatch_dispatch. v310 installs
-- the same five items. Verify accepts each one absent (v310 has not run yet) or exactly in that
-- form, and nothing else; install is unchanged. See ADR-0041.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='60s';
SET LOCAL search_path=pg_catalog,public,pg_temp;

DO $v307_state$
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
    present integer;
    footprint bigint;
    role_mode text;
    db_mode text;
BEGIN
    IF NOT pg_try_advisory_xact_lock(21213311) THEN
        RAISE EXCEPTION 'v307: another R27 installation holds advisory lock 21213311 in database %',
            current_database();
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE left(rolname,11)='sahool_r27_' AND rolname <> ALL (r27_roles)) THEN
        RAISE EXCEPTION 'v307: unexpected sahool_r27_ roles in this cluster: %',
            (SELECT string_agg(rolname, ', ' ORDER BY rolname) FROM pg_roles
              WHERE left(rolname,11)='sahool_r27_' AND rolname <> ALL (r27_roles));
    END IF;
    SELECT count(*) INTO present FROM pg_roles WHERE rolname = ANY (r27_roles);
    IF present NOT IN (0, 13) THEN
        RAISE EXCEPTION 'v307: % of the 13 R27 roles exist in this cluster (missing: %); a partial installation is not repaired',
            present,
            (SELECT string_agg(r, ', ' ORDER BY r) FROM unnest(r27_roles) r
              WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r));
    END IF;
    -- Anything in THIS database that depends on an R27 role: owned routines, grants, policies,
    -- default privileges. Other databases of the cluster do not count.
    SELECT count(*) INTO footprint FROM pg_shdepend d
     WHERE d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
       AND d.refclassid = 'pg_authid'::regclass
       AND d.refobjid IN (SELECT oid FROM pg_roles WHERE rolname = ANY (r27_roles));
    role_mode := CASE WHEN present = 0 THEN 'create' ELSE 'reuse' END;
    db_mode := CASE WHEN footprint = 0 THEN 'install' ELSE 'verify' END;
    IF db_mode = 'install' AND NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
        RAISE EXCEPTION 'v307: installing R27 in database % needs a superuser (it creates roles and runs DDL as them); % is not one',
            current_database(), current_user;
    END IF;
    PERFORM set_config('sahool_v307.role_mode', role_mode, true);
    PERFORM set_config('sahool_v307.db_mode', db_mode, true);
    RAISE NOTICE 'v307: R27 roles=% database %=%', role_mode, current_database(), db_mode;
END
$v307_state$;

-- The 13 roles, in the order and with the attributes install27.sql created them.
DO $v307_roles$
BEGIN
    IF current_setting('sahool_v307.role_mode', true) IS DISTINCT FROM 'create' THEN RETURN; END IF;
    CREATE ROLE sahool_r27_owner_platform NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    CREATE ROLE sahool_r27_owner_devices NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    CREATE ROLE sahool_r27_owner_imagery NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    CREATE ROLE sahool_r27_call_auth NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    CREATE ROLE sahool_r27_call_field NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    CREATE ROLE sahool_r27_call_actuator NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    CREATE ROLE sahool_r27_call_platform NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    CREATE ROLE sahool_r27_model_lease_owner NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    CREATE ROLE sahool_r27_model_lease_caller NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    CREATE ROLE sahool_r27_actuator_lease_owner NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    CREATE ROLE sahool_r27_actuator_lease_caller NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    CREATE ROLE sahool_r27_plugin_lease_owner NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    CREATE ROLE sahool_r27_plugin_lease_caller NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
END
$v307_roles$;

DO $install27$
DECLARE
    principals text[] := ARRAY['sahool_r27_owner_platform', 'sahool_r27_owner_devices', 'sahool_r27_owner_imagery', 'sahool_r27_call_auth', 'sahool_r27_call_field', 'sahool_r27_call_actuator', 'sahool_r27_call_platform'];
    owner_names text[] := ARRAY['sahool_r27_owner_platform', 'sahool_r27_owner_devices', 'sahool_r27_owner_imagery'];
    fresh boolean := current_setting('sahool_v307.db_mode', true) IS NOT DISTINCT FROM 'install';
    admin_name text := current_user;
    principal text;
    item record;
    rel regclass;
    seq text;
    privilege text;
    wanted boolean;
    fn regprocedure;
BEGIN
    IF NOT fresh THEN RETURN; END IF;  -- v307: this database already has R27; verified below
    PERFORM set_config('search_path','pg_catalog,public,pg_temp',true);
    PERFORM set_config('lock_timeout','5s',true);
    IF NOT pg_try_advisory_xact_lock(21213311) THEN
        RAISE EXCEPTION 'concurrent ownership migration';
    END IF;
    FOREACH principal IN ARRAY principals LOOP
        IF fresh THEN
            EXECUTE format('GRANT USAGE ON SCHEMA public TO %I',principal);
        END IF;
        IF NOT EXISTS (
            SELECT FROM pg_roles r WHERE rolname=principal
            AND NOT (rolsuper OR rolcanlogin OR rolinherit OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication)
            AND has_schema_privilege(oid,'public','USAGE')
            AND NOT has_schema_privilege(oid,'public','CREATE')
            AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid OR (roleid=r.oid AND principal NOT LIKE 'sahool\_r27\_call\_%'))
            AND NOT EXISTS (SELECT FROM pg_default_acl WHERE defaclrole=r.oid)
        ) THEN RAISE EXCEPTION 'role drift or partial installation: %',principal; END IF;
    END LOOP;

    FOR item IN SELECT * FROM (VALUES ('sahool_r27_owner_platform','public.users','SELECT,INSERT,UPDATE'),('sahool_r27_owner_platform','public.mfa_recovery_codes','SELECT,INSERT,UPDATE,DELETE'),('sahool_r27_owner_platform','public.mfa_audit_events','INSERT'),('sahool_r27_owner_platform','public.invitations','SELECT,INSERT,UPDATE'),('sahool_r27_owner_platform','public.automation_rules','SELECT,UPDATE'),('sahool_r27_owner_devices','public.device_telemetry','INSERT'),('sahool_r27_owner_devices','public.iot_devices','SELECT,INSERT,UPDATE'),('sahool_r27_owner_devices','public.actuator_command_outbox','INSERT'),('sahool_r27_owner_devices','public.iot_command_dispatch','SELECT,INSERT,UPDATE'),('sahool_r27_owner_imagery','public.field_state_snapshots','SELECT,INSERT,UPDATE'),('sahool_r27_owner_imagery','public.imagery_automation_fields','SELECT,INSERT,UPDATE')) AS t(own,relation,rights) LOOP
        rel := item.relation::regclass;
        IF NOT EXISTS (SELECT FROM pg_class WHERE oid=rel AND relkind IN ('r','p')
                       AND relrowsecurity AND relforcerowsecurity) THEN
            RAISE EXCEPTION 'forced RLS required on %',rel;
        END IF;
        IF fresh THEN
            EXECUTE format('GRANT %s ON TABLE %s TO %I',item.rights,rel,item.own);
        END IF;
        FOREACH principal IN ARRAY principals LOOP
            FOREACH privilege IN ARRAY ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER'] LOOP
                wanted := principal=item.own AND privilege=ANY(string_to_array(item.rights,','));
                IF has_table_privilege(principal::name,rel,privilege) <> wanted
                   OR has_table_privilege(principal::name,rel,privilege || ' WITH GRANT OPTION')
                   OR (CASE WHEN privilege IN ('SELECT','INSERT','UPDATE','REFERENCES')
                       THEN (has_any_column_privilege(principal::name,rel,privilege) AND NOT wanted)
                       ELSE false END)
                THEN RAISE EXCEPTION 'table ACL drift: % % %',principal,rel,privilege; END IF;
            END LOOP;
        END LOOP;
        FOR seq IN SELECT pg_get_serial_sequence(item.relation,attname) FROM pg_attribute
                   WHERE attrelid=rel AND attnum>0 AND NOT attisdropped LOOP
            IF seq IS NOT NULL AND 'INSERT'=ANY(string_to_array(item.rights,',')) THEN
                IF fresh THEN EXECUTE format('GRANT USAGE ON SEQUENCE %s TO %I',seq,item.own); END IF;
                IF NOT has_sequence_privilege(item.own::name,seq,'USAGE') THEN
                    RAISE EXCEPTION 'sequence drift: %',seq;
                END IF;
            END IF;
        END LOOP;
    END LOOP;

    IF fresh THEN
        FOREACH principal IN ARRAY owner_names LOOP
            EXECUTE format('GRANT CREATE ON SCHEMA public TO %I',principal);
        END LOOP;
    END IF;
    FOR item IN SELECT * FROM (VALUES ('sahool_r27_owner_platform','sahool_r27_call_actuator','write_automation_rules_tick_automation','public.write_automation_rules_tick_automation(uuid, uuid)',$ddl$CREATE FUNCTION public.write_automation_rules_tick_automation(uuid, uuid)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE automation_rules
                                SET last_triggered = NOW(),
                                    today_run_count = CASE
                                        WHEN last_reset_date = CURRENT_DATE THEN today_run_count + 1
                                        ELSE 1 END,
                                    last_reset_date = CURRENT_DATE
                                WHERE rule_id = $1 AND tenant_id = $2::uuid;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_seed_admin','public.write_users_seed_admin(varchar)',$ddl$CREATE FUNCTION public.write_users_seed_admin(varchar)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO users (email, password_hash, full_name, role, tenant_id)
            VALUES ('admin@sahool.ye', $1, 'مدير النظام', 'admin', gen_random_uuid())
            ON CONFLICT (email) DO NOTHING;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_mfa_recovery_codes_clear_codes','public.write_mfa_recovery_codes_clear_codes(int4)',$ddl$CREATE FUNCTION public.write_mfa_recovery_codes_clear_codes(int4)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
DELETE FROM mfa_recovery_codes WHERE user_id=$1;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_mfa_recovery_codes_redeem_code','public.write_mfa_recovery_codes_redeem_code(int4, text)',$ddl$CREATE FUNCTION public.write_mfa_recovery_codes_redeem_code(int4, text)
RETURNS TABLE (id int8) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE mfa_recovery_codes SET used_at=NOW() WHERE user_id=$1 AND code_hash=$2 AND used_at IS NULL RETURNING id;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_consume_step','public.write_users_consume_step(int8, int4)',$ddl$CREATE FUNCTION public.write_users_consume_step(int8, int4)
RETURNS text LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
WITH affected AS (
UPDATE users SET mfa_last_totp_step=$1 WHERE id=$2 AND (mfa_last_totp_step IS NULL OR mfa_last_totp_step < $1) RETURNING 1
) SELECT 'UPDATE ' || count(*)::text FROM affected;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_verified','public.write_users_verified(int4)',$ddl$CREATE FUNCTION public.write_users_verified(int4)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE users SET mfa_failed_attempts=0, mfa_locked_until=NULL, mfa_last_verified_at=NOW() WHERE id=$1;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_mfa_audit_events_audit_issue','public.write_mfa_audit_events_audit_issue(int4, int4, uuid, text, text, text, text)',$ddl$CREATE FUNCTION public.write_mfa_audit_events_audit_issue(int4, int4, uuid, text, text, text, text)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO mfa_audit_events (user_id, actor_user_id, tenant_id, event, outcome, ip_hash, request_id) VALUES ($1,$2,$3,$4,$5,$6,$7);
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_mfa_recovery_codes_issue_code','public.write_mfa_recovery_codes_issue_code(int4, uuid, text)',$ddl$CREATE FUNCTION public.write_mfa_recovery_codes_issue_code(int4, uuid, text)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO mfa_recovery_codes (user_id, tenant_id, code_hash) VALUES ($1,$2,$3) ON CONFLICT (user_id, code_hash) DO NOTHING;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_record_failure','public.write_users_record_failure(int4, int4, int4)',$ddl$CREATE FUNCTION public.write_users_record_failure(int4, int4, int4)
RETURNS TABLE (locked bool) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE users SET   mfa_failed_attempts = mfa_failed_attempts + 1,   mfa_locked_until = CASE     WHEN mfa_failed_attempts + 1 >= $2     THEN NOW() + make_interval(mins => $3) ELSE mfa_locked_until END WHERE id = $1 RETURNING (mfa_failed_attempts >= $2 AND mfa_locked_until IS NOT NULL);
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_rotate_secret','public.write_users_rotate_secret(text, int4)',$ddl$CREATE FUNCTION public.write_users_rotate_secret(text, int4)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE users SET mfa_failed_attempts=0, mfa_locked_until=NULL, mfa_last_verified_at=NOW(), encrypted_mfa_secret=$1, mfa_secret=NULL WHERE id=$2;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_confirm_email','public.write_users_confirm_email(int4)',$ddl$CREATE FUNCTION public.write_users_confirm_email(int4)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE users SET verified_email=TRUE, updated_at=NOW() WHERE id=$1;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_invitations_invite','public.write_invitations_invite(text, varchar, uuid, varchar, int4, timestamptz)',$ddl$CREATE FUNCTION public.write_invitations_invite(text, varchar, uuid, varchar, int4, timestamptz)
RETURNS TABLE (id int8, email varchar, role varchar, tenant_id uuid, expires_at timestamptz, created_at timestamptz) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO invitations
                (token, email, tenant_id, role, invited_by, status, expires_at)
            VALUES ($1, $2, $3, $4, $5, 'pending', $6)
            RETURNING id, email, role, tenant_id, expires_at, created_at;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_invitations_accept','public.write_invitations_accept(timestamptz, int8)',$ddl$CREATE FUNCTION public.write_invitations_accept(timestamptz, int8)
RETURNS TABLE (id int8) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE invitations SET status='accepted', accepted_at=$1 WHERE id=$2 AND status='pending' RETURNING id;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_invitations_revoke','public.write_invitations_revoke(int8, uuid)',$ddl$CREATE FUNCTION public.write_invitations_revoke(int8, uuid)
RETURNS TABLE (id int8) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE invitations SET status='revoked'
            WHERE id=$1 AND tenant_id=$2 AND status='pending'
            RETURNING id;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_accept_user','public.write_users_accept_user(varchar, varchar, varchar, varchar, uuid)',$ddl$CREATE FUNCTION public.write_users_accept_user(varchar, varchar, varchar, varchar, uuid)
RETURNS TABLE (id int4, email varchar, role varchar, full_name varchar, tenant_id uuid) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO users (email, password_hash, full_name, role, tenant_id)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id, email, role, full_name, tenant_id;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_enroll','public.write_users_enroll(text, int4, bool, text, text, uuid)',$ddl$CREATE FUNCTION public.write_users_enroll(text, int4, bool, text, text, uuid)
RETURNS TABLE (id int4, password_hash varchar, role varchar, tenant_id uuid, active bool, mfa_enabled bool, encrypted_mfa_secret text) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE users SET encrypted_mfa_secret=$1, mfa_secret=NULL, mfa_enabled=FALSE, updated_at=NOW() WHERE id=$2 AND active=TRUE AND mfa_enabled=FALSE AND (NOT $3::boolean OR (password_hash IS NOT DISTINCT FROM $4 AND role IS NOT DISTINCT FROM $5 AND tenant_id IS NOT DISTINCT FROM $6)) RETURNING id, password_hash, role, tenant_id, active, mfa_enabled, encrypted_mfa_secret;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_disable','public.write_users_disable(int4)',$ddl$CREATE FUNCTION public.write_users_disable(int4)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE users SET mfa_enabled=FALSE, mfa_secret=NULL, encrypted_mfa_secret=NULL, mfa_failed_attempts=0, mfa_locked_until=NULL, updated_at=NOW() WHERE id=$1;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_activate_legacy','public.write_users_activate_legacy(text, int4, text, bool, text, text, uuid)',$ddl$CREATE FUNCTION public.write_users_activate_legacy(text, int4, text, bool, text, text, uuid)
RETURNS text LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
WITH affected AS (
UPDATE users SET mfa_enabled=TRUE, mfa_enabled_at=NOW(), mfa_failed_attempts=0, mfa_locked_until=NULL, encrypted_mfa_secret=$1, mfa_secret=NULL, updated_at=NOW() WHERE id=$2 AND active=TRUE AND mfa_enabled=FALSE AND mfa_secret IS NOT DISTINCT FROM $3 AND (NOT $4::boolean OR (password_hash IS NOT DISTINCT FROM $5 AND role IS NOT DISTINCT FROM $6 AND tenant_id IS NOT DISTINCT FROM $7)) RETURNING 1
) SELECT 'UPDATE ' || count(*)::text FROM affected;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_activate','public.write_users_activate(int4, text, bool, text, text, uuid)',$ddl$CREATE FUNCTION public.write_users_activate(int4, text, bool, text, text, uuid)
RETURNS text LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
WITH affected AS (
UPDATE users SET mfa_enabled=TRUE, mfa_enabled_at=NOW(), mfa_failed_attempts=0, mfa_locked_until=NULL, updated_at=NOW() WHERE id=$1 AND active=TRUE AND mfa_enabled=FALSE AND encrypted_mfa_secret IS NOT DISTINCT FROM $2 AND (NOT $3::boolean OR (password_hash IS NOT DISTINCT FROM $4 AND role IS NOT DISTINCT FROM $5 AND tenant_id IS NOT DISTINCT FROM $6)) RETURNING 1
) SELECT 'UPDATE ' || count(*)::text FROM affected;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_change_password','public.write_users_change_password(varchar, int4)',$ddl$CREATE FUNCTION public.write_users_change_password(varchar, int4)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE users SET password_hash=$1, updated_at=NOW() WHERE id=$2;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_create_owner','public.write_users_create_owner(varchar, varchar, varchar)',$ddl$CREATE FUNCTION public.write_users_create_owner(varchar, varchar, varchar)
RETURNS TABLE (id int4, email varchar, role varchar, full_name varchar, tenant_id uuid) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO users (email, password_hash, full_name, role)
                VALUES ($1, $2, $3, 'owner')
                RETURNING id, email, role, full_name, tenant_id;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_change_role','public.write_users_change_role(varchar, int4, uuid)',$ddl$CREATE FUNCTION public.write_users_change_role(varchar, int4, uuid)
RETURNS TABLE (id int4, email varchar, role varchar) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE users SET role=$1 WHERE id=$2 AND tenant_id=$3::uuid AND role NOT IN ('owner','admin') RETURNING id, email, role;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','write_users_deactivate','public.write_users_deactivate(int4, uuid)',$ddl$CREATE FUNCTION public.write_users_deactivate(int4, uuid)
RETURNS text LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
WITH affected AS (
UPDATE users SET active=FALSE WHERE id=$1 AND tenant_id=$2::uuid AND role NOT IN ('owner','admin') AND active=TRUE RETURNING 1
) SELECT 'UPDATE ' || count(*)::text FROM affected;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_field','lock_reviewer','public.lock_reviewer(uuid, text)',$ddl$CREATE FUNCTION public.lock_reviewer(uuid, text)
RETURNS TABLE(role text, active boolean) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
SELECT u.role::text, u.active FROM public.users u WHERE u.tenant_id=$1 AND u.id::text=$2 FOR SHARE;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','lock_team_member','public.lock_team_member(integer, uuid)',$ddl$CREATE FUNCTION public.lock_team_member(integer, uuid)
RETURNS TABLE(role text, active boolean) LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
SELECT u.role::text, u.active FROM public.users u WHERE u.id=$1 AND u.tenant_id=$2 FOR UPDATE;
$body$;$ddl$),('sahool_r27_owner_platform','sahool_r27_call_auth','lock_invitation','public.lock_invitation(text)',$ddl$CREATE FUNCTION public.lock_invitation(text)
RETURNS SETOF public.invitations LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
SELECT i.* FROM public.invitations i WHERE i.token=$1 FOR UPDATE;
$body$;$ddl$),('sahool_r27_owner_devices','sahool_r27_call_platform','write_actuator_command_outbox_enqueue','public.write_actuator_command_outbox_enqueue(uuid, uuid, uuid, text, text, text, text, jsonb, text)',$ddl$CREATE FUNCTION public.write_actuator_command_outbox_enqueue(uuid, uuid, uuid, text, text, text, text, jsonb, text)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO actuator_command_outbox
                    (tenant_id, field_id, execution_plan_id, command_id, actuator_type, protocol, target_id,
                     command, idempotency_key, status)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,'pending')
                ON CONFLICT (idempotency_key) DO NOTHING;
$body$;$ddl$),('sahool_r27_owner_devices','sahool_r27_call_platform','write_iot_command_dispatch_dispatch','public.write_iot_command_dispatch_dispatch(uuid, uuid, text, text, text, text, text, text, text, bool, text, jsonb, jsonb)',$ddl$CREATE FUNCTION public.write_iot_command_dispatch_dispatch(uuid, uuid, text, text, text, text, text, text, text, bool, text, jsonb, jsonb)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO iot_command_dispatch
                    (tenant_id, field_id, execution_id, dispatch_batch_id, envelope_id, command_id,
                     protocol, target_id, status, physical_effect, reason, adapter_receipt, verification_contract)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13::jsonb)
                ON CONFLICT (tenant_id, envelope_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    physical_effect = EXCLUDED.physical_effect,
                    adapter_receipt = EXCLUDED.adapter_receipt,
                    verification_contract = EXCLUDED.verification_contract;
$body$;$ddl$),('sahool_r27_owner_devices','sahool_r27_call_platform','write_device_telemetry_record_sensor','public.write_device_telemetry_record_sensor(uuid, varchar, varchar, numeric, varchar, timestamptz)',$ddl$CREATE FUNCTION public.write_device_telemetry_record_sensor(uuid, varchar, varchar, numeric, varchar, timestamptz)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO device_telemetry
                (tenant_id, device_id, sensor_type, value, unit, recorded_at)
               VALUES ($1::uuid, $2, $3, $4, $5, $6);
$body$;$ddl$),('sahool_r27_owner_devices','sahool_r27_call_platform','write_iot_devices_register_device','public.write_iot_devices_register_device(varchar, uuid, varchar, varchar, varchar, varchar)',$ddl$CREATE FUNCTION public.write_iot_devices_register_device(varchar, uuid, varchar, varchar, varchar, varchar)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO iot_devices
                    (device_id, tenant_id, name, type, field_id, firmware_version)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6);
$body$;$ddl$),('sahool_r27_owner_devices','sahool_r27_call_platform','write_iot_devices_mark_online','public.write_iot_devices_mark_online(text)',$ddl$CREATE FUNCTION public.write_iot_devices_mark_online(text)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
UPDATE iot_devices SET last_seen_at = NOW(), status = 'online' WHERE device_id = $1;
$body$;$ddl$),('sahool_r27_owner_imagery','sahool_r27_call_platform','write_field_state_snapshots_snapshot','public.write_field_state_snapshots_snapshot(uuid, text, text, jsonb, uuid, timestamptz, int8, int4)',$ddl$CREATE FUNCTION public.write_field_state_snapshots_snapshot(uuid, text, text, jsonb, uuid, timestamptz, int8, int4)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO field_state_snapshots (
                    tenant_id, entity_type, entity_id, state,
                    last_event_id, last_occurred_at, last_seq, total_events
                ) VALUES ($1::uuid, $2, $3, $4::jsonb, $5, $6::timestamptz, $7, $8)
                ON CONFLICT (tenant_id, entity_type, entity_id) DO UPDATE SET
                    state            = EXCLUDED.state,
                    last_event_id    = EXCLUDED.last_event_id,
                    last_occurred_at = EXCLUDED.last_occurred_at,
                    last_seq         = EXCLUDED.last_seq,
                    total_events     = EXCLUDED.total_events,
                    created_at       = NOW();
$body$;$ddl$),('sahool_r27_owner_imagery','sahool_r27_call_platform','write_imagery_automation_fields_track','public.write_imagery_automation_fields_track(varchar, uuid, float8, float8, float8, float8)',$ddl$CREATE FUNCTION public.write_imagery_automation_fields_track(varchar, uuid, float8, float8, float8, float8)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO imagery_automation_fields (field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north) VALUES ($1,$2::uuid,$3,$4,$5,$6) ON CONFLICT (field_id) DO NOTHING;
$body$;$ddl$),('sahool_r27_owner_imagery','sahool_r27_call_platform','write_imagery_automation_fields_refresh','public.write_imagery_automation_fields_refresh(varchar, uuid, float8, float8, float8, float8, varchar, date, varchar, int4, int4)',$ddl$CREATE FUNCTION public.write_imagery_automation_fields_refresh(varchar, uuid, float8, float8, float8, float8, varchar, date, varchar, int4, int4)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
INSERT INTO imagery_automation_fields (field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north,  last_image_id, last_image_date, last_checked_at,  last_indicator_job, new_images_found, check_errors) VALUES ($1,$2::uuid,$3,$4,$5,$6,$7,$8,NOW(),$9,$10,$11) ON CONFLICT (field_id) DO UPDATE SET  tenant_id=COALESCE(EXCLUDED.tenant_id, imagery_automation_fields.tenant_id),  bbox_west=EXCLUDED.bbox_west, bbox_south=EXCLUDED.bbox_south,  bbox_east=EXCLUDED.bbox_east, bbox_north=EXCLUDED.bbox_north,  last_image_id=EXCLUDED.last_image_id,  last_image_date=EXCLUDED.last_image_date,  last_checked_at=NOW(),  last_indicator_job=EXCLUDED.last_indicator_job,  new_images_found=EXCLUDED.new_images_found,  check_errors=EXCLUDED.check_errors;
$body$;$ddl$),('sahool_r27_owner_imagery','sahool_r27_call_platform','write_imagery_automation_fields_vegetation','public.write_imagery_automation_fields_vegetation(text, float8, date)',$ddl$CREATE FUNCTION public.write_imagery_automation_fields_vegetation(text, float8, date)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
BEGIN
UPDATE imagery_automation_fields SET last_ndvi_mean = $2, last_ndvi_date = $3::date WHERE field_id = $1;
IF NOT FOUND THEN RAISE EXCEPTION 'imagery target unavailable' USING ERRCODE='P0002'; END IF;
END;
$body$;$ddl$),('sahool_r27_owner_imagery','sahool_r27_call_platform','write_imagery_automation_fields_moisture','public.write_imagery_automation_fields_moisture(text, float8, date, float8, date)',$ddl$CREATE FUNCTION public.write_imagery_automation_fields_moisture(text, float8, date, float8, date)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
BEGIN
UPDATE imagery_automation_fields SET last_ndmi_mean = COALESCE($2, last_ndmi_mean), last_ndmi_date = COALESCE($3::date, last_ndmi_date), last_msi_mean = COALESCE($4, last_msi_mean), last_msi_date = COALESCE($5::date, last_msi_date) WHERE field_id = $1;
IF NOT FOUND THEN RAISE EXCEPTION 'imagery target unavailable' USING ERRCODE='P0002'; END IF;
END;
$body$;$ddl$)) AS f(own,caller,routine,sig,ddl) LOOP
        IF fresh THEN
            EXECUTE format('SET LOCAL ROLE %I',item.own);
            EXECUTE item.ddl;
            EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC',item.sig);
            EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I',item.sig,item.caller);
            EXECUTE format('SET LOCAL ROLE %I',admin_name);
        END IF;
        fn := to_regprocedure(item.sig);
        IF (SELECT count(*) FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname=item.routine) <> 1
        OR NOT EXISTS (
            SELECT FROM pg_proc p WHERE oid=fn AND proowner=item.own::regrole AND prosecdef
            AND prokind='f' AND prolang=(SELECT oid FROM pg_language WHERE lanname=substring(item.ddl from ' LANGUAGE ([a-z]+) SECURITY DEFINER'))
            AND prosrc=split_part(item.ddl,'$body$',2)
            AND proconfig=ARRAY['search_path=pg_catalog, public, pg_temp']
            AND pronargdefaults=0 AND NOT proisstrict AND NOT proleakproof AND provolatile='v'
            AND cardinality(proacl)=2
            AND has_function_privilege(item.caller::name,fn,'EXECUTE')
            AND NOT EXISTS (SELECT FROM aclexplode(proacl) a WHERE a.grantee NOT IN (proowner,item.caller::regrole)
                            OR a.is_grantable OR a.grantor<>proowner)
        ) THEN RAISE EXCEPTION 'routine drift: %',item.sig; END IF;
    END LOOP;
    FOREACH principal IN ARRAY owner_names LOOP
        IF fresh THEN EXECUTE format('REVOKE CREATE ON SCHEMA public FROM %I',principal); END IF;
        IF has_schema_privilege(principal::name,'public','CREATE') THEN
            RAISE EXCEPTION 'residual schema create: %',principal;
        END IF;
    END LOOP;
    IF (SELECT count(*) FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner
        WHERE r.rolname=ANY(principals)) <> 36 THEN RAISE EXCEPTION 'unexpected owned routines'; END IF;
END
$install27$;

-- install27.sql lines 308-744, unchanged except: no CREATE ROLE (above), and each
-- ALTER DEFAULT PRIVILEGES names its lease owner. Install mode only.
DO $v307_install$
BEGIN
    IF current_setting('sahool_v307.db_mode', true) IS DISTINCT FROM 'install' THEN RETURN; END IF;
    EXECUTE $v307_rest$
GRANT SELECT(idempotency_key) ON public.actuator_command_outbox TO sahool_r27_owner_devices;
-- Run once, inside the caller's transaction. No application role bindings.
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL check_function_bodies = on;
DO $guard$
BEGIN
 IF current_user <> session_user OR EXISTS (
   SELECT FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname ~ '^lease_'
 ) THEN RAISE EXCEPTION 'unexpected installer role or pre-existing lease routines'; END IF;
END $guard$;

LOCK TABLE public.model_promotion_history_runtime IN SHARE ROW EXCLUSIVE MODE;
DO $guard$
DECLARE tenant_expr constant text := $expr$((tenant_id)::text = current_setting('app.tenant_id'::text, true))$expr$;
BEGIN
 IF NOT EXISTS (
   SELECT FROM pg_class t JOIN pg_policies p ON p.tablename=t.relname AND p.schemaname='public'
   WHERE t.oid='public.model_promotion_history_runtime'::regclass AND t.relkind='r'
   AND t.relrowsecurity AND t.relforcerowsecurity AND p.policyname='model_promotion_history_runtime_tenant_policy'
   AND p.roles=ARRAY['public']::name[] AND p.permissive='PERMISSIVE' AND p.cmd='ALL'
   AND p.qual=tenant_expr AND p.with_check=tenant_expr
 ) OR EXISTS (
   SELECT FROM pg_policies WHERE schemaname='public' AND tablename='model_promotion_history_runtime'
   AND policyname<>'model_promotion_history_runtime_tenant_policy' AND 'public'=ANY(roles)
 ) THEN RAISE EXCEPTION 'queue policy drift on model_promotion_history_runtime'; END IF;
END $guard$;

LOCK TABLE public.model_rollback_history_runtime IN SHARE ROW EXCLUSIVE MODE;
DO $guard$
DECLARE tenant_expr constant text := $expr$((tenant_id)::text = current_setting('app.tenant_id'::text, true))$expr$;
BEGIN
 IF NOT EXISTS (
   SELECT FROM pg_class t JOIN pg_policies p ON p.tablename=t.relname AND p.schemaname='public'
   WHERE t.oid='public.model_rollback_history_runtime'::regclass AND t.relkind='r'
   AND t.relrowsecurity AND t.relforcerowsecurity AND p.policyname='model_rollback_history_runtime_tenant_policy'
   AND p.roles=ARRAY['public']::name[] AND p.permissive='PERMISSIVE' AND p.cmd='ALL'
   AND p.qual=tenant_expr AND p.with_check=tenant_expr
 ) OR EXISTS (
   SELECT FROM pg_policies WHERE schemaname='public' AND tablename='model_rollback_history_runtime'
   AND policyname<>'model_rollback_history_runtime_tenant_policy' AND 'public'=ANY(roles)
 ) THEN RAISE EXCEPTION 'queue policy drift on model_rollback_history_runtime'; END IF;
END $guard$;

LOCK TABLE public.iot_command_dispatch IN SHARE ROW EXCLUSIVE MODE;
DO $guard$
DECLARE tenant_expr constant text := $expr$((tenant_id)::text = current_setting('app.tenant_id'::text, true))$expr$;
BEGIN
 IF NOT EXISTS (
   SELECT FROM pg_class t JOIN pg_policies p ON p.tablename=t.relname AND p.schemaname='public'
   WHERE t.oid='public.iot_command_dispatch'::regclass AND t.relkind='r'
   AND t.relrowsecurity AND t.relforcerowsecurity AND p.policyname='iot_command_dispatch_tenant_isolation'
   AND p.roles=ARRAY['public']::name[] AND p.permissive='PERMISSIVE' AND p.cmd='ALL'
   AND p.qual=tenant_expr AND p.with_check=tenant_expr
 ) OR EXISTS (
   SELECT FROM pg_policies WHERE schemaname='public' AND tablename='iot_command_dispatch'
   AND policyname<>'iot_command_dispatch_tenant_isolation' AND 'public'=ANY(roles)
 ) THEN RAISE EXCEPTION 'queue policy drift on iot_command_dispatch'; END IF;
END $guard$;

LOCK TABLE public.marketplace_plugin_execution_runs IN SHARE ROW EXCLUSIVE MODE;
DO $guard$
DECLARE tenant_expr constant text := $expr$((tenant_id)::text = current_setting('app.tenant_id'::text, true))$expr$;
BEGIN
 IF NOT EXISTS (
   SELECT FROM pg_class t JOIN pg_policies p ON p.tablename=t.relname AND p.schemaname='public'
   WHERE t.oid='public.marketplace_plugin_execution_runs'::regclass AND t.relkind='r'
   AND t.relrowsecurity AND t.relforcerowsecurity AND p.policyname='marketplace_plugin_execution_tenant_isolation'
   AND p.roles=ARRAY['public']::name[] AND p.permissive='PERMISSIVE' AND p.cmd='ALL'
   AND p.qual=tenant_expr AND p.with_check=tenant_expr
 ) OR EXISTS (
   SELECT FROM pg_policies WHERE schemaname='public' AND tablename='marketplace_plugin_execution_runs'
   AND policyname<>'marketplace_plugin_execution_tenant_isolation' AND 'public'=ANY(roles)
 ) THEN RAISE EXCEPTION 'queue policy drift on marketplace_plugin_execution_runs'; END IF;
END $guard$;

LOCK TABLE public.marketplace_plugin_runtime_events IN SHARE ROW EXCLUSIVE MODE;
DO $guard$
DECLARE tenant_expr constant text := $expr$((tenant_id)::text = current_setting('app.tenant_id'::text, true))$expr$;
BEGIN
 IF NOT EXISTS (
   SELECT FROM pg_class t JOIN pg_policies p ON p.tablename=t.relname AND p.schemaname='public'
   WHERE t.oid='public.marketplace_plugin_runtime_events'::regclass AND t.relkind='r'
   AND t.relrowsecurity AND t.relforcerowsecurity AND p.policyname='marketplace_plugin_events_tenant_isolation'
   AND p.roles=ARRAY['public']::name[] AND p.permissive='PERMISSIVE' AND p.cmd='ALL'
   AND p.qual=tenant_expr AND p.with_check=tenant_expr
 ) OR EXISTS (
   SELECT FROM pg_policies WHERE schemaname='public' AND tablename='marketplace_plugin_runtime_events'
   AND policyname<>'marketplace_plugin_events_tenant_isolation' AND 'public'=ANY(roles)
 ) THEN RAISE EXCEPTION 'queue policy drift on marketplace_plugin_runtime_events'; END IF;
END $guard$;

GRANT USAGE ON SCHEMA public TO sahool_r27_model_lease_owner, sahool_r27_model_lease_caller;
DO $guard$
BEGIN
 IF EXISTS (
   SELECT FROM pg_roles r CROSS JOIN pg_class t
   WHERE r.rolname IN ('sahool_r27_model_lease_owner', 'sahool_r27_model_lease_caller') AND t.relnamespace='public'::regnamespace
   AND t.relname IN ('model_promotion_history_runtime', 'model_rollback_history_runtime', 'iot_command_dispatch', 'marketplace_plugin_execution_runs', 'marketplace_plugin_runtime_events') AND (
     has_schema_privilege(r.oid,'public','CREATE')
     OR has_table_privilege(r.oid,t.oid,'DELETE,TRUNCATE,TRIGGER')
     OR has_any_column_privilege(r.oid,t.oid,'SELECT,INSERT,UPDATE,REFERENCES')
     OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid OR (roleid=r.oid AND r.rolname NOT LIKE '%\_lease\_caller'))
   )
 ) THEN RAISE EXCEPTION 'ambient privileges on model lease roles'; END IF;
END $guard$;

GRANT SELECT (id, tenant_id, created_at, status, claim_token, lease_until, promotion_id, alias, decision, target_model_id, previous_model_id),
 UPDATE (claim_token, claimed_by, lease_until, status, status_reason) ON public.model_promotion_history_runtime TO sahool_r27_model_lease_owner;
CREATE POLICY sahool_r27_model_lease_owner_read ON public.model_promotion_history_runtime FOR SELECT TO sahool_r27_model_lease_owner USING (true);
CREATE POLICY sahool_r27_model_lease_owner_update ON public.model_promotion_history_runtime FOR UPDATE TO sahool_r27_model_lease_owner USING (true) WITH CHECK (true);

GRANT SELECT (id, tenant_id, created_at, status, claim_token, lease_until, rollback_id, alias, to_model_id),
 UPDATE (claim_token, claimed_by, lease_until, status) ON public.model_rollback_history_runtime TO sahool_r27_model_lease_owner;
CREATE POLICY sahool_r27_model_lease_owner_read ON public.model_rollback_history_runtime FOR SELECT TO sahool_r27_model_lease_owner USING (true);
CREATE POLICY sahool_r27_model_lease_owner_update ON public.model_rollback_history_runtime FOR UPDATE TO sahool_r27_model_lease_owner USING (true) WITH CHECK (true);

GRANT CREATE ON SCHEMA public TO sahool_r27_model_lease_owner;
SET LOCAL ROLE sahool_r27_model_lease_owner;
ALTER DEFAULT PRIVILEGES FOR ROLE sahool_r27_model_lease_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
-- Install as a dedicated non-login queue owner. Only a trusted model worker
-- may execute these operations. The initial poll runs before tenant selection.
CREATE FUNCTION public.lease_claim_promotions(p_seconds integer, p_worker text, p_limit integer)
RETURNS TABLE(id uuid, tenant_id uuid, promotion_id text, alias text, decision text,
              target_model_id text, previous_model_id text, created_at timestamptz, claim_token uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH claimed AS (
        SELECT q.id FROM public.model_promotion_history_runtime q
        WHERE q.status = 'pending' AND q.claim_token IS NULL
          AND p_seconds > 0 AND p_limit > 0 AND p_worker IS NOT NULL
        ORDER BY q.created_at, q.id LIMIT p_limit FOR UPDATE SKIP LOCKED
    )
    UPDATE public.model_promotion_history_runtime t
       SET claim_token = gen_random_uuid(), claimed_by = p_worker,
           lease_until = now() + make_interval(secs => p_seconds)
      FROM claimed WHERE t.id = claimed.id
    RETURNING t.id, t.tenant_id, t.promotion_id, t.alias, t.decision,
              t.target_model_id, t.previous_model_id, t.created_at, t.claim_token;
$$;

CREATE FUNCTION public.lease_claim_rollbacks(p_seconds integer, p_worker text, p_limit integer)
RETURNS TABLE(id uuid, tenant_id uuid, rollback_id text, alias text, to_model_id text, claim_token uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH claimed AS (
        SELECT q.id FROM public.model_rollback_history_runtime q
        WHERE q.status IN ('planned','pending') AND q.claim_token IS NULL
          AND p_seconds > 0 AND p_limit > 0 AND p_worker IS NOT NULL
        ORDER BY q.created_at, q.id LIMIT p_limit FOR UPDATE SKIP LOCKED
    )
    UPDATE public.model_rollback_history_runtime t
       SET claim_token = gen_random_uuid(), claimed_by = p_worker,
           lease_until = now() + make_interval(secs => p_seconds)
      FROM claimed WHERE t.id = claimed.id
    RETURNING t.id, t.tenant_id, t.rollback_id, t.alias, t.to_model_id, t.claim_token;
$$;

CREATE FUNCTION public.lease_reclaim_promotions() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH released AS (
        UPDATE public.model_promotion_history_runtime
        SET claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE claim_token IS NOT NULL AND lease_until < now() RETURNING 1
    ) SELECT count(*) FROM released;
$$;

CREATE FUNCTION public.lease_reclaim_rollbacks() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH released AS (
        UPDATE public.model_rollback_history_runtime
        SET claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE claim_token IS NOT NULL AND lease_until < now() RETURNING 1
    ) SELECT count(*) FROM released;
$$;

CREATE FUNCTION public.lease_finalize_promotion(p_id uuid, p_token uuid, p_status text, p_reason text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH finished AS (
        UPDATE public.model_promotion_history_runtime
        SET status = p_status, status_reason = p_reason,
            claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE id = p_id AND claim_token = p_token AND status = 'pending'
          AND tenant_id::text = current_setting('app.current_tenant', true)
          AND tenant_id::text = current_setting('app.tenant_id', true)
          AND p_status IN ('pending','requested','blocked','skipped')
        RETURNING 1
    ) SELECT EXISTS (SELECT FROM finished);
$$;

CREATE FUNCTION public.lease_finalize_rollback(p_id uuid, p_token uuid, p_status text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH finished AS (
        UPDATE public.model_rollback_history_runtime
        SET status = p_status, claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE id = p_id AND claim_token = p_token AND status IN ('planned','pending')
          AND tenant_id::text = current_setting('app.current_tenant', true)
          AND tenant_id::text = current_setting('app.tenant_id', true)
          AND p_status IN ('queued','blocked')
        RETURNING 1
    ) SELECT EXISTS (SELECT FROM finished);
$$;

REVOKE EXECUTE ON FUNCTION public.lease_claim_promotions, public.lease_claim_rollbacks,
    public.lease_reclaim_promotions, public.lease_reclaim_rollbacks,
    public.lease_finalize_promotion, public.lease_finalize_rollback FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.lease_claim_promotions, public.lease_claim_rollbacks, public.lease_reclaim_promotions, public.lease_reclaim_rollbacks, public.lease_finalize_promotion, public.lease_finalize_rollback TO sahool_r27_model_lease_caller;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_r27_model_lease_owner;
DO $guard$
BEGIN
 IF (SELECT count(*) FROM pg_proc WHERE proowner='sahool_r27_model_lease_owner'::regrole) <> 6
 OR EXISTS (
   SELECT FROM pg_proc p WHERE p.proowner='sahool_r27_model_lease_owner'::regrole AND (
     NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']
     OR NOT has_function_privilege('sahool_r27_model_lease_caller',p.oid,'EXECUTE')
     OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
       WHERE a.grantee NOT IN (p.proowner,'sahool_r27_model_lease_caller'::regrole) OR a.is_grantable)
   )
 ) THEN RAISE EXCEPTION 'routine privilege drift for model'; END IF;
END $guard$;

GRANT USAGE ON SCHEMA public TO sahool_r27_actuator_lease_owner, sahool_r27_actuator_lease_caller;
DO $guard$
BEGIN
 IF EXISTS (
   SELECT FROM pg_roles r CROSS JOIN pg_class t
   WHERE r.rolname IN ('sahool_r27_actuator_lease_owner', 'sahool_r27_actuator_lease_caller') AND t.relnamespace='public'::regnamespace
   AND t.relname IN ('model_promotion_history_runtime', 'model_rollback_history_runtime', 'iot_command_dispatch', 'marketplace_plugin_execution_runs', 'marketplace_plugin_runtime_events') AND (
     has_schema_privilege(r.oid,'public','CREATE')
     OR has_table_privilege(r.oid,t.oid,'DELETE,TRUNCATE,TRIGGER')
     OR has_any_column_privilege(r.oid,t.oid,'SELECT,INSERT,UPDATE,REFERENCES')
     OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid OR (roleid=r.oid AND r.rolname NOT LIKE '%\_lease\_caller'))
   )
 ) THEN RAISE EXCEPTION 'ambient privileges on actuator lease roles'; END IF;
END $guard$;

GRANT SELECT (id, tenant_id, created_at, status, claim_token, lease_until, field_id, command_id, protocol, target_id),
 UPDATE (claim_token, claimed_by, lease_until, status, physical_effect, reason, adapter_receipt, updated_at) ON public.iot_command_dispatch TO sahool_r27_actuator_lease_owner;
CREATE POLICY sahool_r27_actuator_lease_owner_read ON public.iot_command_dispatch FOR SELECT TO sahool_r27_actuator_lease_owner USING (true);
CREATE POLICY sahool_r27_actuator_lease_owner_update ON public.iot_command_dispatch FOR UPDATE TO sahool_r27_actuator_lease_owner USING (true) WITH CHECK (true);

GRANT CREATE ON SCHEMA public TO sahool_r27_actuator_lease_owner;
SET LOCAL ROLE sahool_r27_actuator_lease_owner;
ALTER DEFAULT PRIVILEGES FOR ROLE sahool_r27_actuator_lease_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
-- Only the dedicated actuator worker may poll this queue before tenant selection.
CREATE FUNCTION public.lease_claim_dispatch(p_seconds integer, p_worker text, p_limit integer)
RETURNS TABLE(id uuid, tenant_id uuid, field_id uuid, command_id text, protocol text,
              target_id text, status text, claim_token uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH claimed AS (
        SELECT q.id FROM public.iot_command_dispatch q
        WHERE q.status IN ('pending','planned','queued','simulated','adapter_required')
          AND q.claim_token IS NULL AND p_seconds > 0 AND p_limit > 0 AND p_worker IS NOT NULL
        ORDER BY q.created_at, q.id LIMIT p_limit FOR UPDATE SKIP LOCKED
    )
    UPDATE public.iot_command_dispatch t
       SET claim_token = gen_random_uuid(), claimed_by = p_worker,
           lease_until = now() + make_interval(secs => p_seconds)
      FROM claimed WHERE t.id = claimed.id
    RETURNING t.id, t.tenant_id, t.field_id, t.command_id, t.protocol, t.target_id,
              t.status, t.claim_token;
$$;

CREATE FUNCTION public.lease_reclaim_dispatch() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH released AS (
        UPDATE public.iot_command_dispatch
        SET claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE claim_token IS NOT NULL AND lease_until < now() RETURNING 1
    ) SELECT count(*) FROM released;
$$;

CREATE FUNCTION public.lease_finalize_dispatch(
    p_id uuid, p_token uuid, p_status text, p_effect boolean, p_reason text, p_receipt jsonb
) RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH finished AS (
        UPDATE public.iot_command_dispatch
        SET status = p_status, physical_effect = false, reason = p_reason,
            adapter_receipt = p_receipt, updated_at = now(),
            claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE id = p_id AND claim_token = p_token AND p_effect IS FALSE
          AND status IN ('pending','planned','queued','simulated','adapter_required')
          AND tenant_id::text = current_setting('app.current_tenant', true)
          AND tenant_id::text = current_setting('app.tenant_id', true)
          AND p_status IN ('blocked','adapter_required','waiting_ack')
        RETURNING 1
    ) SELECT EXISTS (SELECT FROM finished);
$$;
REVOKE EXECUTE ON FUNCTION public.lease_claim_dispatch, public.lease_reclaim_dispatch,
    public.lease_finalize_dispatch FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.lease_claim_dispatch, public.lease_reclaim_dispatch, public.lease_finalize_dispatch TO sahool_r27_actuator_lease_caller;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_r27_actuator_lease_owner;
DO $guard$
BEGIN
 IF (SELECT count(*) FROM pg_proc WHERE proowner='sahool_r27_actuator_lease_owner'::regrole) <> 3
 OR EXISTS (
   SELECT FROM pg_proc p WHERE p.proowner='sahool_r27_actuator_lease_owner'::regrole AND (
     NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']
     OR NOT has_function_privilege('sahool_r27_actuator_lease_caller',p.oid,'EXECUTE')
     OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
       WHERE a.grantee NOT IN (p.proowner,'sahool_r27_actuator_lease_caller'::regrole) OR a.is_grantable)
   )
 ) THEN RAISE EXCEPTION 'routine privilege drift for actuator'; END IF;
END $guard$;

GRANT USAGE ON SCHEMA public TO sahool_r27_plugin_lease_owner, sahool_r27_plugin_lease_caller;
DO $guard$
BEGIN
 IF EXISTS (
   SELECT FROM pg_roles r CROSS JOIN pg_class t
   WHERE r.rolname IN ('sahool_r27_plugin_lease_owner', 'sahool_r27_plugin_lease_caller') AND t.relnamespace='public'::regnamespace
   AND t.relname IN ('model_promotion_history_runtime', 'model_rollback_history_runtime', 'iot_command_dispatch', 'marketplace_plugin_execution_runs', 'marketplace_plugin_runtime_events') AND (
     has_schema_privilege(r.oid,'public','CREATE')
     OR has_table_privilege(r.oid,t.oid,'DELETE,TRUNCATE,TRIGGER')
     OR has_any_column_privilege(r.oid,t.oid,'SELECT,INSERT,UPDATE,REFERENCES')
     OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid OR (roleid=r.oid AND r.rolname NOT LIKE '%\_lease\_caller'))
   )
 ) THEN RAISE EXCEPTION 'ambient privileges on plugin lease roles'; END IF;
END $guard$;

GRANT SELECT (id, tenant_id, created_at, status, claim_token, lease_until, execution_id, decision, sandbox_policy),
 UPDATE (claim_token, claimed_by, lease_until, status) ON public.marketplace_plugin_execution_runs TO sahool_r27_plugin_lease_owner;
CREATE POLICY sahool_r27_plugin_lease_owner_read ON public.marketplace_plugin_execution_runs FOR SELECT TO sahool_r27_plugin_lease_owner USING (true);
CREATE POLICY sahool_r27_plugin_lease_owner_update ON public.marketplace_plugin_execution_runs FOR UPDATE TO sahool_r27_plugin_lease_owner USING (true) WITH CHECK (true);

GRANT SELECT (id, tenant_id, created_at, status, claim_token, lease_until, event_id, event_type, payload),
 UPDATE (claim_token, claimed_by, lease_until, status) ON public.marketplace_plugin_runtime_events TO sahool_r27_plugin_lease_owner;
CREATE POLICY sahool_r27_plugin_lease_owner_read ON public.marketplace_plugin_runtime_events FOR SELECT TO sahool_r27_plugin_lease_owner USING (true);
CREATE POLICY sahool_r27_plugin_lease_owner_update ON public.marketplace_plugin_runtime_events FOR UPDATE TO sahool_r27_plugin_lease_owner USING (true) WITH CHECK (true);

GRANT CREATE ON SCHEMA public TO sahool_r27_plugin_lease_owner;
SET LOCAL ROLE sahool_r27_plugin_lease_owner;
ALTER DEFAULT PRIVILEGES FOR ROLE sahool_r27_plugin_lease_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
-- Only the dedicated plugin worker may poll before tenant selection.
CREATE FUNCTION public.lease_claim_runs(p_seconds integer, p_worker text, p_limit integer)
RETURNS TABLE(id uuid, tenant_id uuid, execution_id text, decision text, status text,
              sandbox_policy jsonb, claim_token uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH claimed AS (
        SELECT q.id FROM public.marketplace_plugin_execution_runs q
        WHERE q.status IN ('planned','pending') AND q.claim_token IS NULL
          AND p_seconds > 0 AND p_limit > 0 AND p_worker IS NOT NULL
        ORDER BY q.created_at, q.id LIMIT p_limit FOR UPDATE SKIP LOCKED
    )
    UPDATE public.marketplace_plugin_execution_runs t
       SET claim_token = gen_random_uuid(), claimed_by = p_worker,
           lease_until = now() + make_interval(secs => p_seconds)
      FROM claimed WHERE t.id = claimed.id
    RETURNING t.id, t.tenant_id, t.execution_id, t.decision, t.status, t.sandbox_policy, t.claim_token;
$$;

CREATE FUNCTION public.lease_claim_plugin_events(p_seconds integer, p_worker text, p_limit integer)
RETURNS TABLE(id uuid, tenant_id uuid, event_id text, event_type text, payload jsonb,
              created_at timestamptz, claim_token uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH claimed AS (
        SELECT q.id FROM public.marketplace_plugin_runtime_events q
        WHERE q.status IN ('pending','failed') AND q.claim_token IS NULL
          AND p_seconds > 0 AND p_limit > 0 AND p_worker IS NOT NULL
        ORDER BY q.created_at, q.id LIMIT p_limit FOR UPDATE SKIP LOCKED
    )
    UPDATE public.marketplace_plugin_runtime_events t
       SET claim_token = gen_random_uuid(), claimed_by = p_worker,
           lease_until = now() + make_interval(secs => p_seconds)
      FROM claimed WHERE t.id = claimed.id
    RETURNING t.id, t.tenant_id, t.event_id, t.event_type, t.payload, t.created_at, t.claim_token;
$$;

CREATE FUNCTION public.lease_reclaim_runs() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH released AS (
        UPDATE public.marketplace_plugin_execution_runs
        SET claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE claim_token IS NOT NULL AND lease_until < now() RETURNING 1
    ) SELECT count(*) FROM released;
$$;

CREATE FUNCTION public.lease_reclaim_plugin_events() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH released AS (
        UPDATE public.marketplace_plugin_runtime_events
        SET claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE claim_token IS NOT NULL AND lease_until < now() RETURNING 1
    ) SELECT count(*) FROM released;
$$;

CREATE FUNCTION public.lease_finalize_run(p_id uuid, p_token uuid, p_status text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH finished AS (
        UPDATE public.marketplace_plugin_execution_runs
        SET status = p_status, claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE id = p_id AND claim_token = p_token AND status IN ('planned','pending')
          AND tenant_id::text = current_setting('app.current_tenant', true)
          AND tenant_id::text = current_setting('app.tenant_id', true)
          AND p_status IN ('queued','blocked')
        RETURNING 1
    ) SELECT EXISTS (SELECT FROM finished);
$$;

CREATE FUNCTION public.lease_finalize_plugin_event(p_id uuid, p_token uuid, p_status text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH finished AS (
        UPDATE public.marketplace_plugin_runtime_events
        SET status = p_status, claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE id = p_id AND claim_token = p_token AND status IN ('pending','failed')
          AND tenant_id::text = current_setting('app.current_tenant', true)
          AND tenant_id::text = current_setting('app.tenant_id', true)
          AND p_status IN ('published','failed')
        RETURNING 1
    ) SELECT EXISTS (SELECT FROM finished);
$$;
REVOKE EXECUTE ON FUNCTION public.lease_claim_runs, public.lease_claim_plugin_events,
    public.lease_reclaim_runs, public.lease_reclaim_plugin_events,
    public.lease_finalize_run, public.lease_finalize_plugin_event FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.lease_claim_runs, public.lease_claim_plugin_events, public.lease_reclaim_runs, public.lease_reclaim_plugin_events, public.lease_finalize_run, public.lease_finalize_plugin_event TO sahool_r27_plugin_lease_caller;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_r27_plugin_lease_owner;
DO $guard$
BEGIN
 IF (SELECT count(*) FROM pg_proc WHERE proowner='sahool_r27_plugin_lease_owner'::regrole) <> 6
 OR EXISTS (
   SELECT FROM pg_proc p WHERE p.proowner='sahool_r27_plugin_lease_owner'::regrole AND (
     NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']
     OR NOT has_function_privilege('sahool_r27_plugin_lease_caller',p.oid,'EXECUTE')
     OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
       WHERE a.grantee NOT IN (p.proowner,'sahool_r27_plugin_lease_caller'::regrole) OR a.is_grantable)
   )
 ) THEN RAISE EXCEPTION 'routine privilege drift for plugin'; END IF;
END $guard$;
$v307_rest$;
END
$v307_install$;

-- R31: on 16 Dec 2026 the owner replaced the two imagery writers on staging (apply_imagery31.sql)
-- with the plpgsql form created above. A database that still has the exact install27 body of one
-- of them gets the same CREATE OR REPLACE, run by the superuser applying this migration: the
-- routine keeps its oid, owner, grants and search_path, and the check below must then pass in
-- full or the whole migration rolls back. Any other body is left to that check (and refused).
DO $v307_r31$
DECLARE
    item record;
BEGIN
    IF current_setting('sahool_v307.db_mode', true) IS DISTINCT FROM 'verify' THEN RETURN; END IF;
    FOR item IN SELECT * FROM (VALUES
        ('public.write_imagery_automation_fields_vegetation(text, float8, date)', '7d821e1d2b6efb3c19bee712479f5383', $v307_ddl$CREATE OR REPLACE FUNCTION public.write_imagery_automation_fields_vegetation(text, float8, date)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
BEGIN
UPDATE imagery_automation_fields SET last_ndvi_mean = $2, last_ndvi_date = $3::date WHERE field_id = $1;
IF NOT FOUND THEN RAISE EXCEPTION 'imagery target unavailable' USING ERRCODE='P0002'; END IF;
END;
$body$;$v307_ddl$),
        ('public.write_imagery_automation_fields_moisture(text, float8, date, float8, date)', 'd6aa6a174806c5dba784f5f4035eb979', $v307_ddl$CREATE OR REPLACE FUNCTION public.write_imagery_automation_fields_moisture(text, float8, date, float8, date)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $body$
BEGIN
UPDATE imagery_automation_fields SET last_ndmi_mean = COALESCE($2, last_ndmi_mean), last_ndmi_date = COALESCE($3::date, last_ndmi_date), last_msi_mean = COALESCE($4, last_msi_mean), last_msi_date = COALESCE($5::date, last_msi_date) WHERE field_id = $1;
IF NOT FOUND THEN RAISE EXCEPTION 'imagery target unavailable' USING ERRCODE='P0002'; END IF;
END;
$body$;$v307_ddl$)) AS u(sig, install27_md5, ddl)
    LOOP
        IF EXISTS (SELECT FROM pg_proc p
                    WHERE p.oid = to_regprocedure(item.sig)
                      AND p.proowner = 'sahool_r27_owner_imagery'::regrole AND p.prosecdef AND p.prokind = 'f'
                      AND p.prolang = (SELECT oid FROM pg_language WHERE lanname = 'sql')
                      AND md5(p.prosrc) = item.install27_md5
                      AND p.proconfig = ARRAY['search_path=pg_catalog, public, pg_temp']) THEN
            IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
                RAISE EXCEPTION 'v307: % in database % still has its install27 body; replacing it with the R31 body needs a superuser',
                    item.sig, current_database();
            END IF;
            EXECUTE item.ddl;
            RAISE NOTICE 'v307: % in database % replaced with the R31 body', item.sig, current_database();
        END IF;
    END LOOP;
END
$v307_r31$;

-- Verify, in both modes: this database holds exactly the R27 objects install27.sql leaves, and
-- nothing else depends on an R27 role here. Read-only. Expected routine bodies are pinned by
-- md5(prosrc) as install27.sql creates them.
DO $v307_verify$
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
    problems text[] := '{}';
    detail text;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog,public,pg_temp', true);
    SELECT array_agg(oid) INTO r27_oids FROM pg_roles WHERE rolname = ANY (r27_roles);

    -- Roles: all 13, NOLOGIN NOINHERIT and no other attribute, no membership either way.
    SELECT string_agg(r, ', ' ORDER BY r) INTO detail FROM unnest(r27_roles) r
     WHERE NOT EXISTS (
        SELECT FROM pg_roles g WHERE g.rolname = r
           AND NOT (g.rolsuper OR g.rolinherit OR g.rolcreaterole OR g.rolcreatedb OR g.rolcanlogin
                    OR g.rolreplication OR g.rolbypassrls)
           AND g.rolconnlimit = -1 AND g.rolvaliduntil IS NULL AND g.rolconfig IS NULL);
    IF detail IS NOT NULL THEN problems := problems || ('roles missing or with other attributes: ' || detail); END IF;
    -- Memberships are not owned by this migration. A caller role may have members (the login
    -- identities of its service, granted by the owner after install); no R27 role may be a member
    -- of anything, and an owner role may have no member at all.
    SELECT string_agg(m.roleid::regrole || ' granted to ' || m.member::regrole, ', ') INTO detail
      FROM pg_auth_members m
     WHERE m.member = ANY (r27_oids)
        OR (m.roleid = ANY (r27_oids) AND NOT (m.roleid::regrole::text ~ '^sahool_r27_(call_[a-z]+|[a-z]+_lease_caller)$'));
    IF detail IS NOT NULL THEN problems := problems || ('role memberships: ' || detail); END IF;

    -- Schema: USAGE on public for each role, nothing else, no CREATE from anywhere.
    WITH expected(k) AS (SELECT 'public ' || r || ' USAGE' FROM unnest(r27_roles) r),
         actual(k) AS (
            SELECT n.nspname || ' ' || a.grantee::regrole || ' ' || a.privilege_type
                   || CASE WHEN a.is_grantable THEN ' GRANTABLE' ELSE '' END
              FROM pg_namespace n, aclexplode(n.nspacl) a WHERE a.grantee = ANY (r27_oids))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('schema grants: ' || detail); END IF;
    SELECT string_agg(r, ', ' ORDER BY r) INTO detail FROM unnest(r27_roles) r
     WHERE has_schema_privilege(r, 'public', 'CREATE');
    IF detail IS NOT NULL THEN problems := problems || ('CREATE on schema public: ' || detail); END IF;

    -- Table and sequence grants: the table owners' rights, and USAGE on the serial sequences
    -- of the tables they insert into (the rule install27.sql applies).
    WITH rights(own, relation, privs) AS (VALUES
            ('sahool_r27_owner_platform','public.users','SELECT,INSERT,UPDATE'),
            ('sahool_r27_owner_platform','public.mfa_recovery_codes','SELECT,INSERT,UPDATE,DELETE'),
            ('sahool_r27_owner_platform','public.mfa_audit_events','INSERT'),
            ('sahool_r27_owner_platform','public.invitations','SELECT,INSERT,UPDATE'),
            ('sahool_r27_owner_platform','public.automation_rules','SELECT,UPDATE'),
            ('sahool_r27_owner_devices','public.device_telemetry','INSERT'),
            ('sahool_r27_owner_devices','public.iot_devices','SELECT,INSERT,UPDATE'),
            ('sahool_r27_owner_devices','public.actuator_command_outbox','INSERT'),
            ('sahool_r27_owner_devices','public.iot_command_dispatch','SELECT,INSERT,UPDATE'),
            ('sahool_r27_owner_imagery','public.field_state_snapshots','SELECT,INSERT,UPDATE'),
            ('sahool_r27_owner_imagery','public.imagery_automation_fields','SELECT,INSERT,UPDATE')),
         expected(k) AS (
            SELECT relation::regclass::text || ' ' || own || ' ' || p
              FROM rights, unnest(string_to_array(privs, ',')) p
            UNION ALL
            SELECT pg_get_serial_sequence(relation, a.attname)::regclass::text || ' ' || own || ' USAGE'
              FROM rights JOIN pg_attribute a ON a.attrelid = relation::regclass AND a.attnum > 0
                   AND NOT a.attisdropped
             WHERE 'INSERT' = ANY (string_to_array(privs, ','))
               AND pg_get_serial_sequence(relation, a.attname) IS NOT NULL),
         actual(k) AS (
            SELECT c.oid::regclass::text || ' ' || a.grantee::regrole || ' ' || a.privilege_type
                   || CASE WHEN a.is_grantable THEN ' GRANTABLE' ELSE '' END
              FROM pg_class c, aclexplode(c.relacl) a WHERE a.grantee = ANY (r27_oids))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('table grants: ' || detail); END IF;

    -- Column grants: the lease owners' queue columns and the outbox idempotency key.
    WITH cols(own, relation, priv, names) AS (VALUES
            ('sahool_r27_owner_devices','public.actuator_command_outbox','SELECT','idempotency_key'),
            ('sahool_r27_model_lease_owner','public.model_promotion_history_runtime','SELECT',
             'id,tenant_id,created_at,status,claim_token,lease_until,promotion_id,alias,decision,target_model_id,previous_model_id'),
            ('sahool_r27_model_lease_owner','public.model_promotion_history_runtime','UPDATE',
             'claim_token,claimed_by,lease_until,status,status_reason'),
            ('sahool_r27_model_lease_owner','public.model_rollback_history_runtime','SELECT',
             'id,tenant_id,created_at,status,claim_token,lease_until,rollback_id,alias,to_model_id'),
            ('sahool_r27_model_lease_owner','public.model_rollback_history_runtime','UPDATE',
             'claim_token,claimed_by,lease_until,status'),
            ('sahool_r27_actuator_lease_owner','public.iot_command_dispatch','SELECT',
             'id,tenant_id,created_at,status,claim_token,lease_until,field_id,command_id,protocol,target_id'),
            ('sahool_r27_actuator_lease_owner','public.iot_command_dispatch','UPDATE',
             'claim_token,claimed_by,lease_until,status,physical_effect,reason,adapter_receipt,updated_at'),
            ('sahool_r27_plugin_lease_owner','public.marketplace_plugin_execution_runs','SELECT',
             'id,tenant_id,created_at,status,claim_token,lease_until,execution_id,decision,sandbox_policy'),
            ('sahool_r27_plugin_lease_owner','public.marketplace_plugin_execution_runs','UPDATE',
             'claim_token,claimed_by,lease_until,status'),
            ('sahool_r27_plugin_lease_owner','public.marketplace_plugin_runtime_events','SELECT',
             'id,tenant_id,created_at,status,claim_token,lease_until,event_id,event_type,payload'),
            ('sahool_r27_plugin_lease_owner','public.marketplace_plugin_runtime_events','UPDATE',
             'claim_token,claimed_by,lease_until,status')),
         expected(k) AS (
            SELECT relation::regclass::text || '.' || c || ' ' || own || ' ' || priv
              FROM cols, unnest(string_to_array(names, ',')) c),
         actual(k) AS (
            SELECT t.attrelid::regclass::text || '.' || t.attname || ' ' || a.grantee::regrole || ' '
                   || a.privilege_type || CASE WHEN a.is_grantable THEN ' GRANTABLE' ELSE '' END
              FROM pg_attribute t, aclexplode(t.attacl) a WHERE a.grantee = ANY (r27_oids))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('column grants: ' || detail); END IF;

    -- Routines: exactly these 51, each a volatile non-strict SECURITY DEFINER function with a
    -- pinned search_path, its language and its body (install27.sql's; for the two imagery
    -- writers, the R31 plpgsql body), owned by its owner, executable
    -- by that owner and one caller only (no PUBLIC, no grant option), no overloads.
    WITH v307_routines(sig, own, caller, path, src_md5, lang) AS (VALUES
        ('public.write_automation_rules_tick_automation(uuid,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_actuator', 'pg_catalog, public, pg_temp', '84e74fa34334d65e79a46dce89be7f26', 'sql'),
        ('public.write_users_seed_admin(character varying)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '3c8856c896717a994ea642a9c6a29978', 'sql'),
        ('public.write_mfa_recovery_codes_clear_codes(integer)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '628c8d04eed250343b9d142b26a119ff', 'sql'),
        ('public.write_mfa_recovery_codes_redeem_code(integer,text)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '8d07049683fd139e7ef5c4e6d32ca6e8', 'sql'),
        ('public.write_users_consume_step(bigint,integer)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'c8daf53999f9ad863e2acd9d40dd0247', 'sql'),
        ('public.write_users_verified(integer)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'e3591d61773118bbb33e7e18ef0c15ac', 'sql'),
        ('public.write_mfa_audit_events_audit_issue(integer,integer,uuid,text,text,text,text)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '62a5b7aecbaae13fc68e1216ab2bc734', 'sql'),
        ('public.write_mfa_recovery_codes_issue_code(integer,uuid,text)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'cd2f317ec030d940fdd1fee4b0afef09', 'sql'),
        ('public.write_users_record_failure(integer,integer,integer)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '757df355d33d66cfbf64cd49ade3905a', 'sql'),
        ('public.write_users_rotate_secret(text,integer)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '82129c1c1ae4939f235f209d215bf7cd', 'sql'),
        ('public.write_users_confirm_email(integer)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '934a458f0d1d4606b6826c51ed6be7d3', 'sql'),
        ('public.write_invitations_invite(text,character varying,uuid,character varying,integer,timestamp with time zone)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '3d8bbabc2ee7aca767cc2c9af3e80d73', 'sql'),
        ('public.write_invitations_accept(timestamp with time zone,bigint)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'a77c4c716acf5417cc208a326317a4f8', 'sql'),
        ('public.write_invitations_revoke(bigint,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '451284a982accbd99b38cb1f097fa636', 'sql'),
        ('public.write_users_accept_user(character varying,character varying,character varying,character varying,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'f3b68a584862f9f123eb35a87d4c5582', 'sql'),
        ('public.write_users_enroll(text,integer,boolean,text,text,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '96eec3e012105bc31d536c1c7f8a1f42', 'sql'),
        ('public.write_users_disable(integer)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'b4463b787376685bcbd809dc325ec3b0', 'sql'),
        ('public.write_users_activate_legacy(text,integer,text,boolean,text,text,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '28e1cf68c19fd467211e2e9769d3ba90', 'sql'),
        ('public.write_users_activate(integer,text,boolean,text,text,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'd5ffb7acc9eecefdb2273fe83a353cb8', 'sql'),
        ('public.write_users_change_password(character varying,integer)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '3a4bfddd9fe176c3bda5665951ceff35', 'sql'),
        ('public.write_users_create_owner(character varying,character varying,character varying)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'f8258ef5abb2e6d33439f86b5fe4c27e', 'sql'),
        ('public.write_users_change_role(character varying,integer,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'b0fa85598e26a424122952687fa6630f', 'sql'),
        ('public.write_users_deactivate(integer,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '6c84211f0d832942587011a504d0255a', 'sql'),
        ('public.lock_reviewer(uuid,text)', 'sahool_r27_owner_platform', 'sahool_r27_call_field', 'pg_catalog, public, pg_temp', '40cf0511c18790e82e19baf736e41822', 'sql'),
        ('public.lock_team_member(integer,uuid)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', 'de9ce1af6f8dcdd787591679c1d4f73b', 'sql'),
        ('public.lock_invitation(text)', 'sahool_r27_owner_platform', 'sahool_r27_call_auth', 'pg_catalog, public, pg_temp', '0192a0a877e3d9a664731df9152f1a2f', 'sql'),
        ('public.write_actuator_command_outbox_enqueue(uuid,uuid,uuid,text,text,text,text,jsonb,text)', 'sahool_r27_owner_devices', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '9cde3a79738c214e90ad8a409d7eb485', 'sql'),
        ('public.write_iot_command_dispatch_dispatch(uuid,uuid,text,text,text,text,text,text,text,boolean,text,jsonb,jsonb)', 'sahool_r27_owner_devices', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '48fa467bd2d22f6ca4c2c49c8c02a957', 'sql'),
        ('public.write_device_telemetry_record_sensor(uuid,character varying,character varying,numeric,character varying,timestamp with time zone)', 'sahool_r27_owner_devices', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '4afa80ccbeb24ee69f2f85199b39e0d5', 'sql'),
        ('public.write_iot_devices_register_device(character varying,uuid,character varying,character varying,character varying,character varying)', 'sahool_r27_owner_devices', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '16cdae20ab2ec9370624e930aebc0c63', 'sql'),
        ('public.write_iot_devices_mark_online(text)', 'sahool_r27_owner_devices', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '6332817af9fded2018a58738cc21218e', 'sql'),
        ('public.write_field_state_snapshots_snapshot(uuid,text,text,jsonb,uuid,timestamp with time zone,bigint,integer)', 'sahool_r27_owner_imagery', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '17070dd7deb5790f43d66985162ea110', 'sql'),
        ('public.write_imagery_automation_fields_track(character varying,uuid,double precision,double precision,double precision,double precision)', 'sahool_r27_owner_imagery', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '91e617ac54493057a1aa766627f0e324', 'sql'),
        ('public.write_imagery_automation_fields_refresh(character varying,uuid,double precision,double precision,double precision,double precision,character varying,date,character varying,integer,integer)', 'sahool_r27_owner_imagery', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '960d4a256734a5dc0bed0847c229ee69', 'sql'),
        ('public.write_imagery_automation_fields_vegetation(text,double precision,date)', 'sahool_r27_owner_imagery', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '55e5a15147585b46888795dbc3b49fe7', 'plpgsql'),
        ('public.write_imagery_automation_fields_moisture(text,double precision,date,double precision,date)', 'sahool_r27_owner_imagery', 'sahool_r27_call_platform', 'pg_catalog, public, pg_temp', '98b86044f6110eff9e044ebab25b7c29', 'plpgsql'),
        ('public.lease_claim_promotions(integer,text,integer)', 'sahool_r27_model_lease_owner', 'sahool_r27_model_lease_caller', 'pg_catalog, pg_temp', '57ca4b4c38e93d1393b23dbd588ace73', 'sql'),
        ('public.lease_claim_rollbacks(integer,text,integer)', 'sahool_r27_model_lease_owner', 'sahool_r27_model_lease_caller', 'pg_catalog, pg_temp', '5e9ea58a960248761b41e66b02aab771', 'sql'),
        ('public.lease_reclaim_promotions()', 'sahool_r27_model_lease_owner', 'sahool_r27_model_lease_caller', 'pg_catalog, pg_temp', 'bb033ce4ba68c6cc81a15108cd731527', 'sql'),
        ('public.lease_reclaim_rollbacks()', 'sahool_r27_model_lease_owner', 'sahool_r27_model_lease_caller', 'pg_catalog, pg_temp', 'd2e19bd61a991beb3e89dfd13e37569e', 'sql'),
        ('public.lease_finalize_promotion(uuid,uuid,text,text)', 'sahool_r27_model_lease_owner', 'sahool_r27_model_lease_caller', 'pg_catalog, pg_temp', 'ad53e3d9a0688250216f130cdb4fcf99', 'sql'),
        ('public.lease_finalize_rollback(uuid,uuid,text)', 'sahool_r27_model_lease_owner', 'sahool_r27_model_lease_caller', 'pg_catalog, pg_temp', '8734820b07396576f519923c631452a2', 'sql'),
        ('public.lease_claim_dispatch(integer,text,integer)', 'sahool_r27_actuator_lease_owner', 'sahool_r27_actuator_lease_caller', 'pg_catalog, pg_temp', '871af784b081493e5655583231d1f9fe', 'sql'),
        ('public.lease_reclaim_dispatch()', 'sahool_r27_actuator_lease_owner', 'sahool_r27_actuator_lease_caller', 'pg_catalog, pg_temp', 'd9102778f2d79eafbc5cd9fe9fccf342', 'sql'),
        ('public.lease_finalize_dispatch(uuid,uuid,text,boolean,text,jsonb)', 'sahool_r27_actuator_lease_owner', 'sahool_r27_actuator_lease_caller', 'pg_catalog, pg_temp', 'daf4b6f8e1981df0030fd07cd712f443', 'sql'),
        ('public.lease_claim_runs(integer,text,integer)', 'sahool_r27_plugin_lease_owner', 'sahool_r27_plugin_lease_caller', 'pg_catalog, pg_temp', 'e5f0cb194d235521e8b5c737ad20f2e5', 'sql'),
        ('public.lease_claim_plugin_events(integer,text,integer)', 'sahool_r27_plugin_lease_owner', 'sahool_r27_plugin_lease_caller', 'pg_catalog, pg_temp', '8000ab6d9fee6f51af3f84e276f2de48', 'sql'),
        ('public.lease_reclaim_runs()', 'sahool_r27_plugin_lease_owner', 'sahool_r27_plugin_lease_caller', 'pg_catalog, pg_temp', '9701014e39cd9ce11cb3ed4087d808c8', 'sql'),
        ('public.lease_reclaim_plugin_events()', 'sahool_r27_plugin_lease_owner', 'sahool_r27_plugin_lease_caller', 'pg_catalog, pg_temp', '8770cda94a1a76e23fbcf6f9f13a7918', 'sql'),
        ('public.lease_finalize_run(uuid,uuid,text)', 'sahool_r27_plugin_lease_owner', 'sahool_r27_plugin_lease_caller', 'pg_catalog, pg_temp', 'ecb468e9ec419b09043e9c54e32a60cf', 'sql'),
        ('public.lease_finalize_plugin_event(uuid,uuid,text)', 'sahool_r27_plugin_lease_owner', 'sahool_r27_plugin_lease_caller', 'pg_catalog, pg_temp', 'ae25424fd2ff8024f4853ad1e560f666', 'sql')),
    -- R45 (see the header): three more routines owned by R27 roles, each absent or exactly so.
    r45_routines(sig, own, caller, src_md5) AS (VALUES
        ('public.r39_register_device(uuid,text,text,text,text,text)', 'sahool_r27_owner_devices', 'sahool_r39_device_call', '7115b4320a29afb37fb8749c4c95f2e0'),
        ('public.r39_ingest(uuid,text,text,numeric,text,timestamp with time zone,boolean)', 'sahool_r27_owner_devices', 'sahool_r39_device_call', '7c7d0d68d43bf60d0e0998e953d5d271'),
        ('public.confirm_imagery_tracking(character varying,uuid,double precision,double precision,double precision,double precision)', 'sahool_r27_owner_imagery', 'sahool_r27_call_platform', 'e151800103006e3a4c15b28eb3da34f4'))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        SELECT 'unexpected ' || p.oid::regprocedure::text FROM pg_proc p
         WHERE p.proowner = ANY (r27_oids)
           AND p.oid NOT IN (SELECT to_regprocedure(sig) FROM v307_routines WHERE to_regprocedure(sig) IS NOT NULL)
           AND p.oid NOT IN (SELECT to_regprocedure(sig) FROM r45_routines WHERE to_regprocedure(sig) IS NOT NULL)
        UNION ALL
        SELECT 'differs ' || e.sig FROM r45_routines e JOIN pg_proc p ON p.oid = to_regprocedure(e.sig)
         WHERE NOT (p.proowner = e.own::regrole AND p.prosecdef AND p.prokind = 'f'
                AND p.prolang = (SELECT oid FROM pg_language WHERE lanname = 'plpgsql')
                AND md5(p.prosrc) = e.src_md5
                AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
                AND p.pronargdefaults = 0 AND NOT p.proisstrict AND NOT p.proleakproof AND p.provolatile = 'v'
                AND (SELECT count(*) FROM pg_proc o WHERE o.pronamespace = p.pronamespace AND o.proname = p.proname) = 1
                AND ARRAY(SELECT a.grantee::regrole::text || '/' || a.grantor::regrole::text || '/'
                                 || a.privilege_type || '/' || a.is_grantable
                            FROM aclexplode(p.proacl) a ORDER BY 1)
                    = ARRAY(SELECT x FROM unnest(ARRAY[e.own || '/' || e.own || '/EXECUTE/false',
                                                       e.caller || '/' || e.own || '/EXECUTE/false']) x ORDER BY 1))
        UNION ALL
        SELECT 'missing ' || e.sig FROM v307_routines e WHERE to_regprocedure(e.sig) IS NULL
        UNION ALL
        SELECT 'differs ' || e.sig FROM v307_routines e JOIN pg_proc p ON p.oid = to_regprocedure(e.sig)
         WHERE NOT (p.proowner = e.own::regrole AND p.prosecdef AND p.prokind = 'f'
                AND p.prolang = (SELECT oid FROM pg_language WHERE lanname = e.lang)
                AND md5(p.prosrc) = e.src_md5
                AND p.proconfig = ARRAY['search_path=' || e.path]
                AND p.pronargdefaults = 0 AND NOT p.proisstrict AND NOT p.proleakproof AND p.provolatile = 'v'
                AND (SELECT count(*) FROM pg_proc o WHERE o.pronamespace = p.pronamespace AND o.proname = p.proname) = 1
                AND ARRAY(SELECT a.grantee::regrole::text || '/' || a.grantor::regrole::text || '/'
                                 || a.privilege_type || '/' || a.is_grantable
                            FROM aclexplode(p.proacl) a ORDER BY 1)
                    = ARRAY(SELECT x FROM unnest(ARRAY[e.own || '/' || e.own || '/EXECUTE/false',
                                                       e.caller || '/' || e.own || '/EXECUTE/false']
                                                 -- R45: the two writers r39_plan and r39_record_dispatch call
                                                 || CASE WHEN e.sig IN ('public.write_actuator_command_outbox_enqueue(uuid,uuid,uuid,text,text,text,text,jsonb,text)',
                                                                        'public.write_iot_command_dispatch_dispatch(uuid,uuid,text,text,text,text,text,text,text,boolean,text,jsonb,jsonb)')
                                                              AND EXISTS (SELECT FROM aclexplode(p.proacl) g
                                                                           WHERE g.grantee::regrole::text = 'sahool_r39_plan_owner')
                                                         THEN ARRAY['sahool_r39_plan_owner/' || e.own || '/EXECUTE/false']
                                                         ELSE '{}'::text[] END) x ORDER BY 1))
    ) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('routines: ' || detail); END IF;

    -- Policies: the ten lease-owner policies, and no other policy names an R27 role.
    WITH expected(k) AS (
            SELECT t || ' sahool_r27_' || o || '_lease_owner_' || c || ' '
                   || CASE c WHEN 'read' THEN 'r {sahool_r27_' || o || '_lease_owner} true -'
                             ELSE 'w {sahool_r27_' || o || '_lease_owner} true true' END
              FROM (VALUES ('model_promotion_history_runtime','model'),
                           ('model_rollback_history_runtime','model'),
                           ('iot_command_dispatch','actuator'),
                           ('marketplace_plugin_execution_runs','plugin'),
                           ('marketplace_plugin_runtime_events','plugin')) q(t, o),
                   unnest(ARRAY['read','update']) c),
         actual(k) AS (
            SELECT pol.polrelid::regclass::text || ' ' || pol.polname || ' '
                   || CASE WHEN pol.polpermissive THEN pol.polcmd::text ELSE 'RESTRICTIVE ' || pol.polcmd::text END || ' '
                   || (SELECT '{' || string_agg(r::regrole::text, ',' ORDER BY r::regrole::text) || '}'
                         FROM unnest(pol.polroles) r) || ' '
                   || coalesce(pg_get_expr(pol.polqual, pol.polrelid), '-') || ' '
                   || coalesce(pg_get_expr(pol.polwithcheck, pol.polrelid), '-')
              FROM pg_policy pol WHERE pol.polroles && r27_oids)
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('policies: ' || detail); END IF;

    -- Default privileges: each lease owner's own functions are not executable by PUBLIC.
    -- Nothing else (in particular nothing for the role running this migration).
    WITH expected(k) AS (
            SELECT o || ' 0 f {' || o || '=X/' || o || '}'
              FROM unnest(ARRAY['sahool_r27_model_lease_owner','sahool_r27_actuator_lease_owner',
                                'sahool_r27_plugin_lease_owner']) o),
         actual(k) AS (
            SELECT d.defaclrole::regrole::text || ' ' || d.defaclnamespace::text || ' ' || d.defaclobjtype::text || ' '
                   || d.defaclacl::text
              FROM pg_default_acl d
             WHERE d.defaclrole = ANY (r27_oids)
                OR EXISTS (SELECT FROM aclexplode(d.defaclacl) a WHERE a.grantee = ANY (r27_oids)))
    SELECT string_agg(x, '; ' ORDER BY x) INTO detail FROM (
        (SELECT 'missing ' || k FROM expected EXCEPT SELECT 'missing ' || k FROM actual)
        UNION ALL
        (SELECT 'unexpected ' || k FROM actual EXCEPT SELECT 'unexpected ' || k FROM expected)) d(x);
    IF detail IS NOT NULL THEN problems := problems || ('default privileges: ' || detail); END IF;

    -- Anything else that depends on an R27 role (ownership of another object, a grant on
    -- another kind of object, a shared object) is drift.
    SELECT string_agg(DISTINCT d.classid::regclass::text || ':' || d.deptype::text || ' ' || d.refobjid::regrole::text, ', ')
      INTO detail FROM pg_shdepend d
     WHERE d.refclassid = 'pg_authid'::regclass AND d.refobjid = ANY (r27_oids)
       AND (d.dbid = 0 OR d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database()))
       AND (d.classid, d.deptype) NOT IN (('pg_proc'::regclass, 'o'), ('pg_proc'::regclass, 'a'),
                                          ('pg_class'::regclass, 'a'), ('pg_namespace'::regclass, 'a'),
                                          ('pg_policy'::regclass, 'r'), ('pg_default_acl'::regclass, 'o'));
    IF detail IS NOT NULL THEN problems := problems || ('other dependencies: ' || detail); END IF;

    IF cardinality(problems) > 0 THEN
        RAISE EXCEPTION 'v307: R27 objects in database % are partial or differ from install27.sql with the R31 imagery writers (this migration does not repair them): %',
            current_database(), array_to_string(problems, ' | ')
            USING HINT = 'Compare with migrations/v307_r27_owner_write_functions.sql; restore the expected state or run its .down.sql on a database that should not have R27.';
    END IF;
END
$v307_verify$;
DO $verify$
BEGIN
 IF (SELECT count(*) FROM pg_roles WHERE left(rolname,11)='sahool_r27_' AND NOT (rolsuper OR rolcanlogin OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication OR has_schema_privilege(oid,'public','CREATE')))<>13 THEN RAISE EXCEPTION 'role mismatch'; END IF;
 IF (SELECT count(*) FROM pg_proc p JOIN pg_roles r ON p.proowner=r.oid WHERE left(r.rolname,11)='sahool_r27_' AND p.pronamespace='public'::regnamespace AND p.prosecdef
     -- R45's three (see the header), checked exactly in the block above
     AND p.oid NOT IN (SELECT to_regprocedure(s) FROM unnest(ARRAY['public.r39_register_device(uuid,text,text,text,text,text)','public.r39_ingest(uuid,text,text,numeric,text,timestamp with time zone,boolean)','public.confirm_imagery_tracking(character varying,uuid,double precision,double precision,double precision,double precision)']) s WHERE to_regprocedure(s) IS NOT NULL))<>51 THEN RAISE EXCEPTION 'routine mismatch'; END IF;
 IF EXISTS(SELECT FROM pg_proc p JOIN pg_roles r ON p.proowner=r.oid CROSS JOIN pg_roles x WHERE left(r.rolname,11)='sahool_r27_' AND NOT x.rolsuper AND left(x.rolname,11)<>'sahool_r27_' AND has_function_privilege(x.oid,p.oid,'EXECUTE') AND NOT EXISTS (SELECT FROM aclexplode(p.proacl) c WHERE c.grantee<>p.proowner AND pg_has_role(x.oid,c.grantee,'MEMBER'))) THEN RAISE EXCEPTION 'unexpected consumer'; END IF;
END $verify$;
DO $v307_done$
BEGIN
    RAISE NOTICE 'v307: R27_checked % routines=% owners=%', current_database(),
        (SELECT count(*) FROM pg_proc p JOIN pg_roles r ON p.proowner=r.oid WHERE left(r.rolname,11)='sahool_r27_'),
        (SELECT count(DISTINCT proowner) FROM pg_proc p JOIN pg_roles r ON p.proowner=r.oid WHERE left(r.rolname,11)='sahool_r27_');
END
$v307_done$;
COMMIT;
