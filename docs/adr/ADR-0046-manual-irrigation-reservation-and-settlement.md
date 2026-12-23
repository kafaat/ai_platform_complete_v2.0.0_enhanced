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
| start (well field) | `activate_manual_reservation` moves the aquifer-charged reservation from `reserved` to `active`. With no reservation, the start is refused with `AQUIFER_MANUAL_RESERVATION_REQUIRED` (unchanged for the lab harness). If any row of the reservation is no longer `reserved` (expired, cancelled or released), the start is refused with `AQUIFER_MANUAL_RESERVATION_NOT_LIVE` and nothing is activated. A closed window gives `AQUIFER_MANUAL_RESERVATION_LAPSED`. If the field is no longer on a well at start but still holds a live reservation, the start is refused with `AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED` rather than run without activating it. Cancelling before the start then releases it, and the release reason is recorded on the event. |
| start with `emergency_reason` | The start goes ahead without a reservation and is recorded on the start event as `AQUIFER_EMERGENCY_UNRESERVED_START`. |
| confirm, measured volume | `settle_aquifer_reservation` books the volume and releases the reservation, so the unused remainder returns to the share. Use above the reservation is booked in full and flagged `MANUAL_USE_EXCEEDED_RESERVATION`. |
| confirm, use above the share | v170 refuses the booking. The confirmation is still recorded. The reservation stays `active` and counted, and the measured volume goes on the append-only confirm event flagged `AQUIFER_SHARE_EXCEEDED` (`pending_share_exceeded`). |
| confirm, estimate only | `provisional_unconfirmed`: nothing is booked and the reservation stays held. |
| confirm replayed | The route refuses a second confirmation, and the settlement step returns `replayed` without writing. |
| cancel before start | The reservations are cancelled. |
| cancel after start | Refused with `AQUIFER_MANUAL_SETTLEMENT_REQUIRED` whenever the execution holds any reservation rows, whatever their state, and after any emergency start. The water was drawn, so the operator confirms the measured use instead. This applies to an emergency start too, even though it holds no reservation: the stopped emergency execution leaves only through confirmation, which records its use as `exception_unreserved_pending_reconciliation`. The alternative, a cancellation that records the use as needing reconciliation, was not chosen: it would give the same water two exits with two meanings. |
| confirm, emergency over a reservation that was not activated | If the reservation is still `reserved` (lapsed), the result is `exception_unactivated_pending_reconciliation` with `reservation_held: true`. If it was cancelled or expired, the result is `exception_unreserved_pending_reconciliation` with `reservation_held: false`. Both name the `reservation_state` and are flagged `AQUIFER_EMERGENCY_UNRESERVED_USE`. |
| confirm, non-finite measurement | A meter reading, flow or volume of ±inf or NaN is refused at the request boundary (422). It used to pass the bounds and fail in PostgreSQL with a 500. |
| confirm, settlement fault | The confirmation is still recorded. The fault is returned in the response and recorded on the confirm event as `settlement_refused` with its reason, and the reservation stays counted. |
| lost connection | The reservation stays `active`. Budgeted rows are never expired, and `held_for_reconciliation` lists them. |

The reservation rows are linked to the execution by `execution_ref_type='manual_execution'` and
`execution_ref_id=<execution_id>`. The evidence for each step goes on the execution's append-only
event (`water_reservation`, `aquifer_settlement`). The confirm response returns
`aquifer_settlement`. That value is not part of the as-applied digest and is not stored in
`as_applied`.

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
  reservation, a `pending_share_exceeded` one or an emergency unreserved use. All three stay held
  and visible until the owner designs reconciliation for them. That design needs the owner and
  probably a route, and the route budget leaves no room for one.
- **Non-well fields.** These are unchanged: they make no hydraulic reservation.
- **Withdrawn approval.** If the approval is withdrawn after start, confirmation is still refused by
  the live plan re-check. The reservation keeps the share held, but the measured volume is not
  recorded.
- **Unplanned emergencies.** Irrigation with no approved plan at all has no create path.
