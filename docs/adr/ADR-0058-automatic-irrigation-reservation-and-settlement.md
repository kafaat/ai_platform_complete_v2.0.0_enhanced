# ADR-0058 — Automatic irrigation holds its aquifer water before the command and settles it by the as-applied record

- **Status:** Accepted by the owner as a whole, §12 included, on 2026-12-25 at 19:34 UTC. It applies
  owner DECISION-01 (ADR-0046) to the automatic path. Acceptance allows no deployment, no application
  of a migration and no switching on: automatic irrigation stays on HOLD, and
  `AUTOMATIC_IRRIGATION_RESERVATION_ENABLED` and `AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED` stay off.
- **Date:** 2026-12-24
- **Scope:** `services/sahool-platform/api/irrigation_automatic_reservation.py` (new) and
  `api/irrigation_authoritative_reservation.py` (the steps the manual path already did around the
  authority, now shared). One call each from the execute route in `api/routers/decision_review.py`,
  from `record_automatic_irrigation_as_applied` and from the Phase 9 dispatch route; two from
  ADR-0049's sweep. actuator-service marks a refusal that sent nothing in its receipt, and
  decision-service returns that receipt with the plan state (§10). No new route, table, column or
  migration.
- **Gap:** `IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01`.

## Context

Since ADR-0046 a manual run on a well field reserves water through `reserve_authoritative_intent`
and settles it through `settle_aquifer_reservation`. An automatic run did neither, so it could take
an aquifer above its approved share and leave no trace in the budget. ADR-0049 gave the automatic
path a measured as-applied record, which is what a settlement needs.

The platform turns an authorization into a command at one point, `POST
/api/v1/dispatch-authorizations/{id}/execute`. decision-service then stores one execution request
per authorization, and actuator-service consumes it.

## Decision

Behind `AUTOMATIC_IRRIGATION_RESERVATION_ENABLED` (default off):

1. **Reserve, commit, then ask.** An execute that may open water on a well field first reserves in a
   short transaction. The connection is returned before decision-service is called. The field, window
   and approved depth come from the owner's plan; the volume is that depth over `fields.area_ha`,
   or the approved volume itself for a signed run of ADR-0060.
   Nothing is taken from the browser body.
2. **Same authority, same tables.** Rows carry `execution_ref_type='execution_request'` and the
   dispatch authorization id. The request's own id does not exist until the reservation is committed,
   and decision-service allows one request per authorization, so the authorization is the stable key.
3. **The owner's answer decides.**

   | Answer | Reservation |
   |---|---|
   | created, or replayed in whatever state the request has reached | held; the answer names that state |
   | timeout, 5xx, 408, 425, 429 | held; the same authorization reuses it |
   | `execution_request_already_exists` | held |
   | any other 4xx | released, if every attempt that relied on it was refused |
   | a retry after the field moved to another well | held, and refused as `AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION` |
   | crash, or some attempt unanswered | held; a later execute of the same authorization reuses it, or releases it once the window has closed and the owner reports no request |

4. **Settle where the as-applied record is written**, in the same transaction, inside a savepoint:

   | As-applied evidence | Reservation |
   |---|---|
   | device confirmed the OPEN | active, even if the window has passed |
   | measured or derived volume | settled; the remainder returns to the share |
   | measured above the reservation | settled in full and flagged `AUTOMATIC_USE_EXCEEDED_RESERVATION` |
   | measured above what the share can take | held, flagged `AQUIFER_SHARE_EXCEEDED`, volume recorded |
   | the field no longer drew on the reserved well during the run | held, `AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION`; nothing booked to the reserved aquifer. If the other aquifer has a budget, the use counts against it, as planned until it is measured; if it has none, the use is recorded and flagged with no aquifer named, and no share is reduced |
   | ended after the window, or the owner no longer stands by the plan | settled as usual, flagged `AQUIFER_USE_OUTSIDE_RESERVED_WINDOW` or `AQUIFER_USE_APPROVAL_NOT_STANDING` |
   | zero, from flow samples | held, `AQUIFER_ZERO_USE_NOT_PROVEN`; only a totalizer proves zero |
   | a figure ADR-0049 refuses: above the hardware limit, a still meter beside a measured flow, a meter shared with another open valve, a manual irrigation at the same time | held as `held_measurement_refused` with the refused figure and its reasons, `AQUIFER_MEASUREMENT_REFUSED`; the reserved volume keeps counting |
   | provisional | held and visible; nothing booked |
   | a better reading after the settlement | refused as `AQUIFER_SETTLEMENT_WRITTEN_ONCE`; the later volume and the difference are recorded and flagged. A reading ADR-0049 refuses is named (`later_refused`) and counted nowhere |
   | no record could be made (for example, no season on the decision) | held, and named in the sweep's account |
   | `simulated`, `device_rejected`, or `publish_failed` with the reason `not_handed_to_broker`, and no other OPEN of the plan | released |
   | refused by actuator-service before it sent anything, or never handed to it before the window closed | released (§10) |
   | `publish_failed` without that reason, `expired`, an unknown outcome, any other missing record | held, and listed by the sweep (§11): none of these proves the valve stayed closed |

   ADR-0049's sweep drives all of this. It also returns to a booked run whose reservation is still
   held, however old, so a fault, or use above a share that is raised later, settles on a later
   pass. A fault
   while settling keeps the as-applied evidence and leaves the water held.
   Reservations already made are settled whatever the flag says later.
5. **Fail closed for OPEN only.** On a well field a missing budget, binding, field area, bounded
   window, depth limit, v298 or v316 is a named refusal and no command is requested. A close or stop
   is recognised before any read and never enters this code.
   A field whose recorded source is not a well is served as before. So is a field with **no recorded
   source at all**, because no record says it draws on a well; but its opening is marked
   `WATER_SOURCE_NOT_ON_RECORD`: in the execute answer, in the log, and in the `limitations` of the
   run's as-applied truth. If it does draw on a well, its use reduces no share. The mark makes such
   openings countable; it does not stop them. See "Before enabling".
6. **Other ways in.** An `irrigation` *task* on a well field is refused: nothing would measure or
   settle it, and `manual_irrigation` already has its governed path. Phase 9's IoT dispatch route
   refuses `apply_irrigation` on a well field: it carries no authorization and no volume.
7. **Use that no budget row can take still counts.** Use above the share, on another aquifer, on a
   cancelled reservation, or read by the meter after settlement is one event on the reservation's
   append-only log (`aquifer_id`, `measured_m3` or `estimated_m3`, `counts_at`). `unbooked_automatic_use_m3` gives the
   part that neither the budget row nor a live reservation counts. The planning read and the
   reservation both subtract it (`_unbooked_use_m3`), and a later settlement takes it back to zero.
   A run that opened with **no reservation at all**, because the flag was off, has no such log. It
   needs no copy either: while the flag is on, the same function reads its as-applied record and
   subtracts the measured volume, or the planned one until it is measured, once per run and aquifer,
   in the period it opened in. When no assignment ties the field to a well, the well its season's
   capability graph names is used, as the gate that calls it a well field does. That is the newest
   graph made before the run ended: a graph made later says nothing about where the water came from.
   If every graph was made later, the first of them is used rather than counting the water nowhere.
   Its account says `AQUIFER_USE_WITHOUT_LIVE_RESERVATION` and names the
   aquifers it counted on. Such a run is never booked to the budget row.
8. **One proof for a later gate.** `automatic_reservation_blocker` answers, read only, whether this
   authorization's water is held right now for this field, device and whole duration, or names why
   not. A check just before the publish can call it. It takes the dispatch authorization id that
   decision-service returns with the claimed request, never an id from the command payload.
9. **One automatic dose per field at a time.** Two sealed runs can answer one deficit (ADR-0060):
   each has its own decision, plan and authorization, and each fits the share. A new reservation
   therefore takes a lock on the field and is refused (409, no command requested) when

   | The field's other automatic irrigation | Refusal |
   |---|---|
   | holds water for an opening nobody has recorded, or cannot say whether it opened | `AQUIFER_FIELD_WATER_ALREADY_HELD` |
   | opened, and its volume is booked in no balance; and no person has stated the field's balance since it ended | `AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED` |
   | was recorded or booked, or that balance was stated, after this decision was made | `AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED` |

   A command proven never to have run, and a run whose totalizer proved zero, are no dose. The
   first refusal ends when that opening is recorded or its reservation is cancelled. The second ends
   when the volume is booked, or when a person enters the field's depletion for that day or a later
   one after the run ended. The rule is the one every irrigation advice reads
   (`provisional_automatic_runs`), and the worker's own balance does not count. The third ends with a
   new decision.

   A field without a meter meets the second refusal after every automatic run, so each of the three
   says what a person can do. The answer's `detail` holds the reason as `code` and beside it
   `message_ar`, the plan of the run or opening, `since`, and the field. The second also holds
   `stated_before`: the balance a person entered for that day before the run ended. **The same figure
   entered again for the same day does not free the field** (ADR-0049): the ledger dates a balance by
   when its figure first appeared, because an outbox sends an entry again and nothing tells that from
   a person who repeats it. The route still answers `persisted: true`. The refusal names what does
   free the field: the same figure with a note in `decision` that differs from the stored one
   (`_NEW_BALANCE`), or the next day's depletion. An entry sent again repeats its note, so it still
   says nothing new. An empty note does not erase the stored one while the figure stays, or the first
   entry sent again would look new; a note goes when its figure does. The note must be one never sent
   before, so it should hold the time of the check: an older entry that an outbox sends late, after
   another figure or another note replaced it, is taken for a new one. An explicit time of the statement, stored as `created_at` and never
   moved back, would close that too; it needs a request field, a parameter of the ledger's write and
   a client that sends it, and is left for when a screen for the depletion exists.

   The second refusal does not ask when the decision was made, because its date says nothing here.
   A decision, its approval, its plan and its authorization all pass without anything naming water
   nobody measured: the recommendation route and the water bridge report `applied_water_status`,
   but the plan of an equipment command is not refused for it. So a decision made after such a run
   could still order the full deficit a second time.

   When the decision was made is the owner's `decided_at` (`decision_record.created_at`), returned
   with the plan state. **It is the time the row was inserted, not the time its data were read.** A
   recommendation computed before a run was booked and submitted after it carries the later time, and
   nothing here can tell. A decision within 60 seconds of the record counts as made before it, which
   covers two clocks and a short gap between reading and submitting, and no more. A decision dated
   more than 60 seconds ahead of the platform is refused as `AQUIFER_DECISION_DATED_IN_THE_FUTURE`:
   every comparison would take it for one that knows what is recorded later. Nothing recognises "the
   same deficit" as such: a second plan of ONE decision is refused after its first run too.
10. **A command refused before it was sent returns its water.** actuator-service can refuse a request
    it has claimed (device offline, stale telemetry, a kill switch, a valve already open, a CLOSE
    asked for later, too little of the window left, a risk or target it may not serve). No row of
    `device_commands_log` then exists; the `failed` receipt in decision-service is the only trace.
    The water returns when all of these hold:
    - the receipt says `nothing_sent`. actuator-service writes that only for a reason in its closed
      list `NOTHING_SENT_REASONS`, beside the code that refuses. `publish_outcome_unknown`,
      `command_id_conflict`, every `existing_*` and every reason not in the list keep the water held.
      A test reads the reasons out of the actuator's source and fails when one is not classified;
    - the actuator has no record of an OPEN of this plan. It commits that record before the broker is
      given the command, so a refusal on a retry never hides an OPEN sent by the first attempt.
      **`nothing_sent` speaks for its own attempt only and must never be relied on alone:** after a
      crash and a recovery it can stand in the receipt of an OPEN that the first attempt did send.
      The record is what protects the water;
    - the receipt is 60 seconds old, on decision-service's clock. A second actuator that claimed the
      same request may still be sending it. The actuator hands an OPEN to the broker within 45 seconds
      of the original claim (`OPEN_CLAIM_MAX_AGE_SEC`, `claim_too_old`). Decision reports the age of
      that persisted claim on every replay. The actuator anchors the remaining budget to its local
      monotonic time before asking Decision and keeps the earlier deadline on recheck. Retries and
      restarts leave the original deadline in force. It checks the budget before recording the OPEN
      and at the broker hand-off. Decision gives no claim after a receipt, so the settlement guard
      leaves 15 seconds of slack. A CLOSE has no such limit.

    The same is done for a request nobody claimed, and for one that was never created, once the
    plan's window has closed: decision-service then creates none and hands none over. The proof is
    read again under the authorization's lock. The sweep does this, and so does the next execute for
    the same field, which therefore does not wait for the sweep.
11. **What stays held is said.** The sweep's account lists every opening whose water is still held and
    for which something is wrong: its field, authorization and plan, since when, and why
    (`OPENING_NOT_ANSWERED:<state>`, `REFUSED_WITHOUT_PROOF:<reason>`, `REQUEST_<state>`,
    `RUN_NOT_SETTLED`). It is a warning in the log and an entry in the automation ledger, once until
    it changes, and the count `held` of the pass. An opening still inside its window whose answer may
    yet come is not listed. This needs `AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED`, like the sweep.

### 12. A person settles what no record can

`POST /api/v1/irrigation/executions/reconcile` takes a `held_water` statement beside the `run_id` it took
before: which plan, that the valve was checked and is closed, whether it had opened, how much flowed and
whether that is a meter's figure or an estimate, and a note.

| Statement | What happens to the water |
|---|---|
| it never opened | all of it returns to the share |
| it opened, meter read | that volume is booked, the rest returns; above what was held it is booked in full and flagged |
| it opened, no meter | an estimate is booked; it may not be below what was held, so it gives nothing back |

- **Who:** `irrigation:manage`, the farm of the field, and the `irrigation` specialty, whatever
  `SAHOOL_SPECIALTY_ENFORCE` says. One person, whose name stays on the reservation's own log.
- **When:** only once the reserved window is over: before that the command may still be sent or answered.
  And only with `AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED` on (`AUTOMATIC_IRRIGATION_SETTLEMENT_OFF`),
  because without it nothing reads what a device or a meter says afterwards. A statement that no water ran
  waits ten minutes more (`METER_BRACKET_STILL_OPEN`): the meter's reading after the window may contradict it.
- **"Never opened" is refused against a record:** when the device confirmed the opening
  (`DEVICE_CONFIRMED_THE_OPENING`), when its signed answer came after the deadline
  (`DEVICE_ANSWERED_AFTER_THE_DEADLINE`: any answer means the command arrived), and when the meter bound to
  that device ran in the reserved window (`METER_RAN_IN_THE_RESERVED_WINDOW`). The meter is read as ADR-0049
  reads it, up to 10 minutes before the window and after it: a rise between two readings in a row counts
  when any part of the window lies between them, and so does a fall, which is a meter that started again. A
  meter whose nearest reading lies more than 10 minutes outside the window proves nothing on that side.
- **What the record of a late answer does not cover.** The actuator keeps a late signed answer only while
  the command was still open in its log. When a list of the commands was read in between, the command was
  closed (`no_device_ack_before_deadline`, or `publication_unconfirmed` when it was still queued), and the answer is then refused by the actuator and not
  stored. "Never opened" is accepted after that, on the word of the person who looked at the valve.
- **It opened, and nothing flowed.** A meter's figure may be zero: the rise may be another irrigation's.
  When the valve's meter did run in the window the statement is still taken, because the person was there,
  but it is flagged `METER_RAN_IN_THE_RESERVED_WINDOW`, that stays on the reservation's log, and the field
  waits for a balance as after any other use. Only a statement of no water is held against the meter: a
  volume above zero is taken as the person read it. A volume below what was booked is refused
  (`STATED_LESS_THAN_WAS_MEASURED`).
- **Settled once.** Repeating the statement that settled the water answers the same; anything else is refused
  (`AQUIFER_SETTLEMENT_WRITTEN_ONCE`). While the water is still held, a figure above the share for example,
  a new statement replaces the last one, on the well too: a typing error does not stay on it.
- **What is learned later.** A run the device confirmed goes on being measured: what its meter shows above
  the statement is recorded beside it and counts against the share, for a sealed run as soon as the
  openings measured so far exceed it. **A command that expired without a confirmed answer is not looked at
  again**: an answer or a reading that reaches the platform after the statement changes nothing by itself.
- **The field still waits for its balance.** Nothing booked this water on the field, so the next automatic
  opening is refused until a person states the depletion after the statement, and until a decision is made
  after that. "Never opened" does not ask for it. A mistyped figure that was stated first does, whatever
  is stated after it.
- **For a sealed run (ADR-0060)** the statement covers all its openings together.

Not `verify-outcome`: it needs a receipt, which an opening lost with its actuator never has, and it
writes what learning reads as an outcome. Limits: there is no screen yet; water that came from another
well than the reserved one stays held (`held_source_changed`), and so does a figure above the aquifer's
share (`pending_share_exceeded`) until the share allows it and the person states it again.

## Before enabling

Run both as a role that sees every tenant, and settle what they list first.

1. **Fields with a valve and no recorded water source.** Each opens without a reservation (§5).
   Record its source, a well or not. `valid_from` must be before any opening made without a
   reservation, not the moment of recording: its water counts on the well the field drew on then.
   A field whose season has a capability graph with a well is refused, not opened, until then.

   ```sql
   SELECT f.tenant_id, f.field_id, f.name
     FROM fields f
    WHERE EXISTS (SELECT 1 FROM iot_devices d
                   WHERE d.tenant_id = f.tenant_id AND d.field_id = f.field_id AND d.type = 'actuator')
      AND NOT EXISTS (SELECT 1 FROM field_irrigation_source_assignments a
                       WHERE a.tenant_id = f.tenant_id AND a.field_id = f.field_id
                         AND a.status = 'active' AND a.valid_from <= now()
                         AND (a.valid_to IS NULL OR a.valid_to > now()))
    ORDER BY 1, 2;
   ```

   After enabling, the openings themselves:

   ```sql
   SELECT tenant_id, run_id, snapshot ->> 'field_id' AS field_id, created_at
     FROM canonical_as_applied_irrigation_truths
    WHERE limitations ? 'WATER_SOURCE_NOT_ON_RECORD' ORDER BY created_at;
   ```

2. **Openings in flight without a reservation.** Their water counts from the moment the sweep
   records the run (§7). Until then nothing here knows its volume, so enable when this is empty, and
   when decision-service holds no queued irrigation request.

   ```sql
   SELECT l.tenant_id, l.log_id, l.command_id, l.device_id, l.status, l.delivery_state,
          l.delivery_reason, COALESCE(l.queued_at, l.sent_at) AS asked_at
     FROM device_commands_log l
    WHERE l.triggered_by = 'decision_dispatch'
      AND lower(btrim(l.command)) IN ('irrigate', 'on', 'open', 'open_valve', 'start', 'start_irrigation')
      AND COALESCE(l.delivery_state, '') NOT IN ('simulated', 'device_rejected')
      AND NOT COALESCE(l.delivery_state = 'publish_failed'
                       AND l.delivery_reason = 'not_handed_to_broker', false)
      AND NOT (l.delivery_state IS NULL AND l.status IN ('failed', 'rejected', 'blocked'))
      AND COALESCE(l.queued_at, l.sent_at) > now() - interval '7 days'
      AND NOT EXISTS (SELECT 1 FROM as_applied_irrigation_runs r
                       WHERE r.tenant_id = l.tenant_id
                         AND r.execution_plan_id = l.payload ->> 'execution_plan_id');
   ```

   Acknowledged rows leave this list when the sweep records them. `expired`, `publish_failed` and
   untracked rows never do: the device did not say whether it opened. Read the field's meter over
   that time. If nothing flowed, the row can be left. If water flowed, no reservation path counts it,
   so ask for a new approved budget version that is lower by the metered volume. Rows leave by themselves after seven days;
   that ends the listing, not the question.

After enabling, the sweep names the water still held (§11). The same from the database, for water
held past its window, which also keeps its field from a new automatic run (§9):

```sql
SELECT r.tenant_id, r.reservation_id, r.execution_ref_id AS dispatch_authorization_id, r.state,
       upper(r.active_interval) AS window_ended, e.payload ->> 'field_id' AS field_id
  FROM irrigation_resource_reservations r
  JOIN irrigation_resource_reservation_events e
    ON e.tenant_id = r.tenant_id AND e.reservation_id = r.reservation_id
   AND e.event_type = 'reserved' AND e.payload ->> 'attempt_state' = 'requested'
 WHERE r.execution_ref_type = 'execution_request' AND r.state IN ('reserved', 'active')
   AND upper(r.active_interval) < now()
 ORDER BY window_ended;
```

**A CLOSE confirmed too late leaves the run held, even with a good meter reading.** The CLOSE that
ends a run is one the device confirms within 60 minutes of confirming the OPEN: the longest opening
time (30 minutes, whatever this opening asked for) and 30 more. One sent later, for example after
actuator-service was down and restarted, ends nothing on record. The sweep then answers `unsettled`,
`NO_DEVICE_CONFIRMED_CLOSE`: the well's share stays reduced by the planned volume, not the metered
one, and the field's next automatic opening is refused as `AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED`.
Neither ends by waiting. A person who reads the meter and enters the field's depletion frees the
field (§9); the planned volume stays held on the well until someone settles it (§12). The 60 minutes count from the confirmed OPEN, not from the outage: after a 30-minute opening, an
outage of just over 30 minutes is enough. So run the query above after any outage in which a CLOSE may
have been confirmed more than 60 minutes after its OPEN, and do it once the plan's window has ended:
without a recorded CLOSE the run counts as ended only then, so before that the query lists nothing
and a depletion entry does not free the field.

Age releases none of them. A person settles one by stating what they found (§12).

The other preconditions are in `.env.example`.

## Alternatives considered

- **Reserve inside decision-service.** Rejected. The budget and the reservation tables belong to the
  platform; this would be a second reservation path or a cross-service write.
- **Create the request, then reserve.** Rejected. The actuator polls the queue, so a valve could open
  before the reservation, and a refusal would then need a recall.
- **Hold the transaction open during the owner call.** Rejected. A slow decision-service would hold
  the aquifer lock and pool connections, and a lost answer would still be ambiguous.
- **Release on any error.** Rejected. A timeout may have created the request; the valve would then
  open without water held.
- **A new `execution_ref_type` or an outbox table for attempts (v321).** Not needed. v195 already
  accepts `execution_request`, and its append-only events record each attempt.
- **Send the reservation id to decision-service.** Not needed. The authorization id is already the
  link, and the request digest and its idempotency stay untouched.
- **Refuse to enable while openings without a reservation are in flight.** Not needed for runs that
  are recorded: their as-applied record is an honest place to count them from. The gap that remains,
  an opening not recorded yet, is the second query above.
- **Copy an unreserved run's use into the reservation log.** Rejected. The log requires a
  reservation, so it would need a made-up one or a migration.
- **Correct or top up a settled reservation.** v298 forbids it: its trigger refuses any second write
  of a settlement. Changing that needs a migration and an owner decision, so a later reading is
  recorded beside the settled figure and never replaces it.
- **Take the volume from the command's `amount_mm`.** Rejected. It comes from the request body.
- **Reserve from `max_duration_sec` when a plan has no depth.** Rejected for now. It needs a proven
  flow per valve; the safe default is a refusal.

## Consequences and what remains

- **Order of rollout.** decision-service first: without its full plan state (ADR-0049's wiring
  change) every open on a well field answers `AQUIFER_PLAN_STATE_INCOMPLETE`. Then actuator-service
  and the platform, in either order: until the actuator marks its refusals, or the owner returns
  them, a refused command keeps its water held (§10), which is safe and visible.
- **With the flag off** nothing is reserved. Settlement of runs goes on, and reservations made
  earlier are still settled and released; where none exists or the table cannot be read, the sweep
  skips that part.
- **An aquifer has one budget row at a time** (v293). A second well of the same aquifer has no row
  of its own, so automatic irrigation from it is refused, and an earlier unreserved run from it alone
  is flagged but counted nowhere.
- **Commands must name their plan.** `payload.execution_plan_id` is required on a well field, because
  the as-applied producer attributes water by it. PR #2017 makes actuator-service record it.
- **One lost acknowledgement stops the field's automatic irrigation** on a well until a person
  settles it (§9, first row; §12). The owner may prefer another rule.
- **One unmeasured run stops it too** (§9, second row), until its volume is booked or a person
  enters the field's depletion. A field without a meter or flow sensor therefore needs a person
  after every automatic run.
- **What §9 does not see.** Fields that draw on no well take no reservation, so nothing here stops
  their second dose. Neither does it look at manual runs, at a command sent while the flag was off
  and not recorded yet (query 2), or whether the daily ledger row the decision read already held
  the last run. A decision submitted late on old data passes (§9, `decided_at`). The runner of ADR-0060 must check these for itself.
- **ADR-0060's sealed run reserves its approved gross target.** A well reservation reads
  `target_volume_m3` from the owner's approved, bound `automatic_irrigation` plan. This keeps
  the margin lost to whole-second rounding in `planned_volume_m3`. The reader checks the tenant,
  field, season, actuator, window and registered area before holding or reusing water. A mixed
  depth and signed-volume contract is refused. The owner still refuses execution with
  `automatic_run_has_no_runner`, which cancels a definite, unambiguous hold (§9 still applies).
- **Zone plans stay held.** The sweep records only whole-field plans (`PLAN_ZONE_AREA_UNKNOWN`), so a
  well field's zone plan reserves for the whole field and is never settled by itself.
- **Water stays held on doubt.** A crashed execute nobody repeats, `publish_failed`, `expired`, provisional and above-share
  runs, and runs whose field changed wells, keep the share reduced until reconciled. No reconciliation route is added here (ADR-0046 leaves the same
  open).
- **A held run is retried for seven days.** After that the sweep asks again only about booked or
  verified water; a run with no accepted measurement keeps its reservation and waits for a person.
- **One new platform module, by an exception that ends on 2027-02-28.** The owner approved keeping
  `irrigation_automatic_reservation.py` in the platform until then, on 2026-12-24 at 16:50 UTC:
  «نعم أوافق على إبقاء وحدة الحجز وعلى قبول ADR-0057», as the coordinating session relayed it; its
  question named this module and this date. That approval covered the exception alone, and nothing
  is switched on or deployed by it. `platform_shrink_ratchet.json` lists the
  exception, and its guard fails after that date. The module writes the platform's own
  reservation tables inside its transaction. Two ways around it were looked at. Removing an unused
  module does not help: the ratchet forbids compensation. Pasting these 1,800 lines into
  `irrigation_authoritative_reservation.py` would satisfy the check, but the platform would grow by
  the same logic with nothing left to show it.
  The number of platform modules is a separate guard and is not raised: it stays at 689, because the
  dispatch relay's 71-line mapper moved, unchanged, into the relay worker, which alone called it.
- **A plan made from a ledger proposal may not ask for more than the deficit it was proposed from.**
  Its `max_irrigation_mm` (or `max_amount_mm`; the tighter one counts) is compared with the
  decision's `recommended_irrigation_mm` when the plan is made, before the reservation and again
  before the opening. That is the smaller of the stored version's deficit and its depletion less
  RAW: the shown deficit is rounded and can be 0.006 mm more. A plan without a limit, or a version
  without all four depths, is refused. A plan to stop, a device's CLOSE and a
  task under a plan to stop are never asked: neither about the depth, nor whether the row still
  stands, nor as the opening of their day. Such a task may name no opening command; its free text is
  for the person who reads it. The deficit is a NET depth and the reservation reads the limit as
  GROSS water, so such a plan gives less than the field needs by the irrigation efficiency: the ledger's
  decision carries none. Left for the owner to decide.
- **Outside this gate.** actuator-service's own `POST /v1/command` and automation rules publish
  without an authorization. Both are off by default (`FEATURE_MANUAL_ACTUATOR_COMMANDS`,
  `FEATURE_AUTOMATION_RULES_ACTUATION`); switching either on for a well field bypasses the
  reservation. So would a holder of the decision-service token calling its execute endpoint directly.
- **Not proven here.** No real device, meter or aquifer budget was used. The live tests use
  PostgreSQL with synthetic, clearly labelled budgets and device rows.
