-- ADR-0064: the farm may set how old advice may be when it is acted on. The platform asks it when
-- an execution is requested; the device adapter claims the request later. The request keeps the end
-- of that time, and the claim refuses after it. NULL: the farm set no limit, or the request stops
-- something, or it is older than this column.
--
-- Additive: no row is rewritten, and the version of the service before this one runs with it.
ALTER TABLE decision_execution_requests ADD COLUMN IF NOT EXISTS advice_valid_until timestamptz;
COMMENT ON COLUMN decision_execution_requests.advice_valid_until IS
  'Until when the farm lets the advice behind this request be acted on (ADR-0064); NULL: no limit';

CREATE OR REPLACE FUNCTION decision_execution_requests_advice_end_immutable()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.advice_valid_until IS DISTINCT FROM OLD.advice_valid_until THEN
    RAISE EXCEPTION 'decision_execution_requests advice_valid_until is immutable';
  END IF;
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS trg_decision_execution_requests_advice_end_immutable
  ON decision_execution_requests;
CREATE TRIGGER trg_decision_execution_requests_advice_end_immutable
  BEFORE UPDATE ON decision_execution_requests
  FOR EACH ROW EXECUTE FUNCTION decision_execution_requests_advice_end_immutable();
