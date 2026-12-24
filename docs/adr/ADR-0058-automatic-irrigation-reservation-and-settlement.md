# ADR-0058 — Automatic irrigation holds its aquifer water before the command and settles it by the as-applied record

- **Status:** Proposed. It applies owner DECISION-01 (ADR-0046) to the automatic path. It is not
  accepted until the owner approves it, it is merged, and a lab receipt covers the resulting tree.
- **Date:** 2026-12-24
- **Scope:** `services/sahool-platform/api/irrigation_automatic_reservation.py` (new) and
  `api/irrigation_authoritative_reservation.py` (the steps the manual path already did around the
  authority, now shared). One call each from the execute route in `api/routers/decision_review.py`,
  from `record_automatic_irrigation_as_applied` and from the Phase 9 dispatch route; two from
  ADR-0049's sweep. No new route, table, column or migration.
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
   and approved depth come from the owner's plan; the volume is that depth over `fields.area_ha`.
   Nothing is taken from the browser body.
2. **Same authority, same tables.** Rows carry `execution_ref_type='execution_request'` and the
   dispatch authorization id. The request's own id does not exist until the reservation is committed,
   and decision-service allows one request per authorization, so the authorization is the stable key.
3. **The owner's answer decides.**

   | Answer | Reservation |
   |---|---|
   | created or replayed | held |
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
   | `simulated` or `device_rejected`, and no other OPEN of the plan | released |
   | `publish_failed`, `expired`, no record | held: none of these proves the valve stayed closed |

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
   in the period it opened in. Its account says `AQUIFER_USE_WITHOUT_LIVE_RESERVATION` and names the
   aquifers it counted on. Such a run is never booked to the budget row.
8. **One proof for a later gate.** `automatic_reservation_blocker` answers, read only, whether this
   authorization's water is held right now for this field, device and whole duration, or names why
   not. A check just before the publish can call it. It takes the dispatch authorization id that
   decision-service returns with the claimed request, never an id from the command payload.

## Before enabling

Run both as a role that sees every tenant, and settle what they list first.

1. **Fields with a valve and no recorded water source.** Each opens without a reservation (§5).
   Record its source, a well or not.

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
   SELECT l.tenant_id, l.command_id, l.device_id, l.delivery_state, l.queued_at
     FROM device_commands_log l
    WHERE l.triggered_by = 'decision_dispatch'
      AND lower(btrim(l.command)) IN ('irrigate', 'on', 'open', 'open_valve', 'start', 'start_irrigation')
      AND l.delivery_state NOT IN ('simulated', 'device_rejected')
      AND l.queued_at > now() - interval '7 days'
      AND NOT EXISTS (SELECT 1 FROM as_applied_irrigation_runs r
                       WHERE r.tenant_id = l.tenant_id
                         AND r.execution_plan_id = l.payload ->> 'execution_plan_id');
   ```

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

- **Order of rollout.** This depends on the wiring change of ADR-0049, in which decision-service
  returns the full plan state. Without it every open on a well field answers
  `AQUIFER_PLAN_STATE_INCOMPLETE`.
- **With the flag off** nothing is reserved. Settlement of runs goes on, and reservations made
  earlier are still settled and released; where none exists or the table cannot be read, the sweep
  skips that part.
- **An aquifer has one budget row at a time** (v293). A second well of the same aquifer has no row
  of its own, so automatic irrigation from it is refused, and an earlier unreserved run from it alone
  is flagged but counted nowhere.
- **Commands must name their plan.** `payload.execution_plan_id` is required on a well field, because
  the as-applied producer attributes water by it. PR #2017 makes actuator-service record it.
- **Zone plans stay held.** The sweep records only whole-field plans (`PLAN_ZONE_AREA_UNKNOWN`), so a
  well field's zone plan reserves for the whole field and is never settled by itself.
- **Water stays held on doubt.** A crashed execute nobody repeats, `publish_failed`, `expired`, provisional and above-share
  runs, and runs whose field changed wells, keep the share reduced until reconciled. No reconciliation route is added here (ADR-0046 leaves the same
  open).
- **A held run is retried for seven days.** After that the sweep asks again only about booked or
  verified water; a run with no accepted measurement keeps its reservation and waits for a person.
- **One new platform module.** `platform_shrink_ratchet.json` lists it as a dated identity
  exception, pending the owner: it writes the platform's own reservation tables inside its
  transaction.
- **Outside this gate.** actuator-service's own `POST /v1/command` and automation rules publish
  without an authorization. Both are off by default (`FEATURE_MANUAL_ACTUATOR_COMMANDS`,
  `FEATURE_AUTOMATION_RULES_ACTUATION`); switching either on for a well field bypasses the
  reservation. So would a holder of the decision-service token calling its execute endpoint directly.
- **Not proven here.** No real device, meter or aquifer budget was used. The live tests use
  PostgreSQL with synthetic, clearly labelled budgets and device rows.
