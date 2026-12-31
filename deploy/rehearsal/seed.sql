-- One row for each of two tenants in every new table, then read as the restricted role. Triggers and
-- foreign keys are off and value checks dropped inside this transaction only: the question here is
-- the row policy, for reading and for writing. Everything is rolled back.
BEGIN;
SET LOCAL session_replication_role = replica;
CREATE TEMP TABLE seed_out(line text) ON COMMIT DROP;
DO $$
DECLARE tab text; c record; cols text; vals text; t uuid; tenants uuid[] := ARRAY[gen_random_uuid(), gen_random_uuid()];
  own bigint; other bigint; none bigint; moved bigint; verdict text; gucs text[] := ARRAY['app.current_tenant', 'app.current_tenant_id', 'app.tenant_id'];
BEGIN
  PERFORM set_config('app.current_role', 'owner', true);  -- the widest reader inside a tenant
  FOREACH tab IN ARRAY ARRAY['auth_audit_log', 'field_task_event_outbox', 'user_specialty_events', 'corrective_findings',
      'corrective_finding_events', 'farm_assets', 'farm_asset_revisions', 'asset_as_built_versions',
      'season_learning_refresh_requests', 'season_learning_event_aliases', 'harvest_outcome_links',
      'drone_quality_events', 'field_measurement_events', 'extension_events', 'nursery_events', 'decision_automatic_irrigation_runs'] LOOP
    FOR c IN SELECT conname FROM pg_constraint WHERE conrelid = ('public.' || tab)::regclass AND contype = 'c' LOOP
      EXECUTE format('ALTER TABLE public.%I DROP CONSTRAINT %I', tab, c.conname);
    END LOOP;
    FOREACH t IN ARRAY tenants LOOP
      SELECT string_agg(quote_ident(a.attname), ', ' ORDER BY a.attnum), string_agg(
          CASE WHEN a.attname = 'tenant_id' THEN quote_literal(t)
               WHEN y.typcategory = 'A' THEN '''{}'''
               WHEN y.typname IN ('text', 'varchar', 'bpchar') THEN
                 format('left(md5(random()::text) || md5(random()::text), %s)', CASE WHEN a.atttypmod > 4 THEN a.atttypmod - 4 ELSE 64 END)
               WHEN y.typname = 'uuid' THEN 'gen_random_uuid()'
               WHEN y.typname IN ('int2', 'int4', 'int8', 'numeric', 'float8') THEN '(1 + random() * 30000)::int'
               WHEN y.typname IN ('timestamptz', 'timestamp', 'date') THEN 'now()'
               WHEN y.typname = 'jsonb' THEN '''{}''' WHEN y.typname = 'bool' THEN 'true' WHEN y.typname = 'inet' THEN '''127.0.0.1'''
          END, ', ' ORDER BY a.attnum) INTO cols, vals
        FROM pg_attribute a JOIN pg_type y ON y.oid = a.atttypid
       WHERE a.attrelid = ('public.' || tab)::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' AND a.attidentity = ''
         AND (a.attname = 'tenant_id' OR (a.attnotnull AND NOT a.atthasdef));
      EXECUTE format('INSERT INTO public.%I (%s) VALUES (%s)', tab, cols, vals);
    END LOOP;
    EXECUTE 'GRANT SELECT ON public.' || quote_ident(tab) || ' TO %ROLE%';  -- the migrator grants it afterwards; rolled back here
    verdict := 'apart';
    FOREACH t IN ARRAY tenants LOOP
      PERFORM set_config(g, t::text, true) FROM unnest(gucs) g;
      BEGIN
        SET LOCAL ROLE %ROLE%;
        EXECUTE format('SELECT count(*) FILTER (WHERE tenant_id::text = $1), count(*) FILTER (WHERE tenant_id::text <> $1) FROM public.%I', tab) INTO own, other USING t::text;
        IF other > 0 THEN verdict := 'LEAK'; ELSIF own <> 1 AND verdict = 'apart' THEN verdict := 'HIDDEN'; END IF;
      EXCEPTION WHEN insufficient_privilege THEN verdict := 'refused';
      END;
      RESET ROLE;
    END LOOP;
    PERFORM set_config(g, '', true) FROM unnest(gucs) g;
    BEGIN
      SET LOCAL ROLE %ROLE%;
      EXECUTE format('SELECT count(*) FROM public.%I', tab) INTO none;
      IF none > 0 THEN verdict := 'LEAK'; END IF;
    EXCEPTION WHEN insufficient_privilege OR invalid_text_representation THEN NULL;
    END;
    RESET ROLE;
    -- writing: with every right given, the role may not store a row of the other tenant nor move its own to it
    EXECUTE 'GRANT SELECT, INSERT, UPDATE ON public.' || quote_ident(tab) || ' TO %ROLE%';
    PERFORM set_config(g, tenants[1]::text, true) FROM unnest(gucs) g;
    BEGIN
      SET LOCAL ROLE %ROLE%;
      EXECUTE format('INSERT INTO public.%I (%s) VALUES (%s)', tab, cols, vals);  -- cols and vals are of tenants[2]
      verdict := 'LEAK-WRITE';
    EXCEPTION WHEN insufficient_privilege THEN NULL;  -- 42501 is the row policy's refusal here
      WHEN OTHERS THEN verdict := 'UNKNOWN-' || SQLSTATE;
    END;
    RESET ROLE;
    BEGIN
      SET LOCAL ROLE %ROLE%;
      EXECUTE format('UPDATE public.%I SET tenant_id = $1', tab) USING tenants[2];
      GET DIAGNOSTICS moved = ROW_COUNT;
      IF moved > 0 THEN verdict := 'LEAK-MOVE'; END IF;
    EXCEPTION WHEN insufficient_privilege THEN NULL;
      WHEN OTHERS THEN verdict := 'UNKNOWN-' || SQLSTATE;
    END;
    RESET ROLE;
    INSERT INTO seed_out VALUES (format('seeded %s %s', verdict, tab));
  END LOOP;
END $$;
SELECT line FROM seed_out;
ROLLBACK;
