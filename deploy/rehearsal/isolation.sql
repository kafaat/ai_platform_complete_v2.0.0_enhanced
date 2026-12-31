-- Counts what the restricted application role sees. Prints table names and numbers only.
DO $$
DECLARE r record; t text; seen bigint; total bigint; n_tab int := 0; done int := 0; refused int := 0;
  gucs text[] := ARRAY['app.current_tenant', 'app.current_tenant_id', 'app.tenant_id'];
BEGIN
  PERFORM set_config('app.current_role', 'owner', true);  -- the widest reader inside a tenant
  CREATE TEMP TABLE iso_out(line text); CREATE TEMP TABLE iso_t(tenant text, n bigint);
  FOR r IN SELECT c.oid::regclass::text AS tab, c.relname, c.relrowsecurity AND c.relforcerowsecurity AS rls,
        EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped) AS has_tenant
      FROM pg_class c WHERE c.relkind IN ('r', 'p') AND c.relnamespace = 'public'::regnamespace
        AND has_table_privilege('%ROLE%', c.oid, 'SELECT') ORDER BY 1 LOOP
    n_tab := n_tab + 1;
    IF NOT r.rls THEN INSERT INTO iso_out VALUES (format('open no-row-security %s', r.relname)); END IF;
    -- without a tenant: nothing, but for tables without row security, which are listed above
    PERFORM set_config(g, '', true) FROM unnest(gucs) g;
    BEGIN
      SET LOCAL ROLE %ROLE%;
      EXECUTE format('SELECT count(*) FROM %s %s', r.tab, CASE WHEN r.has_tenant THEN 'WHERE tenant_id IS NOT NULL' ELSE '' END) INTO seen;
      done := done + 1;
    EXCEPTION WHEN OTHERS THEN seen := 0; refused := refused + 1;
      INSERT INTO iso_out VALUES (format('refused no-tenant %s %s', r.relname, SQLSTATE));
    END;
    RESET ROLE;
    IF seen > 0 AND r.rls THEN INSERT INTO iso_out VALUES (format('leak no-tenant %s', r.relname)); END IF;
    CONTINUE WHEN NOT r.has_tenant;
    TRUNCATE iso_t;
    EXECUTE format('INSERT INTO iso_t SELECT tenant_id::text, count(*) FROM %s WHERE tenant_id IS NOT NULL GROUP BY 1', r.tab);
    FOR t, total IN SELECT tenant, n FROM iso_t ORDER BY n DESC, tenant LIMIT 5 LOOP
      PERFORM set_config(g, t, true) FROM unnest(gucs) g;
      BEGIN
        SET LOCAL ROLE %ROLE%;
        EXECUTE format('SELECT count(*) FROM %s WHERE tenant_id::text <> $1', r.tab) INTO seen USING t;
        RESET ROLE;
        IF seen > 0 THEN INSERT INTO iso_out VALUES (format('leak other-tenant %s', r.relname)); END IF;
        SET LOCAL ROLE %ROLE%;
        EXECUTE format('SELECT count(*) FROM %s WHERE tenant_id::text = $1', r.tab) INTO seen USING t;
        RESET ROLE; done := done + 1;
        IF seen <> total THEN INSERT INTO iso_out VALUES (format('hidden own-rows %s', r.relname)); END IF;
      EXCEPTION WHEN OTHERS THEN refused := refused + 1;
        INSERT INTO iso_out VALUES (format('refused own-tenant %s %s', r.relname, SQLSTATE));
      END;
      RESET ROLE;
    END LOOP;
  END LOOP;
  INSERT INTO iso_out VALUES ('fact tables read: ' || n_tab), ('fact reads completed: ' || done), ('fact reads refused: ' || refused);
END $$;
SELECT DISTINCT line FROM iso_out;
