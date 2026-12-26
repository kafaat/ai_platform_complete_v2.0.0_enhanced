# ADR-0046 — Manual irrigation reserves water in advance and settles by measured use (DECISION-01)

- **Status:** Accepted in principle by the owner (DECISION-01, 2026-12-23). This implementation is
  a candidate. It is not accepted until it is merged and a lab receipt covers the resulting tree.
- **Date:** 2026-12-23
- **Scope:** `services/sahool-platform/api/irrigation_manual_execution.py` (the DECISION-01
  section) and the manual-execution routes in `services/sahool-platform/api/routers/irrigation_engineering.py`.
  No new route, service, table, column or migration.
- **Origin:** branch `claude/manual-irrigation-reservation-20261223`, from `main` at `4acde0a9`.
  Gaps: `IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01`, `AQUIFER-RESERVATION-UNSETTLED-EXIT-01`,
  `IRRIGATION-MANUAL-READBACK-LACKS-HYDRAULIC-TARGET-AND-BUDGET-DIGEST-01`.

## Context

Automatic irrigation reserves capacity and the shared-aquifer share through one governed entry
point, `reserve_authoritative_intent`. That entry point runs the activation gate, the hydraulic
capacity admission and the aquifer budget resolver under the aquifer advisory lock. Settlement goes
through `settle_aquifer_reservation`, and v298 books the proven use into the budget in the same
statement.

Manual irrigation used none of this. A manual start on a well field was refused with
`AQUIFER_MANUAL_RESERVATION_REQUIRED`, because no reservation path existed for it. The lab's Farm180
harness (`FARMLAND_REQUIRE_MANUAL_AQUIFER_HOLD`) checks that refusal.

Owner decision DECISION-01 (2026-12-23):

- Manual irrigation reserves water in advance through the same reservation authority as automatic
  irrigation.
- It records the measured consumption, settles it and releases the remainder.
- An overrun records the real consumption and shows the violation.
- Cancelling releases the reservation.
- After a lost connection, the reservation stays held until reconciliation.
- Missing measurements leave the settlement unconfirmed.
- A replayed receipt never debits twice.
- An emergency is a documented exception that is reconciled later.
- Expiry never drops real consumption from the record.
- No parallel reservation path or water ledger is built.

## Decision

| Step | What happens |
|---|---|
| approve (well field) | `reserve_manual_execution` calls `reserve_authoritative_intent`. The field's hydraulic target comes from its single live `irrigation_target_bindings` row. The planned volume is spread over the remaining approved window `[max(now, valid_from), valid_until)`, and the flow is rounded up to the column's precision. The execution port writes no outbox intent, because manual work is not a machine dispatch. If the reservation is refused, the approval is refused. |
| start (well field) | `activate_manual_reservation` moves the aquifer-charged reservation from `reserved` to `active`. With no reservation, the start is refused with `AQUIFER_MANUAL_RESERVATION_REQUIRED` (unchanged for the lab harness). If any row of the reservation is no longer `reserved` (expired, cancelled or released), the start is refused with `AQUIFER_MANUAL_RESERVATION_NOT_LIVE` and nothing is activated. A closed window gives `AQUIFER_MANUAL_RESERVATION_LAPSED`. If the field is no longer on a well at start but still holds a live reservation, the start is refused with `AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED` rather than run without activating it, emergency or not. The same refusal applies when the field now draws on a well of another aquifer, or its aquifer cannot be identified. That check follows the reservation lock and holds the field's assignment until commit, so a reassignment cannot slip in between. Cancelling before the start then releases the reservation, and the release reason is recorded on the event. A budget revoked after the approval does not change the aquifer, so that start still goes ahead. |
| start with `emergency_reason` | The start goes ahead without a reservation and is recorded on the start event as `AQUIFER_EMERGENCY_UNRESERVED_START`, with the aquifer the field draws on now (`shared_resource_id`), its well sources and the planned volume. If the approval's reservation is still held on another aquifer, it is released there, because nothing will be drawn on it. The reason is stripped first; a blank one is refused (422). |
| confirm, measured volume | `settle_aquifer_reservation` books the volume and releases the reservation, so the unused remainder returns to the share. Use above the reservation is booked in full and flagged `MANUAL_USE_EXCEEDED_RESERVATION`. |
| confirm, use above the share | v170 refuses the booking. The confirmation is still recorded. The reservation stays `active` and counted, and the measured volume goes on the append-only confirm event flagged `AQUIFER_SHARE_EXCEEDED` (`pending_share_exceeded`). The part above the reservation is subtracted from the share as unbooked use (below). |
| confirm, estimate only | `provisional_unconfirmed`: nothing is booked and the reservation stays held. |
| confirm replayed | The route refuses a second confirmation, and the settlement step returns `replayed` without writing. |
| cancel before start | The reservations are cancelled. |
| cancel after start | Refused with `AQUIFER_MANUAL_SETTLEMENT_REQUIRED` whenever the execution holds any reservation rows, whatever their state, and after any emergency start. The water was drawn, so the operator confirms the measured use instead. This applies to an emergency start too, even though it holds no reservation: the stopped emergency execution leaves only through confirmation, which records its use as `exception_unreserved_pending_reconciliation`. The alternative, a cancellation that records the use as needing reconciliation, was not chosen: it would give the same water two exits with two meanings. |
| confirm, emergency over a reservation that was not activated | If the reservation is still `reserved` (lapsed), the result is `exception_unactivated_pending_reconciliation` with `reservation_held: true`. If it was cancelled or expired, the result is `exception_unreserved_pending_reconciliation` with `reservation_held: false`. Both name the `reservation_state` and are flagged `AQUIFER_EMERGENCY_UNRESERVED_USE`. |
| confirm, plan or window changed since the start | The use is recorded, settled as above and flagged; see the violation table. |
| confirm, reported times that contradict the recorded run | Refused with `EXECUTED_TIMES_CONTRADICT_RECORDED_RUN` (409), to be corrected and sent again. The reported run must lie inside the recorded start and stop, within 15 minutes on each side. |
| confirm, interruptions that swallow the run | Refused (422, `INTERRUPTIONS_EXCEED_RUNTIME`) when longer than the run, or as long as the run with a measured flow. It used to settle as a proven 0. |
| confirm, non-finite measurement | A meter reading, flow or volume of ±inf or NaN is refused at the request boundary (422). It used to pass the bounds and fail in PostgreSQL with a 500. |
| confirm, settlement fault | The confirmation is still recorded. The fault is returned in the response and recorded on the confirm event as `settlement_refused` with its reason and volume, and the reservation stays counted. |
| lost connection | The reservation stays `active`. Budgeted rows are never expired, and `held_for_reconciliation` lists them. |

The reservation rows are linked to the execution by `execution_ref_type='manual_execution'` and
`execution_ref_id=<execution_id>`. The evidence for each step goes on the execution's append-only
event (`water_reservation`, `aquifer_settlement`). The confirm response returns
`aquifer_settlement`. That value is not part of the as-applied digest and is not stored in
`as_applied`.

### A plan that no longer matches

`approved_plan_violations` names every difference between the live plan and the execution. A start
is refused by any of them. A confirm records real water, so a change made after a legal start is
recorded instead: in the answer (`plan_violations`) and on the confirm event
(`plan_recheck.violations`). The later outcome record then says `outside_the_approval`, never
"executed as approved". A name missing from `CONFIRM_RECORDED_VIOLATIONS` refuses.

| Violation | start | confirm | Why at confirm |
|---|---|---|---|
| `APPROVED_PLAN_RECHECK_UNAVAILABLE` | refuse | refuse, retry | decision-service was not reached; nothing is proven |
| `APPROVED_PLAN_STATE_NOT_AUTHORITATIVE` | refuse | refuse, retry | the answer is not the owner's |
| `APPROVED_PLAN_NOT_FOUND` | refuse | refuse, retry | the plan's identity cannot be proven |
| `APPROVED_PLAN_IDENTITY_MISMATCH` | refuse | refuse | another plan |
| `APPROVED_DECISION_IDENTITY_MISMATCH` | refuse | refuse | another decision |
| `APPROVED_PLAN_DIGEST_CHANGED` | refuse | record | same plan and decision, edited after the start checked its digest |
| `APPROVAL_WITHDRAWN` | refuse | record | DECISION-01: a withdrawal does not undraw water |
| `APPROVED_DECISION_VERSION_CHANGED` | refuse | record | same |
| `APPROVED_PLAN_NOT_BOUND` | refuse | record | same |
| `APPROVED_PLAN_OPERATION_MISMATCH` | refuse | record | the start proved it was manual irrigation |
| `APPROVED_PLAN_STATE_MISMATCH` | refuse | record | the plan was closed or cancelled after the start |
| `APPROVED_PLAN_WINDOW_UNVERIFIED` | refuse | record | the owner's window became unreadable after the start |
| `APPROVED_PLAN_WINDOW_MISMATCH` | refuse | record | the owner's window moved after the start |
| `EXECUTED_OUTSIDE_APPROVED_WINDOW` | n/a | record | the run overran its window; its times must still match the recorded run |
| `EXECUTION_WINDOW_EXPIRED`, `EXECUTION_WINDOW_NOT_OPEN` | refuse, also in an emergency | n/a | |
| `EXECUTION_WINDOW_UNKNOWN`, `EXECUTED_TIMES_REQUIRED` | n/a | refuse | incomplete input; the columns and the request require them |
| `EXECUTED_TIMES_CONTRADICT_RECORDED_RUN` | n/a | refuse, correct | a typing error must not be booked |
| the advice behind the decision, by its own reason (`field_changed_since_advice`, `receipt_expired`, ...) | refuse, and at creating and approving too | record | ADR-0055: the water ran, whatever became of the advice |
| `advice_field_check_unavailable` | refuse (503), and at creating and approving too | record | nobody could compare the field |

### Real use that is not booked

v170 forbids a booked use above the share, and an emergency run holds no reservation to settle.
That water is still gone. `remaining_aquifer_allocation` and `aquifer_period_budget_resolver` (under
the aquifer lock) therefore also subtract the unbooked use on the manual runs' append-only events,
and the view reports it as `unbooked_use_m3`:

- A run counts in the quota period that contains its recorded start, on the aquifer that start
  names. If the aquifer was not known then, it counts against the budget of the well it names.
- While its reservation is held, only the part above the reservation counts. Once a settlement
  books the run, nothing does.
- An emergency run counts its planned volume until it is confirmed, and also when the confirmation
  has no volume evidence. A declared or estimated volume counts as stated; it is never booked.
- The remaining share is never below 0; the shortfall is `deficit_m3`. `budget_digest` identifies
  the budget version and does not change with use. The view's own `digest` does.
- A volume that cannot be read as a finite, non-negative number fails closed: the planning read
  reports no budget and the approval is refused (`AQUIFER_UNBOOKED_USE_UNVERIFIED`).

## Alternatives considered

- **Reserve at start instead of approve.** Rejected. Reserving at start would let an approved plan
  wait with no water behind it. It would also change the lab's negative control: a bare start would
  reserve instead of being refused.
- **A separate manual reservation table or ledger.** Rejected. DECISION-01 forbids it, the platform
  shrink ratchet forbids new platform domain tables, and it would duplicate the v298 guarantees.
- **Book use above the share by relaxing v170, or book it capped at the share.** Rejected. Relaxing
  v170 removes a guard. Capping writes a settled value that is not the measured value. The chosen
  record keeps the measured volume on the append-only event, keeps the share held and flags it for
  the owner.
- **Settle an estimate as proven use.** Rejected by DECISION-01: an estimate is never recorded as
  measured.
- **Use the dispatch outbox port.** Rejected. It would create a machine `execution_request` for
  work that a person does by hand.

## Consequences and what remains

- **Exact-fit plans are refused.** The reserved flow is rounded up to the column's precision (1e-4 m³/h), so the reserved volume is slightly above the plan. A plan exactly equal to the remaining share is therefore refused (`PERIOD_VOLUME_EXCEEDED`). This is fail-safe: the share is never over-committed, and a plan a fraction of a cubic metre smaller fits.

- **Budget digest at approval.** The manual plan readback does not carry the planned aquifer budget
  digest yet. When the request does not supply `aquifer_budget_digest`, the current approved budget
  is read at reservation and recorded as `read_at_reservation`. The resolver still re-verifies that
  digest under the aquifer lock.
- **No settlement path for some reservations.** There is none yet for a provisional (estimated)
  reservation, a `pending_share_exceeded` one or an emergency unreserved use. The first two stay
  held. An emergency use usually holds no reservation: it is not held but subtracted as unbooked
  use. All three therefore keep reducing the share until the end of their quota period, and none is
  carried into the next period's share. The owner still has to design their reconciliation, which
  probably needs a route, and the route budget leaves no room for one. That design must also end the
  subtraction for a run it books without a reservation.
- **Non-well fields.** These are unchanged: they make no hydraulic reservation.
- **Unplanned emergencies.** Irrigation with no approved plan at all has no create path.
- **Open: an emergency on an exhausted share.** The approval is refused first
  (`PERIOD_VOLUME_EXCEEDED`), so the execution never reaches the start where the emergency reason is
  given.
- **Open: no correction after a confirmation.** A confirmed volume is final. A wrong reading that
  passes the checks above cannot be corrected.
- **Open: no source assignment, no quality check.** The water-quality gate reads the field's assigned
  sources. A field with none is not checked.
- **Open: a connection is held across the decision-service call.** Start and confirm keep their
  transaction and row lock while they wait for it.
- **Open: farm scope.** With farm scope on, a manager without a grant for the farm can still approve
  and start a manual execution.
- **Automatic irrigation.** The unbooked-use read covers manual runs only. When automatic irrigation
  settles through the same authority, its unbooked use needs the same treatment.
