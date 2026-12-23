# ADR-0050 — An event's identity is a stable id, an outage never dead-letters, and the relay keeps order per aggregate

- **Status:** Proposed. It changes `emit_event` through migration v318 (sensitive) and the
  platform relay's retry semantics, so it needs the owner's acceptance.
- **Date:** 2026-12-23
- **Gap:** `OUTBOX-EVENT-INTEGRITY-01` (owner priority P0, package F180-N01).
- **Scope:** `migrations/v318_event_identity_and_trace_threads.sql`,
  `services/sahool-platform/api/event_bus.py` (`EventBus.emit`, `OutboxWorker`),
  `shared/broker_url.py` (`broker_unavailable`, `make_jetstream_publisher`).
- **Origin:** branch `claude/outbox-event-integrity-20261223` (no PR number yet).

## Context

Measured on `main` 8fa19dab2:

1. `emit_event` (v18) keyed dedup on tenant + type + entity + payload hash + the **day** of
   `occurred_at`. A second legitimate "open" with the same payload on the same day returned NULL
   and never reached the outbox; a replay on the next day was not deduplicated.
2. `EventBus.emit` validated `correlation_id`/`causation_id` and dropped them: `events` had no
   column for them, so the relay published `null` threads.
3. The relay counted every publish failure toward five attempts with a 2-4-8-16 s backoff, so a
   broker down for about a minute dead-lettered every held event.
4. The relay ordered by `created_at` and skipped a row in backoff, so a later event of the same
   aggregate could be published before an earlier one.

`Nats-Msg-Id` = `event_id` and the status-based dead letter (`status='failed' AND
retry_count >= max`, `v_event_dead_letter`, `/api/v1/admin/events/dead-letter`) already existed
(C-19, v48); they are reused, not rebuilt.

## Decision

1. **Identity.** The emit-side dedup key is derived only from a caller-supplied stable id: the
   command that produced the event (`tenant:type:entity:cmd:<command_id>`). Without a command id
   there is no emit-side dedup; each call is a new event. Replays of one event are stopped by its
   `event_id`: `Nats-Msg-Id` inside the JetStream duplicate window, and `processed_events` at the
   consumer. No date and no payload hash take part.
2. **Threads.** `events.correlation_id` and `events.causation_id` are stored; `emit_event` takes
   them as two defaulted arguments, so every existing 9-argument call still resolves. The relay
   publishes `schema_version`, `correlation_id`, `causation_id` in the envelope and as the headers
   `Sahool-Schema-Version`, `Sahool-Correlation-Id`, `Sahool-Causation-Id`, plus
   `Sahool-Event-Id`, beside `Nats-Msg-Id`.
3. **Outage is not poison.** A failure that means the broker is unreachable (timeouts, connection
   errors, nats-py's connection family, JetStream "no responders"/503) keeps the row's
   `retry_count` and status, releases its lease and the rest of the batch, and pauses the relay with
   a doubling pause bounded at 15 s. Only event-specific failures count toward the dead letter.
4. **Order per aggregate.** The relay claims a row only when no earlier live row (lower
   `outbox_id`, not sent, not dead) exists for the same tenant, entity type and entity id. A dead
   row stops blocking its successors.

## Alternatives considered

- **Keep the content hash in the key, drop only the date.** Rejected: two legitimate events with
  equal payloads (open, close, open) would still collapse forever, and a replay whose payload
  differs in a timestamp would not be caught. Identity must not depend on content.
- **Put the threads into `payload`.** Rejected: it changes the domain payload every consumer
  reads, and it would have broken the old payload-hash dedup.
- **Raise the attempt limit or the backoff cap.** Rejected: any finite limit dead-letters a long
  enough outage, and a poison event would take longer to reach the dead letter.
- **A new dead-letter table or status.** Rejected: the existing status-based dead letter, its view
  and its admin requeue already exist; a second mechanism would be a second writer.
- **An `aggregate_key` column on `event_outbox` for ordering.** Deferred: the predecessor check by
  join needs no backfill; the column is the next step if the held set grows large (see Limits).

## Consequences and limits

- Callers that relied on same-day identical-payload suppression without a command id now record
  each call. The callers found on `main` already guard their own replays (`irrigation_execution_
  request_port` reads back its intent; `learning_feedback` checks its run digest; notification
  delivery adds `updated_at` to the payload).
- An event that JetStream does not cover (no stream for the subject) is held, not dead-lettered,
  and the relay pauses; the W3-01 preflight remains what prevents starting without a stream.
- `Nats-Msg-Id` dedup holds only inside the stream's 120 s duplicate window; outside it the
  guarantee is at-least-once, settled by `processed_events`.
- The ordering check costs one anti-join per candidate row over the held set; it is cheap while
  the held set is small and grows with a long outage's backlog.
- `runtime_event_outbox` (`phase_runtime_workers.run_outbox_once`) is a separate relay with its
  own five-attempt dead letter that also counts outages; it is not changed here.
- Rollout: code before v318 keeps emitting through the 9-argument form (threads not stored) and
  relays with `NULL` threads; nothing is lost in either order.
