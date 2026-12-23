-- migrations/v318_event_identity_and_trace_threads.sql
--
-- OUTBOX-EVENT-INTEGRITY-01 (F180-N01, P0): an event's identity is never a calendar day,
-- and its trace threads are stored so the relay can carry them to NATS.
--
-- What was wrong (measured on main 8fa19dab2):
--   1. emit_event (v18) deduplicated on tenant + type + entity + payload hash + the DAY of
--      occurred_at. Two legitimate events with the same payload on the same day (a valve
--      opened twice, a second "open" after a close) collapsed into one: the second call
--      returned NULL and nothing reached the outbox. A replay on the next day was NOT
--      deduplicated. The key was both too strong and too weak.
--   2. correlation_id / causation_id had no column. EventBus.emit validated them in the
--      envelope and then dropped them, so the relay published NULL threads.
--
-- What changes:
--   * events.correlation_id / events.causation_id (TEXT, nullable; ADD IF NOT EXISTS).
--     events.schema_version already exists (v11, NOT NULL DEFAULT 1).
--   * emit_event gains p_correlation_id / p_causation_id (DEFAULT NULL), so every existing
--     positional or named 9-argument call keeps resolving to the one function.
--   * dedup_key is derived ONLY from a caller-supplied stable identity: the command that
--     produced the event (p_command_id). Same command + same event type + same entity =
--     the same event, replayed: one row. No command id = no emit-side dedup; each call is a
--     new event with its own event_id, and the relay/JetStream/consumer side deduplicates
--     replays of that event_id (Nats-Msg-Id + processed_events). No date takes part.
--   * Existing rows keep their historical dedup_key values: the new keys carry a ':cmd:'
--     marker and never collide with the old date-shaped ones. No row is rewritten.
--
-- Re-run safety: v18 re-creates the 9-argument signature on every pass of the manifest;
-- this file drops it again right before creating the 11-argument one, so after any full
-- pass exactly one emit_event exists (no ambiguous overload).
--
-- Sensitive: touches the event system of record (events) and its only writer function.
-- No grant is changed; EXECUTE on a new function defaults to PUBLIC as for v18's.

BEGIN;

ALTER TABLE events ADD COLUMN IF NOT EXISTS correlation_id TEXT;
ALTER TABLE events ADD COLUMN IF NOT EXISTS causation_id TEXT;

COMMENT ON COLUMN events.correlation_id IS
    'Trace thread of the request/journey that produced the event (core.correlation). Carried to NATS as the Sahool-Correlation-Id header. v318.';
COMMENT ON COLUMN events.causation_id IS
    'Id of the message/command/event that caused this event. Carried to NATS as the Sahool-Causation-Id header. v318.';

DROP FUNCTION IF EXISTS emit_event(TEXT, TEXT, TEXT, UUID, JSONB, TEXT, TEXT, UUID, TIMESTAMPTZ);

CREATE OR REPLACE FUNCTION emit_event(
    p_event_type     TEXT,
    p_entity_type    TEXT,
    p_entity_id      TEXT,
    p_tenant_id      UUID,
    p_payload        JSONB,
    p_source         TEXT DEFAULT 'system',
    p_actor_id       TEXT DEFAULT NULL,
    p_command_id     UUID DEFAULT NULL,
    p_occurred_at    TIMESTAMPTZ DEFAULT NULL,
    p_correlation_id TEXT DEFAULT NULL,
    p_causation_id   TEXT DEFAULT NULL
) RETURNS UUID AS $$
DECLARE
    v_event_id     UUID := gen_random_uuid();
    v_payload_hash TEXT;
    v_dedup_key    TEXT;
    v_occurred_at  TIMESTAMPTZ := COALESCE(p_occurred_at, NOW());
BEGIN
    -- Kept for audit and for readers of payload_hash; it no longer takes part in dedup.
    v_payload_hash := encode(
        digest(p_event_type || p_entity_id || p_payload::text, 'sha256'),
        'hex'
    );

    -- Identity, not content and not a day: only a caller-supplied command id makes two
    -- calls "the same event".
    IF p_command_id IS NOT NULL THEN
        v_dedup_key := p_tenant_id::text || ':' || p_event_type || ':'
                    || p_entity_id || ':cmd:' || p_command_id::text;
    END IF;

    INSERT INTO events (
        event_id, event_type, entity_type, entity_id, tenant_id,
        actor_id, command_id, payload, payload_hash, dedup_key, source, occurred_at,
        correlation_id, causation_id
    ) VALUES (
        v_event_id, p_event_type, p_entity_type, p_entity_id, p_tenant_id,
        p_actor_id, p_command_id, p_payload, v_payload_hash, v_dedup_key, p_source, v_occurred_at,
        p_correlation_id, p_causation_id
    )
    ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL
    DO NOTHING
    RETURNING event_id INTO v_event_id;

    IF v_event_id IS NULL THEN
        RETURN NULL;
    END IF;

    INSERT INTO event_outbox (event_id, nats_subject)
    VALUES (v_event_id, 'sahool.events.' || p_event_type);

    RETURN v_event_id;
END;
$$ LANGUAGE plpgsql;

COMMIT;
