-- DW-01: one writer for notification_delivery (owner: sahool-platform).
-- The notification agent used to write the table directly and held the row lock across the
-- provider call. It now asks the platform for a claim, sends, and reports the outcome; the
-- claim (a token and an expiry) replaces the row lock, so two redeliveries still do not send
-- at once and a crash between send and report frees the row when the claim expires.
-- Existing rows keep no claim (NULL). The status CHECK and the transition rule are unchanged.
BEGIN;

-- Keep each ADD discoverable by the read-only migration schema probe.
ALTER TABLE notification_delivery
    ADD COLUMN IF NOT EXISTS claim_token UUID;
ALTER TABLE notification_delivery
    ADD COLUMN IF NOT EXISTS claimed_until TIMESTAMPTZ;

ALTER TABLE notification_delivery
    DROP CONSTRAINT IF EXISTS ck_notification_delivery_claim_pair;
ALTER TABLE notification_delivery
    ADD CONSTRAINT ck_notification_delivery_claim_pair
        CHECK ((claim_token IS NULL) = (claimed_until IS NULL));

COMMENT ON COLUMN notification_delivery.claim_token IS
    'Claim held by one delivery attempt (platform /internal/notifications/delivery/claim); NULL when free.';
COMMENT ON COLUMN notification_delivery.claimed_until IS
    'When the claim lapses; an expired claim may be taken again (at-least-once delivery).';

COMMIT;
