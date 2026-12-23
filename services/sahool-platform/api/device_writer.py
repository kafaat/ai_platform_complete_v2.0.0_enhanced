"""Owner operations use a dedicated connection for the entire command."""

import os
from contextlib import asynccontextmanager
from uuid import UUID

from api.platform_runtime import tenant_connection


@asynccontextmanager
async def device_connection(user):
    mode = os.getenv("SAHOOL_DEVICE_OWNER_WRITES", "0")
    if mode == "0":
        async with tenant_connection(user) as conn:
            yield conn, False
        return
    url = os.getenv("R39_DEVICE_DATABASE_URL", "")
    if mode != "1" or not url.startswith(("postgresql://", "postgres://")):
        raise RuntimeError("Invalid device writer configuration")
    import asyncpg

    tenant = UUID(str(user.tenant_id))
    if not tenant.int:
        raise ValueError("Invalid tenant")
    conn = await asyncpg.connect(url, timeout=5, command_timeout=12)
    try:
        async with conn.transaction():
            await conn.execute("SET LOCAL search_path=pg_catalog,public,pg_temp")
            valid = await conn.fetchval("""
             SELECT current_database()='sahool' AND current_user=session_user
             AND current_user='sahool_r39_devices'
             AND NOT(rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
             AND (SELECT count(*)=1 AND bool_and(roleid='sahool_r39_device_call'::regrole AND NOT admin_option)
                  FROM pg_auth_members WHERE member=session_user::regrole)
             AND (SELECT count(*)=3 AND bool_and(relrowsecurity AND relforcerowsecurity AND
                  (oid='public.commands'::regclass OR
                   (NOT has_any_column_privilege(oid,'INSERT,UPDATE') AND NOT has_table_privilege(oid,'DELETE,TRUNCATE,TRIGGER'))))
                  FROM pg_class WHERE oid IN ('public.iot_devices'::regclass,'public.device_telemetry'::regclass,'public.commands'::regclass))
             AND (SELECT count(*)=2 AND bool_and(prosecdef AND proowner='sahool_r27_owner_devices'::regrole
                   AND proconfig IS NOT DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']
                   AND NOT EXISTS (SELECT FROM aclexplode(coalesce(proacl,acldefault('f',proowner))) acl
                                   WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE')
                   AND has_function_privilege(oid,'EXECUTE'))
                  FROM pg_proc WHERE oid IN ('public.r39_register_device(uuid,text,text,text,text,text)'::regprocedure,
                         'public.r39_ingest(uuid,text,text,numeric,text,timestamptz,boolean)'::regprocedure))
             AND pg_has_role(current_user,'sahool_r39_device_call','USAGE')
             AND NOT has_schema_privilege('public','CREATE')
             AND NOT has_table_privilege('public.commands','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
             AND has_table_privilege('public.commands','SELECT')
             AND NOT has_any_column_privilege('public.commands','REFERENCES')
             AND (SELECT array_agg(attname::text ORDER BY attname)
                  FILTER (WHERE has_column_privilege(attrelid,attnum,'INSERT'))
                  =ARRAY['actor_id','command_id','command_type','payload','source','status','tenant_id']
                  AND array_agg(attname::text ORDER BY attname)
                  FILTER (WHERE has_column_privilege(attrelid,attnum,'UPDATE'))
                  =ARRAY['error','result','status']
                  FROM pg_attribute WHERE attrelid='public.commands'::regclass
                  AND attnum>0 AND NOT attisdropped)
             AND EXISTS (SELECT FROM pg_policies
                  WHERE schemaname='public' AND tablename='commands' AND policyname='device_command_scope'
                  AND roles=ARRAY['sahool_r39_device_call']::name[]
                  AND cmd='ALL' AND permissive='RESTRICTIVE' AND qual=with_check
                  AND qual IN (
                    $p$((command_type = 'device.create'::text) AND ((tenant_id)::text = current_setting('app.current_tenant'::text, true)))$p$,
                    $p$(((command_type)::text = 'device.create'::text) AND ((tenant_id)::text = current_setting('app.current_tenant'::text, true)))$p$))
             AND (SELECT count(*)=2 AND bool_and(NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication))
                  FROM pg_roles WHERE rolname IN ('sahool_r39_device_call','sahool_r27_owner_devices') AND NOT rolcanlogin)
             FROM pg_roles WHERE rolname=current_user""")
            if not valid:
                raise RuntimeError("Unexpected device writer privileges")
            await conn.execute(
                "SELECT set_config('app.current_tenant',$1,true),set_config('app.tenant_id',$1,true)",
                str(tenant),
            )
            yield conn, True
    finally:
        await conn.close()
