-- Append-only farm evidence for requests created through a signed platform check.
-- NULL policy means no attestation. A NULL deadline with a policy means no applicable limit.
ALTER TABLE decision_execution_requests
    ADD COLUMN IF NOT EXISTS advice_age_policy text,
    ADD COLUMN IF NOT EXISTS advice_valid_until timestamptz;

CREATE OR REPLACE FUNCTION preserve_request_advice_expiry() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.advice_age_policy IS DISTINCT FROM OLD.advice_age_policy
       OR NEW.advice_valid_until IS DISTINCT FROM OLD.advice_valid_until THEN
        RAISE EXCEPTION 'execution request advice expiry is immutable';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS request_advice_expiry_guard ON decision_execution_requests;
CREATE TRIGGER request_advice_expiry_guard
BEFORE UPDATE OF advice_age_policy, advice_valid_until ON decision_execution_requests
FOR EACH ROW EXECUTE FUNCTION preserve_request_advice_expiry();
