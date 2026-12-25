-- Counts what the restricted application role sees. Prints table names and numbers only.
DO $$
DECLARE r record; t text; seen bigint; total bigint; n_tab int := 0; n_ten int; checks int := 0; role_ok boolean;
BEGIN
  SELECT NOT (rolsuper OR rolbypassrls) INTO role_ok FROM pg_roles WHERE rolname = '%ROLE%';
  IF role_ok IS NOT TRUE THEN RAISE EXCEPTION 'sahool_app is missing or not restricted'; END IF;
  CREATE TEMP TABLE iso_out(line text); CREATE TEMP TABLE iso_t(tenant text, n bigint);
  FOR r IN SELECT c.oid::regclass::text AS tab, c.relname FROM pg_class c
      JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped
      WHERE c.relkind = 'r' AND c.relnamespace = 'public'::regnamespace
        AND has_table_privilege('%ROLE%', c.oid, 'SELECT') ORDER BY 1 LOOP
    n_tab := n_tab + 1;
    TRUNCATE iso_t;
    EXECUTE format('INSERT INTO iso_t SELECT tenant_id::text, count(*) FROM %s WHERE tenant_id IS NOT NULL GROUP BY 1', r.tab);
    PERFORM set_config(g, '', true) FROM unnest(ARRAY['app.current_tenant','app.current_tenant_id','app.tenant_id']) g;
    BEGIN
      SET LOCAL ROLE %ROLE%;
      EXECUTE format('SELECT count(*) FROM %s WHERE tenant_id IS NOT NULL', r.tab) INTO seen;
    EXCEPTION WHEN OTHERS THEN seen := 0;  -- refused is not a leak
    END;
    RESET ROLE; checks := checks + 1;
    IF seen > 0 THEN INSERT INTO iso_out VALUES (format('leak no-tenant %s', r.relname)); END IF;
    FOR t, total IN SELECT tenant, n FROM iso_t ORDER BY n DESC, tenant LIMIT 5 LOOP
      PERFORM set_config(g, t, true) FROM unnest(ARRAY['app.current_tenant','app.current_tenant_id','app.tenant_id']) g;
      SET LOCAL ROLE %ROLE%;
      EXECUTE format('SELECT count(*) FROM %s WHERE tenant_id::text <> $1', r.tab) INTO seen USING t;
      IF seen > 0 THEN RESET ROLE; INSERT INTO iso_out VALUES (format('leak other-tenant %s', r.relname)); SET LOCAL ROLE %ROLE%; END IF;
      EXECUTE format('SELECT count(*) FROM %s WHERE tenant_id::text = $1', r.tab) INTO seen USING t;
      RESET ROLE; checks := checks + 1;
      IF seen <> total THEN INSERT INTO iso_out VALUES (format('hidden own-rows %s', r.relname)); END IF;
    END LOOP;
  END LOOP;
  -- tables that reach their tenant through another table (event_outbox and the like): nothing is
  -- visible without a tenant, and every table the role can read is under forced row security
  FOR r IN SELECT c.oid::regclass::text AS tab, c.relname, c.relrowsecurity AND c.relforcerowsecurity AS rls,
        EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped) AS has_tenant
      FROM pg_class c WHERE c.relkind IN ('r', 'p') AND c.relnamespace = 'public'::regnamespace
        AND has_table_privilege('%ROLE%', c.oid, 'SELECT') ORDER BY 1 LOOP
    IF NOT r.rls THEN INSERT INTO iso_out VALUES (format('open no-row-security %s', r.relname)); CONTINUE; END IF;
    CONTINUE WHEN r.has_tenant;
    PERFORM set_config(g, '', true) FROM unnest(ARRAY['app.current_tenant','app.current_tenant_id','app.tenant_id']) g;
    BEGIN
      SET LOCAL ROLE %ROLE%;
      EXECUTE format('SELECT count(*) FROM %s', r.tab) INTO seen;
    EXCEPTION WHEN OTHERS THEN seen := 0;
    END;
    RESET ROLE; checks := checks + 1; n_tab := n_tab + 1;
    IF seen > 0 THEN INSERT INTO iso_out VALUES (format('leak no-tenant-indirect %s', r.relname)); END IF;
  END LOOP;
  INSERT INTO iso_out VALUES (format('fact tables read as the restricted role %s, checks %s', n_tab, checks));
END $$;
SELECT DISTINCT line FROM iso_out;
