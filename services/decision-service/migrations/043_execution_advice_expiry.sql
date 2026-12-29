-- Signed farm policy for execution requests. Migration 042 already guards the deadline.
-- NULL policy is the original claim-time contract, including requests predating 043.
ALTER TABLE decision_execution_requests ADD COLUMN IF NOT EXISTS advice_age_policy text;
CREATE OR REPLACE FUNCTION preserve_request_advice_expiry() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.advice_age_policy IS DISTINCT FROM OLD.advice_age_policy THEN
        RAISE EXCEPTION 'execution request advice policy is immutable';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS request_advice_expiry_guard ON decision_execution_requests;
CREATE TRIGGER request_advice_expiry_guard
BEFORE UPDATE OF advice_age_policy ON decision_execution_requests
FOR EACH ROW EXECUTE FUNCTION preserve_request_advice_expiry();
