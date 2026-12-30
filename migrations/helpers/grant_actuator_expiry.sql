-- Opt-in ONLY, for the restricted history API. No dispatch or acknowledgement privilege.
-- Run after writer_cutover on the intended DB as migration owner, in one transaction.
DO $expiry$
DECLARE
    reader constant name := 'sahool_actuator_api';
    log_table constant regclass := 'public.device_commands_log'::regclass;
    allowed constant text[] := ARRAY['delivery_state','delivery_reason','expired_at'];
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_roles r
        WHERE r.rolname = reader AND r.rolcanlogin
          AND NOT (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication)
          AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m WHERE m.member = r.oid)
    ) OR has_schema_privilege(reader, 'public', 'CREATE') THEN
        RAISE EXCEPTION 'Missing or unsafe actuator history login';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_class WHERE oid = log_table AND relrowsecurity AND relforcerowsecurity
          AND relowner <> reader::regrole
    ) OR NOT has_table_privilege(reader,log_table,'SELECT') THEN
        RAISE EXCEPTION 'History reader requires forced tenant RLS and SELECT';
    END IF;
    -- A reader must never acquire a blanket grant, including on the embedded owner tables.
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_attribute a ON c.oid=a.attrelid
        WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p')
          AND a.attnum>0 AND NOT a.attisdropped
          AND (c.oid <> log_table OR a.attname <> ALL(allowed))
          AND has_column_privilege(reader, c.oid, a.attnum, 'UPDATE')
    ) OR has_table_privilege(reader,log_table,'INSERT,DELETE,TRUNCATE') THEN
        RAISE EXCEPTION 'Unexpected direct writes on actuator history login';
    END IF;
    GRANT UPDATE (delivery_state, delivery_reason, expired_at)
        ON public.device_commands_log TO sahool_actuator_api;
END
$expiry$;
