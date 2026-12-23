-- SAHOOL v317 down — removes user_specialty_events and its trigger function.
-- Destroys the specialty grant history. Switch SAHOOL_SPECIALTY_ENFORCE off first: with it on,
-- every approval that needs a specialty is refused once the grants are gone (fail-closed).
BEGIN;
SET LOCAL lock_timeout = '15s';
DROP TABLE IF EXISTS user_specialty_events;
DROP FUNCTION IF EXISTS user_specialty_events_immutable();
COMMIT;
