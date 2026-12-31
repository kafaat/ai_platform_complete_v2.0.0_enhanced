-- v317 (F180-N04, owner decision 2026-12-23 option 1; ADR-0052):
-- professional specialties as an attribute separate from the role, append-only and audited.
--
-- One row per grant or revoke; a user's current specialties are the latest event per
-- (tenant, user, specialty) that is a grant and has not expired. Nothing is updated or deleted:
-- the table is its own audit trail (who granted what to whom, when, why, until when).
--
-- user_id and actor_user_id are the JWT ``sub`` (the auth service's users.id as text), as in
-- farm_access_grants (v287, owner decision C), never the platform database's users.id.
--
-- Who writes: sahool-platform only (api/routers/rbac.py grant_specialty / revoke_specialty),
-- inside tenant_connection, as the tenant owner. Enforced here, not only in Python:
--   * tenant isolation both ways (no tenant context: no row read or written);
--   * INSERT only when the session's role GUC is 'owner' (identity roles owner and admin
--     normalise to it) and actor_user_id is the session's own user id (no forged actor);
--   * nobody grants a specialty to themself (actor_user_id <> user_id);
--   * UPDATE, DELETE and TRUNCATE are refused by trigger for every role, the owner included.
-- A session reads its own events; only an owner context reads the tenant's other users' events.
--
-- Reading this table never changes visibility of any other table. Nothing reads it unless
-- SAHOOL_SPECIALTY_ENFORCE is on (default off), so applying it changes no behaviour.
BEGIN;
SET LOCAL lock_timeout = '15s';

CREATE TABLE IF NOT EXISTS user_specialty_events (
    event_seq BIGSERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL,
    user_id TEXT NOT NULL CHECK (btrim(user_id) <> ''),
    specialty TEXT NOT NULL
        CHECK (specialty IN ('water_quality', 'soil', 'irrigation', 'pesticides', 'energy')),
    action TEXT NOT NULL CHECK (action IN ('grant', 'revoke')),
    actor_user_id TEXT NOT NULL CHECK (btrim(actor_user_id) <> ''),
    reason TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 10 AND 2000),
    expires_at TIMESTAMPTZ,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT user_specialty_no_self_grant CHECK (btrim(actor_user_id) <> btrim(user_id)),
    CONSTRAINT user_specialty_revoke_has_no_expiry CHECK (action = 'grant' OR expires_at IS NULL)
);
COMMENT ON TABLE user_specialty_events IS
    'F180-N04: append-only specialty grants/revokes keyed by the JWT sub; owner-written, audited';
COMMENT ON COLUMN user_specialty_events.user_id IS
    'JWT sub = the auth service users.id as text (owner decision C), never the platform users.id';
CREATE INDEX IF NOT EXISTS idx_user_specialty_events_current
    ON user_specialty_events (tenant_id, user_id, specialty, event_seq DESC);

ALTER TABLE user_specialty_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_specialty_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS user_specialty_tenant ON user_specialty_events;
CREATE POLICY user_specialty_tenant ON user_specialty_events
    USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))
    WITH CHECK (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''));
DROP POLICY IF EXISTS user_specialty_read ON user_specialty_events;
CREATE POLICY user_specialty_read ON user_specialty_events AS RESTRICTIVE FOR SELECT
    USING (user_id = current_setting('app.current_user_id', true)
           OR current_setting('app.current_role', true) = 'owner');
DROP POLICY IF EXISTS user_specialty_owner_insert ON user_specialty_events;
CREATE POLICY user_specialty_owner_insert ON user_specialty_events AS RESTRICTIVE FOR INSERT
    WITH CHECK (current_setting('app.current_role', true) = 'owner'
                AND actor_user_id = current_setting('app.current_user_id', true));

CREATE OR REPLACE FUNCTION user_specialty_events_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
  RAISE EXCEPTION 'user_specialty_events is append-only (% refused)', TG_OP
    USING ERRCODE = '55000';
END
$$;
DROP TRIGGER IF EXISTS user_specialty_events_no_change ON user_specialty_events;
CREATE TRIGGER user_specialty_events_no_change BEFORE UPDATE OR DELETE ON user_specialty_events
    FOR EACH ROW EXECUTE FUNCTION user_specialty_events_immutable();
DROP TRIGGER IF EXISTS user_specialty_events_no_truncate ON user_specialty_events;
CREATE TRIGGER user_specialty_events_no_truncate BEFORE TRUNCATE ON user_specialty_events
    FOR EACH STATEMENT EXECUTE FUNCTION user_specialty_events_immutable();

-- Default privileges hand UPDATE/DELETE/TRUNCATE on new tables to the application and jobs
-- roles; take them back (the triggers refuse them anyway). INSERT and SELECT stay: the platform
-- writes through RLS as the owner context and reads its own grants.
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT DISTINCT a.grantee::regrole::text AS grantee
    FROM pg_class c, aclexplode(c.relacl) a
    WHERE c.oid = 'public.user_specialty_events'::regclass
      AND a.privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE')
      AND a.grantee <> 0 AND a.grantee <> c.relowner
      AND NOT COALESCE((SELECT x.rolsuper FROM pg_roles x WHERE x.oid = a.grantee), false)
  LOOP
    EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON public.user_specialty_events FROM %s',
                   r.grantee);
  END LOOP;
END $$;

COMMIT;
