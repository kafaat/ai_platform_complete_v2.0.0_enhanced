# ADR-0050 — An event's identity is a stable id, an outage never dead-letters, and the relay keeps order per aggregate

- **Status:** Proposed. It changes `emit_event` through migration v318 (sensitive) and the
  platform relay's retry semantics, so it needs the owner's acceptance.
- **Date:** 2026-12-23
- **Gap:** `OUTBOX-EVENT-INTEGRITY-01` (owner priority P0, package F180-N01).
- **Scope:** `migrations/v318_event_identity_and_trace_threads.sql`,
  `services/sahool-platform/api/event_bus.py` (`EventBus.emit`, `OutboxWorker`),
  `shared/broker_url.py` (`broker_unavailable`, `make_jetstream_publisher`).
- **Origin:** branch `claude/outbox-event-integrity-20261223` (PR #2013); decisions 6 and 7 as
  they stand come from the follow-up to its independent review
  (`claude/outbox-hold-followups-20261223`).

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
   command that produced the event (`tenant:type:entity:cmd:<command_id>`). A command that causes
   several events of one type on one entity names what tells them apart (`p_dedup_scope`, joined
   to the key): the lifecycle trigger passes `lifecycle_id:to_stage`, the true-up its
   `operation_id`. Without a command id there is no emit-side dedup; each call is a new event, so
   a route emits only when its write really changed a row (appendix). Replays of one event are
   stopped by its `event_id`: `Nats-Msg-Id` inside the JetStream duplicate window; after it the
   consumers' own receipts settle them (for example `decision_learning_runs.event_id` and the
   notification delivery row). No consumer reads or writes `processed_events` today; the relay
   (`claim_event`) is its only user. No date and no payload hash take part.
2. **Threads.** `events.correlation_id` and `events.causation_id` are stored by
   `emit_event_with_threads(...12 args)`, the one implementation. `emit_event` keeps v18's exact
   9-argument signature as a wrapper with `NULL` threads: one name, one signature, so a manifest
   re-run that re-creates v18's form can never leave an ambiguous overload (review C-F180-03 N3);
   v318 drops any other overload of the two names first. `event_type` must be a dotted lower-case
   name, so its subject is always one the stream can cover. The relay
   publishes `schema_version`, `correlation_id`, `causation_id` in the envelope and as the headers
   `Sahool-Schema-Version`, `Sahool-Correlation-Id`, `Sahool-Causation-Id`, plus
   `Sahool-Event-Id`, beside `Nats-Msg-Id`.
3. **A transient fault is not poison.** A failure that means the broker is unreachable (timeouts,
   connection errors, nats-py's connection family, JetStream "no responders"/503) keeps the row's
   `retry_count` and status, releases its lease and the rest of the batch, and pauses the relay with
   a doubling pause bounded at 15 s. A stream that does not take a valid event subject is held too,
   for that subject alone (decision 6). Only event-specific failures count toward the dead letter.
4. **Order per aggregate, at backlog scale** (review C-F180-03 B1). The order is that of
   `outbox_id`, the sequence value taken when the event is emitted, not the commit order: if two
   transactions emit for one aggregate without locking a common row and the later number commits
   first, it can be published first. Routes that change one row are ordered by that row's lock.
   `event_outbox.aggregate_key` (`tenant:entity_type:entity_id`, written by the emitter,
   backfilled for held rows) has a partial index over the held rows; a row without the key gets it
   computed from `events` when it is claimed. The claim takes, oldest first, the **ready prefix**
   of each aggregate: a row is claimable when it and every earlier held row of its aggregate are
   ready (not leased, not in backoff, not locked by another session); dead rows do not block. An
   aggregate whose earlier row is locked is left out and the claim looks again, so it does not
   starve the others. Inside a batch, once a row of an aggregate is not delivered, or its lease was
   lost, the rest of that aggregate is given back unattempted.
5. **One claimer at a time, for a bounded time.** Two relays reading the held rows from two
   snapshots can take different stretches of one aggregate, so claims are serialised by a
   transaction advisory lock and a relay has to wait for the one before it. The claim transaction
   sets its own limits (`SET LOCAL`): 5 s idle, after which the server ends the session of a relay
   that hangs inside it; 30 s for a running statement; and 10 s waiting for the lock, after which
   the relay gives its turn up and polls again. Only ids cross the wire inside it; payloads are
   read after it commits and nothing is published under it. Measured with a relay hung inside its
   claim: the other one claimed after 5.04 s (before: never).
6. **An uncovered subject is a topology fault: hold it, and only it.** The declared stream takes
   `sahool.>`, which contains every subject an event can have, so a live stream that refuses one
   has been narrowed; the event is healthy. Only the `sahool` stream's own description
   (`STREAM.INFO.sahool`, the one the platform's credential may ask) can say so. For a subject it
   has not refused, no stream, no answer, a refusal or a timeout is an outage (decision 3),
   whatever other streams exist.
   - *Hold.* The row keeps its `retry_count` and status for any duration, with
     `SUBJECT_NOT_COVERED` in `last_error`. The relay leaves that subject's rows out of the claim
     until the stream says it takes the subject again: they and what follows them in their
     aggregates wait in order, take no place in a batch, and every other aggregate and subject
     flows. Delivery resumes by itself.
   - *Checked by asking, not by publishing.* As soon as anyone subscribes to `sahool.events.>`
     (`nats sub` is enough) the broker has a responder to offer and sends no "no responders", so
     a publish the stream does not cover waits out its whole timeout, 5 s. The relay therefore
     pays that timeout once for a narrowing. The publisher keeps the description it then reads,
     refuses every other excluded subject on it after asking again (milliseconds), and before the
     relay tries a held subject it asks `STREAM.INFO.sahool` once for all the held subjects when
     a check is due (the same doubling pause, at most 15 s). Their number
     costs the healthy events nothing: with 12 uncovered subjects and such a subscriber, 0 of 199
     healthy events were sent in 100 s before and 199 in 5.9 s now, later ones within 0.21 s; with
     500 uncovered subjects 2,000 healthy events took 16.5 s. The held events were delivered in
     order 5 to 15 s after the stream was corrected.
   - *When the description cannot be read, the acknowledgement decides.* The last description may
     be out of date and may never be replaced (the credential lost the `STREAM.INFO` grant), so it
     holds only the subjects it excludes, with `SUBJECT_UNCONFIRMED` in `last_error`, and never
     the relay. The relay then tries one held subject at a time by publishing it: a delivery lets
     the next one follow at once, a refusal ends the turn for all of them for 15 s. Before, one
     new subject paused the whole relay: 0 of 52 events were sent in 60 s after the stream was
     corrected; now 52 in about 3 s, without a restart, in order and with no attempt spent. With
     12 subjects still uncovered and a subscriber, 3 uncovered publishes went out in 50 s and the
     healthy events waited 7.1 s at most.
   - *Visible.* `outbox.held_subject_not_covered` and a warning in `/readyz`, the gauge
     `sahool_platform_outbox_held_subject_not_covered`, the alert `SahoolOutboxSubjectNotCovered`
     (with the relay on), and log lines that name the subjects at each check and at their return.
     The number is what the relay found at its last check, and it counts for 45 s only (three
     checks): with the broker down, the description unreadable or the relay off nobody can know, so
     it falls to 0 and the outage's own signals speak (the preflight and the age of the backlog).
     "No such stream" is an answer: a held subject stays counted while `sahool` is missing or
     renamed. The check also runs between the publishes of a batch, so slow acknowledgements do
     not let the number lapse.
   - *The event's own fault* is a subject that is no event subject at all: not a literal NATS
     subject (an empty token, a space or control character, a `*` or `>` token) or outside
     `sahool.events.>` (`shared.broker_url.is_event_subject`). No correct stream takes it and the
     platform may not publish it, so it is refused before the broker is asked, counts attempts and
     dead-letters with `SUBJECT_INVALID`. `emit_event` cannot produce one since v318, which
     checks the type; a row written before it, or by hand, can hold one.
7. **Delivered means stored in `sahool`.** A PubAck names the stream that stored the message, and
   any stream that captures the subject sends one. Only an ack that names the configured stream
   (`shared.nats_stream_contract.STREAM_NAME`) marks a row `sent`. Another stream's ack is the
   fault of decision 6: the subject is held, no attempt is spent, and it is published again only
   after `sahool` says it takes it, so the wrong stream gets one copy per relay process and not
   one per check.
   - *A stream that mirrors or sources from `sahool`* never acknowledges a publish; nothing changes.
   - *An upstream that `sahool` would mirror or source from* is not the declared topology, and the
     preflight refuses to start the relay on a `sahool` without the declared subjects
     (`stream_drift`). Its ack says the upstream has the event, not that the copy reached
     `sahool`, so it is not accepted. Adopting such a topology means changing the contract.
   - *A renamed stream:* change `STREAM_NAME` and the grant in `nats/nats.conf` together. If only
     the live stream is renamed, every event is held until the two agree again.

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
- **`pg_try_advisory_xact_lock` for the claim.** Rejected: it does not wait, but a relay hung
  inside its claim would keep the lock and no other relay would ever get it. The bound has to be
  on the holder; the waiter's own limit only keeps a pooled connection from being tied up.
- **Dead-letter an uncovered subject at the first answer (the second draft).** Rejected by the
  review: any other stream in the account made a two-second gap of `sahool` read as "not
  covered", and 200 of 200 healthy events died in it.
- **Count an uncovered subject as an ordinary failed attempt (the third draft).** Rejected by the
  second review: it only moved the limit. With the stream's subjects narrowed for 100 s, 10 of 60
  healthy events were in the dead letter; 40 s cost nothing.
- **Cap the held subjects tried in a batch, or count their pause from the end of the batch.**
  Rejected: it bounds the loss without removing it. Each check would still cost 5 s of the relay's
  time and recovery would slow down with the number of subjects. One question answers for all.
- **Count another stream's ack as an outage.** Rejected: it pauses the whole relay, and every retry
  would put a copy in the wrong stream again once its duplicate window passed.
- **Treat a remembered refusal without an answer as an outage (the first follow-up).** Rejected by
  its review: with `STREAM.INFO` gone for good, a corrected stream delivered nothing until a
  restart.
- **Pause the whole relay for an uncovered subject.** Rejected: one narrowed subject would stop
  every other aggregate.
- **Make v18 skip its `CREATE` when the 11-argument form exists.** Rejected: v18 is history and its
  text is pinned by tests; a stable wrapper signature makes the re-run harmless instead.

## Consequences and limits

- **Deliberate contract change (review C-F180-03 N2):** the same `emit_event` call without a
  command id, repeated on the same day, used to return NULL and now returns a second event; with
  the same command id it still returns NULL, on any day. Both halves are pinned by
  `tests_v9/test_entity_id_text.py`, which asserted the old answer. `command_id` is a foreign key
  to `commands`, so a request id or an `Idempotency-Key` cannot stand in for it without a commands
  row; no date dedup is reinstated. Every caller therefore owns its replays; all 59 sites were
  read (appendix), the ones that emitted without a write were corrected, and the direct SQL
  callers were read too (end of the appendix).
- No stream at all is held, not dead-lettered, and the relay pauses; the W3-01 preflight remains
  what prevents starting without a stream.
- The first uncovered subject after a narrowing still costs one 5 s publish timeout per relay
  process when someone subscribes to `sahool.events.>`; healthy events wait for it once.
- While the description cannot be read and some held subjects are really uncovered, a corrected
  subject waits for its turn behind them, 15 s for each refused trial. The number reads 0
  meanwhile and `SahoolOutboxBacklogGrowing` speaks. If another stream takes these subjects it
  gets a copy per trial of the same event (its own dedup window drops the repeats inside it).
- If a second JetStream domain or account captures `sahool.events.>` beside `sahool` and its ack
  arrives first, `sahool` has the event but the relay does not know it: it holds the subject and
  publishes again after each pause. Not a deployed topology; remove the second capture.
- `Nats-Msg-Id` dedup holds only inside the stream's 120 s duplicate window; outside it the
  guarantee is at-least-once, settled by each consumer's own receipt, not by `processed_events`.
- Order follows `outbox_id`, not commit (decision 4); an event emitted by a transaction that
  commits late can follow a later-numbered one.
- The claim reads the whole held set once per claim (a sort of the held rows by aggregate). It
  runs with JIT off: compiling the statement cost ten times what running it does. Medians, shared
  machine: 30k held 63 ms with v318, 174 ms when no row has its key, 92 ms without v318;
  2M sent + 30k held 372 ms without v318, 45 ms with it; 300k held about 650 ms. A held set of
  millions would need a narrower claim.
- Draining 30,000 held rows through a real broker with two relays and batches of 50 took 130.3 s,
  0 out of order (`main`: 123.4 s, 6,639 out of order). The rate is set by the publish and the two
  short transactions per event, not by the claim.
- v318 takes `ACCESS EXCLUSIVE` on `events` and `event_outbox` until it commits, so it blocks
  readers of both tables as well as writers, for as long as the backfill and the index of the held
  rows take. Measured (sent/held rows): 0/30k 0.4 s, 1M/30k 0.8 s, 2M/30k 1.5 s, 1M/300k 8.9 s,
  0/1M about 41 s; re-applying it 0.01-0.11 s. The cost follows the held rows, so apply it when the
  backlog is small. It waits at most 15 s for each lock (`SET LOCAL lock_timeout`, as the other
  recent migrations do); past that it fails, leaves the schema as it was, and can be run again.
- A manifest re-run puts v18's `emit_event` back until v318 runs again. `EventBus.emit` is not
  affected (it calls `emit_event_with_threads`); a direct caller of the 9-argument form has v18's
  day-shaped dedup for those seconds, and its rows lack the key, which the relay computes.
- `runtime_event_outbox` (`phase_runtime_workers.run_outbox_once`) is a separate relay with its
  own five-attempt dead letter that also counts outages; it is not changed here. (Since
  2026-12-27 it holds its events through an outage too: `RUNTIME-OUTBOX-DEAD-LETTERS-ON-OUTAGE-01`.
  Since 2026-12-28 it marks an event published only on the PubAck of the `sahool` stream, read on a
  reply inbox that its credential alone may read; no answer holds the events
  of that type, as an outage does.)
- Rollout: code before v318 keeps emitting through the 9-argument form (threads not stored); the
  relay reads the aggregate from `events` until `aggregate_key` exists, and with `NULL` threads;
  nothing is lost or duplicated in either order.
- **Stop the old relays before starting the new ones if order matters during the upgrade.** An old
  relay does not take the claim lock or keep the ready prefix, so while one runs beside new ones
  it can publish a later event over an earlier one. Out of order, measured by the review: 5 of 800, 6 of 1,200 and 56 of
  2,400 events with old and new relays side by side, always overtaken by an event the old relay
  sent; `main`'s relays alone 188 of 800; new relays only, 0. Nothing was lost or duplicated in
  any of them. Events emitted while no relay runs are held and published in order afterwards. Old
  producers beside new relays do not break the order: the relay computes the key they do not write.

## Appendix: `_emit_domain_event` call sites without a command id

Measured on this branch by AST (`services/sahool-platform`, tests excluded): 59 call sites, each
read for what happens when the same request arrives twice.

| What a repeated request does | Sites (`api/routers/` unless named) |
|---|---|
| **Emitted although nothing was written; corrected here (8).** The event now goes with the row the statement returned, or the row is locked first | decision_record `persist_decision_if_enabled`, `record_decision` · execution_lineage `link_lineage_ref` · calibration `set_region_override`, `_append_calibration_audit` (an identical override, or deleting one that does not exist) · fields `update_season` SEASON_UPDATED (nothing to update), `delete_field` and the merge's FIELD_DELETED (two deletes at once) |
| **Emits only on a transition or a changed row (20)** | alerts FIELD_STATE_CHANGED, `acknowledge_alert` · calibration `apply_region_adaptation_from_evidence` · decision_dispatch `record_execution_outcome` · fields FIELD_STATE_CHANGED (3 sites), FIELD_UPDATED, OFFLINE_MERGE_AUTO, FIELD_GEOMETRY_CHANGED on update, `revert_field_geometry`, the split's FIELD_DELETED, SEASON_CLOSED (2 sites) · harvest_traceability CUSTODY_EVENT_RECORDED · notifications `upsert_notification_delivery` · soil_sampling `_refresh_field_state`, `transition_lab_sample` · tasks TASK_UPDATED, `create_field_task_from_work_order` |
| **Writes a new row each time, refuses the repeat, or returns the stored answer before the write (26)** | `api/platform_runtime.py` ALERT_CREATED · agro_intelligence WORK_ORDER_CREATED · alerts ALERT_CREATED · decision_dispatch `execute_dispatch_endpoint` · equipment (3 sites) · farms · fields FIELD_CREATED, FIELD_GEOMETRY_CHANGED on create, SEASON_CREATED, the activity event, CROP_ROTATION_ADDED · harvest_traceability HARVEST_LOT_CREATED · inventory (2 sites) · irrigation IRRIGATION_VALVE_REGISTERED, IRRIGATION_SCHEDULE_CREATED · master_data · recommendations · soil_sampling SOIL_SAMPLE_RECORDED · weather (4 sites) · yield_map_ingestion |
| **Emits on every request unless it carries an `Idempotency-Key` (1)** | irrigation IRRIGATION_VALVE_STATE_CHANGED (`set_valve_state`): it writes the state without comparing it to the stored one, so setting an open valve to open is a second event; only the stored answer of the same key suppresses a repeat |
| **The request itself is the event (3)** | fields FIELD_IMAGERY_REFRESH_REQUESTED, FIELD_IMAGERY_BACKFILL_REQUESTED · internal_service AI_SUGGESTION |
| **Left as it is (1)** | decision_record `record_outcome`: it could emit without a row only if the outcome row were deleted between two statements, and outcome rows are not deleted |

A row of the third kind that a client creates twice is two rows and two events; suppressing that
is the route's idempotency, not the outbox's.

Direct SQL callers of `emit_event` without a command id, for the same question: `learning_feedback`
(two sites), `irrigation_engineering` reconciliation, `persisted_canonical_repositories`,
`irrigation_closed_loop_runtime` and `irrigation_execution_request_port` emit only after a row they
inserted, or read the stored record or intent back first under a row or advisory lock. None relied
on the same-day dedup.
