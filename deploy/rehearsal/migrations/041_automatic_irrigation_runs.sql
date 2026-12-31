-- ADR-0060 (S5): a sealed automatic irrigation is one run of several openings.
--
-- 005 allowed one execution request per dispatch authorization, so a sealed run could never ask
-- for its second opening. run_opening numbers the openings of one run; NULL is every request until
-- now, and a CLOSE. The unique key becomes (tenant, authorization, opening): a request can still
-- be accepted once only. The service names no index in its ON CONFLICT, so the version before
-- this one runs with it too.
--
-- Additive for the data: no row is rewritten.
ALTER TABLE decision_execution_requests
  ADD COLUMN IF NOT EXISTS run_opening integer
    CONSTRAINT ck_execution_request_run_opening CHECK (run_opening > 0);
COMMENT ON COLUMN decision_execution_requests.run_opening IS
  'Which opening of a sealed automatic run this asks for, from 1 (ADR-0060); NULL: not one';
CREATE UNIQUE INDEX IF NOT EXISTS uq_execution_request_tenant_auth_opening
  ON decision_execution_requests (tenant_id, dispatch_authorization_id, COALESCE(run_opening, 0));
DROP INDEX IF EXISTS uq_execution_request_tenant_auth;

CREATE OR REPLACE FUNCTION decision_execution_requests_opening_immutable()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.run_opening IS DISTINCT FROM OLD.run_opening THEN
    RAISE EXCEPTION 'decision_execution_requests run_opening is immutable';
  END IF;
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS trg_decision_execution_requests_opening_immutable
  ON decision_execution_requests;
CREATE TRIGGER trg_decision_execution_requests_opening_immutable
  BEFORE UPDATE ON decision_execution_requests
  FOR EACH ROW EXECUTE FUNCTION decision_execution_requests_opening_immutable();

-- One row per started run. It is live until it is ended, once; an ended run never opens again.
CREATE TABLE IF NOT EXISTS decision_automatic_irrigation_runs (
  tenant_id uuid NOT NULL,
  dispatch_authorization_id text NOT NULL,
  execution_plan_id text NOT NULL,
  decision_id text NOT NULL,
  field_id text NOT NULL CHECK (length(btrim(field_id)) > 0),
  actuator_device_id text NOT NULL CHECK (length(btrim(actuator_device_id)) > 0),
  opening_count integer NOT NULL CHECK (opening_count > 0),
  opening_duration_sec integer NOT NULL CHECK (opening_duration_sec > 0),
  soak_sec integer NOT NULL CHECK (soak_sec >= 0),
  started_by text NOT NULL CHECK (length(btrim(started_by)) > 0),
  started_at timestamptz NOT NULL DEFAULT now(),
  ended_at timestamptz,
  end_reason text CHECK (length(btrim(end_reason)) > 0),
  ended_by text CHECK (length(btrim(ended_by)) > 0),
  PRIMARY KEY (tenant_id, dispatch_authorization_id),
  CONSTRAINT ck_automatic_run_ended_whole CHECK (
    (ended_at IS NULL) = (end_reason IS NULL) AND (ended_at IS NULL) = (ended_by IS NULL))
);
-- One live run per field, and per valve controller.
CREATE UNIQUE INDEX IF NOT EXISTS uq_automatic_run_live_field
  ON decision_automatic_irrigation_runs (tenant_id, field_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_automatic_run_live_actuator
  ON decision_automatic_irrigation_runs (tenant_id, actuator_device_id) WHERE ended_at IS NULL;

CREATE OR REPLACE FUNCTION decision_automatic_irrigation_runs_end_once()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'decision_automatic_irrigation_runs is append-preserving';
  END IF;
  IF OLD.ended_at IS NOT NULL
     OR (to_jsonb(NEW) - ARRAY['ended_at', 'end_reason', 'ended_by'])
        IS DISTINCT FROM (to_jsonb(OLD) - ARRAY['ended_at', 'end_reason', 'ended_by']) THEN
    RAISE EXCEPTION 'an automatic irrigation run is ended once and is otherwise immutable';
  END IF;
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS trg_decision_automatic_irrigation_runs_end_once
  ON decision_automatic_irrigation_runs;
CREATE TRIGGER trg_decision_automatic_irrigation_runs_end_once
  BEFORE UPDATE OR DELETE ON decision_automatic_irrigation_runs
  FOR EACH ROW EXECUTE FUNCTION decision_automatic_irrigation_runs_end_once();

ALTER TABLE decision_automatic_irrigation_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE decision_automatic_irrigation_runs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS decision_automatic_irrigation_runs_tenant_isolation
  ON decision_automatic_irrigation_runs;
CREATE POLICY decision_automatic_irrigation_runs_tenant_isolation
  ON decision_automatic_irrigation_runs
  FOR ALL
  USING (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid)
  WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid);

-- Existing deployments grant their runtime role access before later migrations run (as in 038):
-- whoever may write execution requests may start and end a run; nobody gets DELETE.
DO $$
DECLARE grant_row record;
BEGIN
    FOR grant_row IN
        SELECT roles.rolname AS grantee, acl.privilege_type
        FROM pg_class AS parent
        CROSS JOIN LATERAL aclexplode(parent.relacl) AS acl
        JOIN pg_roles AS roles ON roles.oid = acl.grantee
        WHERE parent.oid = 'decision_execution_requests'::regclass
          AND acl.grantee <> parent.relowner
          AND acl.privilege_type IN ('SELECT', 'INSERT', 'UPDATE')
    LOOP
        EXECUTE format('GRANT %s ON decision_automatic_irrigation_runs TO %I',
                       grant_row.privilege_type, grant_row.grantee);
    END LOOP;
END $$;
