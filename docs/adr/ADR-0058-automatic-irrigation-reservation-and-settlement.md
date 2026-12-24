# ADR-0058 — Automatic irrigation holds its aquifer water before the command and settles it by the as-applied record

- **Status:** Proposed. It applies owner DECISION-01 (ADR-0046) to the automatic path. It is not
  accepted until the owner approves it, it is merged, and a lab receipt covers the resulting tree.
- **Date:** 2026-12-24
- **Scope:** `services/sahool-platform/api/irrigation_automatic_reservation.py` (new) and
  `api/irrigation_execution_reservation.py` (new: what the manual path already did, extracted). One call each from
  the execute route in `api/routers/decision_review.py`, from `record_automatic_irrigation_as_applied`
  and from the Phase 9 dispatch route. `services/decision-service` returns more of a plan it already
  stores. No new route, table, column or migration.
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
   | the field no longer drew on the reserved well during the run | held, `AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION`; nothing booked to the reserved aquifer, and the use counts against the other one, as planned until it is measured |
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
   is recognised before any read and never enters this code. A field with no well is served as before.
6. **Other ways in.** An `irrigation` *task* on a well field is refused: nothing would measure or
   settle it, and `manual_irrigation` already has its governed path. Phase 9's IoT dispatch route
   refuses `apply_irrigation` on a well field: it carries no authorization and no volume.
7. **Use that no budget row can take still counts.** Use above the share, on another aquifer, on a
   cancelled reservation, or read by the meter after settlement is one event on the reservation's
   append-only log (`aquifer_id`, `measured_m3` or `estimated_m3`, `counts_at`). `unbooked_automatic_use_m3` gives the
   part that neither the budget row nor a live reservation counts. The planning read and the
   reservation both subtract it (`_unbooked_use_m3`), and a later settlement takes it back to zero.
8. **One proof for a later gate.** `automatic_reservation_blocker` answers, read only, whether this
   authorization's water is held right now for this field, device and whole duration, or names why
   not. A check just before the publish can call it. It takes the dispatch authorization id that
   decision-service returns with the claimed request, never an id from the command payload.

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
- **Correct or top up a settled reservation.** v298 forbids it: its trigger refuses any second write
  of a settlement. Changing that needs a migration and an owner decision, so a later reading is
  recorded beside the settled figure and never replaces it.
- **Take the volume from the command's `amount_mm`.** Rejected. It comes from the request body.
- **Reserve from `max_duration_sec` when a plan has no depth.** Rejected for now. It needs a proven
  flow per valve; the safe default is a refusal.

## Consequences and what remains

- **Order of rollout.** Deploy decision-service first: without the wider plan state every open on a
  well field answers `AQUIFER_PLAN_STATE_INCOMPLETE`. The other preconditions are in `.env.example`.
- **Commands must name their plan.** `payload.execution_plan_id` is required on a well field, because
  the as-applied producer attributes water by it. PR #2017 makes actuator-service record it.
- **Zone plans stay held.** The sweep records only whole-field plans (`PLAN_ZONE_AREA_UNKNOWN`), so a
  well field's zone plan reserves for the whole field and is never settled by itself.
- **Water stays held on doubt.** A crashed execute nobody repeats, `publish_failed`, `expired`, provisional and above-share
  runs, and runs whose field changed wells, keep the share reduced until reconciled. No reconciliation route is added here (ADR-0046 leaves the same
  open).
- **A held run is retried for seven days.** After that the sweep asks again only about booked or
  verified water; a run with no accepted measurement keeps its reservation and waits for a person.
- **Two new platform modules.** `platform_shrink_ratchet.json` lists each as a dated identity
  exception: they write the platform's own reservation tables inside its transaction.
- **Outside this gate.** actuator-service's own `POST /v1/command` and automation rules publish
  without an authorization. Both are off by default (`FEATURE_MANUAL_ACTUATOR_COMMANDS`,
  `FEATURE_AUTOMATION_RULES_ACTUATION`); switching either on for a well field bypasses the
  reservation. So would a holder of the decision-service token calling its execute endpoint directly.
- **Not proven here.** No real device, meter or aquifer budget was used. The live tests use
  PostgreSQL with synthetic, clearly labelled budgets and device rows.
