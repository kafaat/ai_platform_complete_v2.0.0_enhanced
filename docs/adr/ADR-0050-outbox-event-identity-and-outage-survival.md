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
2. **Threads.** `events.correlation_id` and `events.causation_id` are stored by
   `emit_event_with_threads(...11 args)`, the one implementation. `emit_event` keeps v18's exact
   9-argument signature as a wrapper with `NULL` threads: one name, one signature, so a manifest
   re-run that re-creates v18's form can never leave an ambiguous overload (review C-F180-03 N3);
   v318 drops any other `emit_event` overload first. `event_type` must be a dotted lower-case
   name, so its subject is always one the stream can cover. The relay
   publishes `schema_version`, `correlation_id`, `causation_id` in the envelope and as the headers
   `Sahool-Schema-Version`, `Sahool-Correlation-Id`, `Sahool-Causation-Id`, plus
   `Sahool-Event-Id`, beside `Nats-Msg-Id`.
3. **Outage is not poison.** A failure that means the broker is unreachable (timeouts, connection
   errors, nats-py's connection family, JetStream "no responders"/503) keeps the row's
   `retry_count` and status, releases its lease and the rest of the batch, and pauses the relay with
   a doubling pause bounded at 15 s. Only event-specific failures count toward the dead letter.
4. **Order per aggregate, at backlog scale** (review C-F180-03 B1). `event_outbox.aggregate_key`
   (`tenant:entity_type:entity_id`, written by the emitter, backfilled for held rows) and a partial
   index over the held rows. The claim takes, oldest first, the **ready prefix** of each aggregate:
   a row is claimable when it and every earlier held row of its aggregate are ready (not leased,
   not in backoff); dead rows do not block. One window over the held rows replaces the per-row
   anti-join (30k held, 20k on one aggregate: one claim 422–528 s before, 0.05–0.1 s after; the
   30k drain with two relays 52–57 s, 0 out of order). Claims are serialised by a transaction
   advisory lock (milliseconds, never across the network) so two relays never take different
   stretches of one aggregate. Inside a batch, once a row of an aggregate is not delivered, the
   rest of that aggregate is given back unattempted.
5. **A subject no stream covers is the event's fault.** When JetStream answers that streams
   exist and none covers the subject, the publisher raises `SubjectNotCoveredError`; the row is
   dead-lettered at once with that reason and the relay keeps going. When JetStream does not
   answer, or no stream exists at all (missing topology, W3-01), the row is held as an outage.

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
- **A per-row anti-join for ordering (the first draft).** Rejected by measurement: without an
  aggregate column it scanned every held row per candidate (422 s for one claim on 30k rows).
- **`DISTINCT ON` the head of each aggregate.** Rejected: one row per aggregate per claim drains a
  20k-row aggregate 20k claims long; the ready prefix lets a batch take a run of one aggregate.
- **Make v18 skip its `CREATE` when the 11-argument form exists.** Rejected: v18 is history and its
  text is pinned by tests; a stable wrapper signature makes the re-run harmless instead.

## Consequences and limits

- **Deliberate change (review C-F180-03 N2):** same-day identical-payload suppression is gone for
  callers that pass no command id. `command_id` is a foreign key to `commands`, so a request id or
  an `Idempotency-Key` cannot stand in for it without a commands row; no date dedup is
  reinstated. Callers own their replays: `irrigation_execution_request_port` reads back its intent,
  `learning_feedback` checks its run digest, notification delivery adds `updated_at`, and
  `acknowledge_alert` now emits `ALERT_ACKNOWLEDGED` only on a real transition (the reviewer's
  example). The other `_emit_domain_event` callers (59 call sites, measured, in the appendix) emit
  after a write that is itself the event (a create, an update, a transition); a client that
  repeats the same request repeats the write and the event. Each is a follow-up candidate if a
  caller needs replay suppression, through its own transition or a commands row.
- No stream at all is held, not dead-lettered, and the relay pauses; the W3-01 preflight remains
  what prevents starting without a stream.
- `Nats-Msg-Id` dedup holds only inside the stream's 120 s duplicate window; outside it the
  guarantee is at-least-once, settled by `processed_events`.
- The claim reads the whole held set once per claim (a sort of the held rows by aggregate):
  about 60 ms at 30k held rows. A held set of millions would need a narrower claim.
- `CREATE INDEX` in v318 is not `CONCURRENTLY` (the manifest runs in transactions): on a large
  `event_outbox` it blocks writes to the table while the index builds.
- `runtime_event_outbox` (`phase_runtime_workers.run_outbox_once`) is a separate relay with its
  own five-attempt dead letter that also counts outages; it is not changed here.
- Rollout: code before v318 keeps emitting through the 9-argument form (threads not stored); the
  relay reads the aggregate from `events` until `aggregate_key` exists, and with `NULL` threads;
  nothing is lost in either order.

## Appendix — `_emit_domain_event` call sites without a command id

Measured on this branch by AST (`services/sahool-platform`, tests excluded): 59 call sites.

| File | Event type (line) |
|---|---|
| `api/platform_runtime.py` | ALERT_CREATED (:957) |
| `api/routers/agro_intelligence.py` | WORK_ORDER_CREATED (:327) |
| `api/routers/alerts.py` | ALERT_CREATED (:147) · ALERT_ACKNOWLEDGED (:228) · FIELD_STATE_CHANGED (:167) |
| `api/routers/calibration.py` | CALIBRATION_AUDIT_RECORDED (:186) · CALIBRATION_OVERRIDE_SET (:408) · CALIBRATION_OVERRIDE_SET (:498) |
| `api/routers/decision_dispatch.py` | DISPATCH_DECISION_RECORDED (:354) · DISPATCH_EXECUTION_RECORDED (:619) |
| `api/routers/decision_record.py` | DECISION_RECORDED (:258) · DECISION_RECORDED (:442) · OUTCOME_MEASURED (:626) |
| `api/routers/equipment.py` | EQUIPMENT_CREATED (:85) · MAINTENANCE_LOGGED (:270) · MAINTENANCE_LOGGED (:279) |
| `api/routers/execution_lineage.py` | LINEAGE_LINKED (:94) |
| `api/routers/farms.py` | FARM_CREATED (:71) |
| `api/routers/fields.py` | FIELD_CREATED (:259) · FIELD_GEOMETRY_CHANGED (:289) · CROP_ROTATION_ADDED (:3212) · FIELD_IMAGERY_REFRESH_REQUESTED (:725) · FIELD_IMAGERY_BACKFILL_REQUESTED (:922) · FIELD_GEOMETRY_REVERTED (:1586) · FIELD_DELETED (:1640) · FIELD_STATE_CHANGED (:313) · FIELD_UPDATED (:1357) · FIELD_DELETED (:1924) · SEASON_UPDATED (:2339) · _activity_event_type(req.activity_type, (:2871) · OFFLINE_MERGE_AUTO (:1367) · FIELD_GEOMETRY_CHANGED (:1401) · FIELD_DELETED (:1786) · SEASON_CREATED (:2091) · SEASON_CLOSED (:2348) · FIELD_STATE_CHANGED (:2888) · SEASON_CLOSED (:2043) · FIELD_STATE_CHANGED (:2113) |
| `api/routers/harvest_traceability.py` | HARVEST_LOT_CREATED (:163) · CUSTODY_EVENT_RECORDED (:395) |
| `api/routers/internal_service.py` | AI_SUGGESTION (:282) |
| `api/routers/inventory.py` | INVENTORY_ITEM_CREATED (:65) · INVENTORY_BATCH_ADDED (:147) |
| `api/routers/irrigation.py` | IRRIGATION_VALVE_REGISTERED (:128) · IRRIGATION_VALVE_STATE_CHANGED (:206) · IRRIGATION_SCHEDULE_CREATED (:379) |
| `api/routers/master_data.py` | MASTER_DATA_CREATED (:57) |
| `api/routers/notifications.py` | NOTIFICATION_DELIVERED (:267) |
| `api/routers/recommendations.py` | RECOMMENDATION_CREATED (:119) |
| `api/routers/soil_sampling.py` | FIELD_STATE_CHANGED (:605) · SOIL_SAMPLE_RECORDED (:385) · SOIL_LAB_RESULT_PUBLISHED (:752) |
| `api/routers/tasks.py` | TASK_CREATED (:443) · TASK_UPDATED (:229) |
| `api/routers/weather.py` | DECISION_RECORDED (:1283) · TASK_CREATED (:2697) · RECOMMENDATION_CREATED (:2800) · ALERT_CREATED (:2590) |
| `api/routers/yield_map_ingestion.py` | YIELD_MAP_INGESTED (:264) |
