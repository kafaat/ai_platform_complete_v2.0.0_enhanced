-- 032 moved replay identity to (tenant_id, idempotency_key), but a fresh
-- decision DB retained the NOT NULL from 001. The platform already permits
-- standalone field observations. Never manufacture a recommendation to fit.
ALTER TABLE recommendation_outcomes ALTER COLUMN recommendation_id DROP NOT NULL;

-- 001 also creates this table on an empty service database. There the
-- platform tenant policies are absent. Leave existing policies and their
-- enforcement unchanged, including any deliberately closed table.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_class c
        WHERE c.oid = 'recommendation_outcomes'::regclass
          AND NOT c.relrowsecurity AND NOT c.relforcerowsecurity
          AND NOT EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid)
    ) THEN
        ALTER TABLE recommendation_outcomes ENABLE ROW LEVEL SECURITY;
        ALTER TABLE recommendation_outcomes FORCE ROW LEVEL SECURITY;
        CREATE POLICY recommendation_outcomes_tenant_isolation
          ON recommendation_outcomes FOR ALL
          USING (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid)
          WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid);
    END IF;
END $$;
