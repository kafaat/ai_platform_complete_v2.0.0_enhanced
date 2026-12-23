-- migrations/v318_event_identity_and_trace_threads.sql
--
-- OUTBOX-EVENT-INTEGRITY-01 (F180-N01, P0): an event's identity is never a calendar day,
-- its trace threads are stored so the relay can carry them to NATS, and the relay can
-- find the head of every aggregate without scanning the whole held set.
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
--   * event_outbox.aggregate_key (tenant:entity_type:entity_id), written by the emitter,
--     backfilled for the held rows here, and a partial index on (aggregate_key, outbox_id)
--     over the held rows: the relay's per-aggregate claim reads only that index (C-F180-03
--     B1: the anti-join without it took 422 s on 30k held rows).
--   * emit_event_with_threads(...11 args): the one implementation. The identity is derived
--     ONLY from a caller-supplied stable id, the command that produced the event
--     (p_command_id): same command + same type + same entity = the same event, replayed:
--     one row. No command id = no emit-side dedup; replays of an event_id are stopped by
--     Nats-Msg-Id and processed_events. No date takes part. event_type must be a dotted
--     lower-case name, so the subject 'sahool.events.' || event_type is always one the
--     stream can cover.
--   * emit_event(...9 args) keeps its exact v18 signature and becomes a wrapper with NULL
--     threads. One name, one signature: no overload can ever be ambiguous. A re-run of the
--     manifest that stops between v18 and this file leaves v18's body in place (the old
--     day-shaped dedup) but no ambiguity; the next full pass restores this one.
--   * Every other emit_event overload (an 11-argument one from an earlier draft of this
--     file) is dropped first.
--   * Existing rows keep their historical dedup_key values: the new keys carry a ':cmd:'
--     marker and never collide with the old date-shaped ones.
--
-- Sensitive: touches the event system of record (events, event_outbox) and its writer.
-- No grant is changed; EXECUTE on a new function defaults to PUBLIC as for v18's.

BEGIN;

ALTER TABLE events ADD COLUMN IF NOT EXISTS correlation_id TEXT;
ALTER TABLE events ADD COLUMN IF NOT EXISTS causation_id TEXT;
ALTER TABLE event_outbox ADD COLUMN IF NOT EXISTS aggregate_key TEXT;

COMMENT ON COLUMN events.correlation_id IS
    'Trace thread of the request/journey that produced the event (core.correlation). Carried to NATS as the Sahool-Correlation-Id header. v318.';
COMMENT ON COLUMN events.causation_id IS
    'Id of the message/command/event that caused this event. Carried to NATS as the Sahool-Causation-Id header. v318.';
COMMENT ON COLUMN event_outbox.aggregate_key IS
    'tenant_id:entity_type:entity_id of the event; the relay publishes one aggregate in outbox_id order. v318.';

UPDATE event_outbox o
   SET aggregate_key = e.tenant_id::text || ':' || e.entity_type || ':' || e.entity_id
  FROM events e
 WHERE e.event_id = o.event_id
   AND o.status IN ('pending', 'failed')
   AND o.aggregate_key IS NULL;

CREATE INDEX IF NOT EXISTS idx_event_outbox_live_aggregate
    ON event_outbox (aggregate_key, outbox_id)
    WHERE status IN ('pending', 'failed');

-- One signature per name: drop every emit_event overload except v18's 9-argument form.
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT p.oid::regprocedure AS sig
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname = 'emit_event'
          AND pg_get_function_identity_arguments(p.oid) <>
              'p_event_type text, p_entity_type text, p_entity_id text, p_tenant_id uuid, '
              'p_payload jsonb, p_source text, p_actor_id text, p_command_id uuid, '
              'p_occurred_at timestamp with time zone'
    LOOP
        EXECUTE format('DROP FUNCTION %s', r.sig);
    END LOOP;
END
$$;

CREATE OR REPLACE FUNCTION emit_event_with_threads(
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
    -- The subject is 'sahool.events.' || event_type: a type that is not a dotted
    -- lower-case name would give a subject the stream cannot cover (or a wildcard).
    IF p_event_type IS NULL OR p_event_type !~ '^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$' THEN
        RAISE EXCEPTION 'EVENT_TYPE_INVALID: %', p_event_type USING ERRCODE = '22023';
    END IF;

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

    INSERT INTO event_outbox (event_id, nats_subject, aggregate_key)
    VALUES (
        v_event_id,
        'sahool.events.' || p_event_type,
        p_tenant_id::text || ':' || p_entity_type || ':' || p_entity_id
    );

    RETURN v_event_id;
END;
$$ LANGUAGE plpgsql;

-- v18's signature, unchanged, as a wrapper: every existing positional or named call.
CREATE OR REPLACE FUNCTION emit_event(
    p_event_type    TEXT,
    p_entity_type   TEXT,
    p_entity_id     TEXT,
    p_tenant_id     UUID,
    p_payload       JSONB,
    p_source        TEXT DEFAULT 'system',
    p_actor_id      TEXT DEFAULT NULL,
    p_command_id    UUID DEFAULT NULL,
    p_occurred_at   TIMESTAMPTZ DEFAULT NULL
) RETURNS UUID AS $$
BEGIN
    RETURN emit_event_with_threads(
        p_event_type, p_entity_type, p_entity_id, p_tenant_id, p_payload, p_source,
        p_actor_id, p_command_id, p_occurred_at, NULL, NULL
    );
END;
$$ LANGUAGE plpgsql;

COMMIT;
