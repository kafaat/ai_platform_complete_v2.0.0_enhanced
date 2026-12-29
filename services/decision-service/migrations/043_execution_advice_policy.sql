-- 042_advice_valid_until.sql owns expiry and its immutable trigger.
-- Keep the attested policy separately, including an explicit absence of a limit.
ALTER TABLE decision_execution_requests ADD COLUMN IF NOT EXISTS advice_age_policy text;

-- A local rehearsal may have already installed the superseded combined trigger.
DROP TRIGGER IF EXISTS request_advice_expiry_guard ON decision_execution_requests;

CREATE OR REPLACE FUNCTION preserve_request_advice_policy() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.advice_age_policy IS DISTINCT FROM OLD.advice_age_policy THEN
        RAISE EXCEPTION 'execution request advice policy is immutable';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS request_advice_policy_guard ON decision_execution_requests;
CREATE TRIGGER request_advice_policy_guard
BEFORE UPDATE ON decision_execution_requests
FOR EACH ROW EXECUTE FUNCTION preserve_request_advice_policy();
