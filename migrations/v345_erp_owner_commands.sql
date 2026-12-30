-- v345. ERP intake for the existing service-authenticated ecosystem API.
-- Global app declarations are immutable by app key. Tenant installs cannot
-- grant permissions that only exist in the submitted copy of a manifest.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,pg_temp;
DO $install$
BEGIN
    PERFORM pg_advisory_xact_lock(345, 1);
    IF to_regrole('sahool_r27_call_platform') IS NULL THEN
        RAISE EXCEPTION 'v345 requires v307 platform caller';
    END IF;
    IF to_regrole('sahool_erp_intake_owner') IS NULL THEN
        CREATE ROLE sahool_erp_intake_owner NOLOGIN NOINHERIT NOSUPERUSER
            NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='sahool_erp_intake_owner'
                AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole
                     OR rolcreatedb OR rolreplication OR rolinherit))
       OR EXISTS (SELECT FROM pg_auth_members
                  WHERE 'sahool_erp_intake_owner'::regrole IN (roleid,member))
       OR has_schema_privilege('sahool_erp_intake_owner','public','CREATE') THEN
        RAISE EXCEPTION 'unexpected privileges on marketplace owner';
    END IF;
    IF EXISTS (SELECT FROM pg_proc WHERE proname='erp_marketplace_command'
               AND pronamespace='public'::regnamespace
               AND (proowner <> 'sahool_erp_intake_owner'::regrole
                   OR oid IS DISTINCT FROM to_regprocedure('public.erp_marketplace_command(uuid,text,jsonb)'))) THEN
        RAISE EXCEPTION 'unexpected marketplace routine owner or overload';
    END IF;
END $install$;

GRANT USAGE,CREATE ON SCHEMA public TO sahool_erp_intake_owner;
GRANT SELECT,INSERT ON public.marketplace_apps,public.marketplace_installations,
    public.usage_metering_records,public.webhook_subscriptions TO sahool_erp_intake_owner;
GRANT UPDATE(granted_permissions,status,quota,installed_by)
    ON public.marketplace_installations TO sahool_erp_intake_owner;
GRANT UPDATE(events,active) ON public.webhook_subscriptions TO sahool_erp_intake_owner;

SET LOCAL ROLE sahool_erp_intake_owner;
CREATE OR REPLACE FUNCTION public.erp_marketplace_command(t uuid, kind text, p jsonb)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $body$
DECLARE
    app public.marketplace_apps%ROWTYPE;
    receipt uuid;
    m jsonb;
BEGIN
    IF t IS NULL OR current_setting('role') IS DISTINCT FROM 'sahool_r27_call_platform'
        OR t::text IS DISTINCT FROM current_setting('app.current_tenant',true)
        OR t::text IS DISTINCT FROM current_setting('app.tenant_id',true)
        OR jsonb_typeof(p) IS DISTINCT FROM 'object'
        OR (p ? 'tenant_id' AND p->>'tenant_id' IS DISTINCT FROM t::text)
        OR NOT row_security_active('public.marketplace_installations'::regclass)
        OR NOT row_security_active('public.webhook_subscriptions'::regclass)
        OR NOT row_security_active('public.usage_metering_records'::regclass) THEN
        RAISE EXCEPTION 'marketplace command scope mismatch' USING ERRCODE='42501';
    END IF;
    IF kind IN ('usage','install') THEN
        SELECT * INTO app FROM public.marketplace_apps WHERE app_key=p->>'app_id';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'unknown application' USING ERRCODE='P0002';
        END IF;
    END IF;
    IF kind='app' THEN
        m:=p->'manifest';
        IF jsonb_typeof(m) IS DISTINCT FROM 'object' OR NULLIF(btrim(p->>'app_id'),'') IS NULL
           OR p->>'status' NOT IN ('approved','review') THEN
            RAISE EXCEPTION 'invalid registration' USING ERRCODE='22023';
        END IF;
        INSERT INTO public.marketplace_apps
           (app_key,name,version,author,category,manifest,status,risk_level,review_findings)
        VALUES (p->>'app_id',m->>'name',m->>'version',m->>'author',p->>'category',m,
             p->>'status',p->>'risk_level',p->'review_findings')
        ON CONFLICT (app_key) DO NOTHING RETURNING id INTO receipt;
        IF receipt IS NULL THEN
            SELECT id INTO receipt FROM public.marketplace_apps
              WHERE app_key=p->>'app_id' AND manifest=m AND category=p->>'category'
                AND status=p->>'status' AND risk_level=p->>'risk_level' AND review_findings=p->'review_findings';
        END IF;
    ELSIF kind='install' THEN
        IF app.status<>'approved' OR jsonb_typeof(p->'granted_permissions') IS DISTINCT FROM 'array'
            OR ((app.manifest->'permissions') @> (p->'granted_permissions')) IS NOT TRUE
            OR p->>'status' IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'permissions exceed approved application' USING ERRCODE='42501';
        END IF;
        INSERT INTO public.marketplace_installations
          (tenant_id,app_id,granted_permissions,status,installed_by,quota)
        VALUES (t,app.id,p->'granted_permissions','active',(p->>'installed_by')::uuid,p->'quota')
        ON CONFLICT (tenant_id,app_id) DO UPDATE SET
          granted_permissions=EXCLUDED.granted_permissions,status=EXCLUDED.status,
          installed_by=EXCLUDED.installed_by,quota=EXCLUDED.quota
        RETURNING id INTO receipt;
    ELSIF kind='webhook' THEN
        IF NULLIF(btrim(p->>'secret_ref'),'') IS NULL OR jsonb_typeof(p->'events') IS DISTINCT FROM 'array' THEN
            RAISE EXCEPTION 'invalid webhook reference' USING ERRCODE='22023';
        END IF;
        INSERT INTO public.webhook_subscriptions AS wh (tenant_id,url,events,secret_ref,active)
        VALUES (t,p->>'url',p->'events',p->>'secret_ref',(p->>'active')::boolean)
        ON CONFLICT (tenant_id,url) DO UPDATE SET events=EXCLUDED.events,active=EXCLUDED.active
          WHERE wh.secret_ref=EXCLUDED.secret_ref
        RETURNING id INTO receipt;
    ELSIF kind='usage' THEN
        IF NULLIF(btrim(p->>'idempotency_key'),'') IS NULL OR NULLIF(btrim(p->>'meter'),'') IS NULL
           OR jsonb_typeof(p->'quantity') IS DISTINCT FROM 'number' OR (p->>'quantity')::numeric<0 THEN
            RAISE EXCEPTION 'invalid usage' USING ERRCODE='22023';
        END IF;
        INSERT INTO public.usage_metering_records(tenant_id,app_id,meter,quantity,idempotency_key,metadata)
        VALUES (t,app.id,p->>'meter',(p->>'quantity')::numeric,p->>'idempotency_key',p->'metadata')
        ON CONFLICT (tenant_id,app_id,idempotency_key) DO NOTHING RETURNING id INTO receipt;
        IF receipt IS NULL THEN
            SELECT id INTO receipt FROM public.usage_metering_records
              WHERE tenant_id=t AND app_id=app.id AND idempotency_key=p->>'idempotency_key'
                AND quantity=(p->>'quantity')::numeric AND meter=p->>'meter' AND metadata=p->'metadata';
        END IF;
    ELSE
        RAISE EXCEPTION 'unknown marketplace action' USING ERRCODE='22023';
    END IF;
    IF receipt IS NULL THEN
        RAISE EXCEPTION 'marketplace identity conflict' USING ERRCODE='23505';
    END IF;
    RETURN receipt;
END
$body$;
REVOKE ALL ON FUNCTION public.erp_marketplace_command(uuid,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.erp_marketplace_command(uuid,text,jsonb) TO sahool_r27_call_platform;
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM sahool_erp_intake_owner;
DO $verify$
BEGIN
    IF EXISTS (
        SELECT FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
         WHERE p.oid='public.erp_marketplace_command(uuid,text,jsonb)'::regprocedure
           AND (a.grantee NOT IN ('sahool_erp_intake_owner'::regrole,
                                  'sahool_r27_call_platform'::regrole) OR a.is_grantable)
    ) THEN
        RAISE EXCEPTION 'unexpected marketplace command grant';
    END IF;
END $verify$;
COMMIT;
