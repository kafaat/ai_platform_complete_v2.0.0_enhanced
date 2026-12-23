-- DW-03 (owner decision: option A): one writer per audit table.
-- audit_log (owner sahool-platform) had a second writer, the auth service (logins, logouts,
-- password and MFA events). auth now appends to its own table, auth_audit_log, with the same
-- columns, the same tenant RLS (v87/v237 as applied), FORCE ROW LEVEL SECURITY and the same
-- append-only trigger. History is not moved: rows auth wrote before this migration stay in
-- audit_log, unchanged. audit_log_all is the read view over both tables for reports; it adds
-- the source table and writes nothing. The platform's denial reads (core/tenant_audit.py) keep
-- reading audit_log: only the platform writes denials.
BEGIN;

CREATE TABLE IF NOT EXISTS auth_audit_log (
    id          BIGSERIAL PRIMARY KEY,
    action      VARCHAR(50) NOT NULL,
    user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    ip_address  INET,
    details     TEXT,
    created_at  TIMESTAMPTZ DEFAULT now(),
    tenant_id   UUID
);

CREATE INDEX IF NOT EXISTS idx_auth_audit_user    ON auth_audit_log (user_id);
CREATE INDEX IF NOT EXISTS idx_auth_audit_action  ON auth_audit_log (action);
CREATE INDEX IF NOT EXISTS idx_auth_audit_created ON auth_audit_log (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_auth_audit_tenant  ON auth_audit_log (tenant_id);

ALTER TABLE auth_audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE auth_audit_log FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS auth_audit_log_policy ON auth_audit_log;
CREATE POLICY auth_audit_log_policy ON auth_audit_log
    USING (
        (tenant_id)::text = current_setting('app.current_tenant', true)
        OR (user_id)::text = NULLIF(current_setting('app.current_user_id', true), '')
        OR current_setting('app.current_role', true) = 'admin'
    )
    WITH CHECK (tenant_id IS NULL OR (tenant_id)::text = sahool_effective_tenant_id());

DROP TRIGGER IF EXISTS trg_append_only_auth_audit_log ON auth_audit_log;
CREATE TRIGGER trg_append_only_auth_audit_log
    BEFORE DELETE OR UPDATE ON auth_audit_log
    FOR EACH ROW EXECUTE FUNCTION sahool_block_mutation();

-- Read-only union for reports. security_invoker: the caller's RLS applies to both tables.
CREATE OR REPLACE VIEW audit_log_all WITH (security_invoker = true) AS
    SELECT 'audit_log'::text AS source, id, action, user_id, ip_address, details, created_at,
           tenant_id
      FROM audit_log
    UNION ALL
    SELECT 'auth_audit_log'::text AS source, id, action, user_id, ip_address, details,
           created_at, tenant_id
      FROM auth_audit_log;

COMMENT ON TABLE auth_audit_log IS
    'Append-only authentication audit (login, logout, password, MFA). Single writer: auth (DW-03).';
COMMENT ON VIEW audit_log_all IS
    'Read view over audit_log (platform) and auth_audit_log (auth); writes nothing.';

COMMIT;
