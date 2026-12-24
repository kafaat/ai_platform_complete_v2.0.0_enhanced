# ADR-0049 — Automatic irrigation is settled by measured water: one as-applied producer, three quality levels

- **Status:** Proposed. It adds migration v316 (sensitive tier), so it needs the owner's acceptance.
- **Date:** 2026-12-23
- **Scope:** `services/sahool-platform/api/canonical_as_applied_irrigation.py`,
  `api/irrigation_closed_loop_runtime.py` (producer), `api/water_ledger_auto.py` (next-decision
  read), `migrations/v316_automatic_as_applied_producer.sql` and its `.down.sql`.
- **Origin:** branch `claude/as-applied-irrigation-measured-20261223`; gap
  `APPLIED-IRRIGATION-NEVER-MEASURED-01`; owner instruction of 2026-12-23 ("start with measuring
  actual consumption") and DECISION-01's settlement principles.

## Context

The v178 as-applied tables (`as_applied_irrigation_runs`, `_receipts`, `_observations`,
`canonical_as_applied_irrigation_truths`) were read by `reconcile_irrigation_run` and written by
nothing. An automatic (dispatched) valve run therefore never reached the water ledger as measured
water, and the irrigation outcome was computed from the plan, not measured. The v178 truth also
required pressure and position, which a valve does not report.

## Decision

1. **One producer, one ledger.** `record_automatic_irrigation_as_applied` is the only writer of the
   as-applied tables for automatic runs. It reads evidence other owners already persisted
   (`device_commands_log` OPEN/CLOSE rows with a signed device ack; `device_telemetry` of the field's
   registered `water_meter` devices) and books through the existing `reconcile_irrigation_run` →
   `book_verified_irrigation` path that the manual confirm (#2004) also uses. No parallel ledger.
2. **Three quality levels**, digest-bound in the truth and carried in the reconciliation payload:
   - `measured_meter` — the meter totalizer delta across the device-confirmed interval;
   - `derived_flow_time` — mean measured flow inside that interval × its confirmed length;
   - `estimated_provisional` — anything less. `actual_volume_m3` stays null, the planned volume is
     carried as `provisional_volume_m3`, nothing is booked or settled.
   Only the first two are ledger-eligible (`LEDGER_ELIGIBLE_VOLUME_QUALITIES`); the ledger event
   refuses any other label even on a "verified" truth.
3. **The interval is device-confirmed or unknown.** Start = signed ack of the OPEN, end = signed ack
   of the CLOSE. A planned duration or the firmware's local auto-close (broadcast on the mesh, not on
   MQTT) does not bound it, so such a run stays provisional.
4. **Replay never double-counts.** Each ack and reading is keyed (receipt id = plan + command id;
   observation id = plan + device + sensor + instant + value) and inserted `ON CONFLICT DO NOTHING`.
   A provisional run writes no reconciliation row, so a late measurement books the water once; a
   booked run returns its stored reconciliation and later evidence is recorded, not rebooked.
5. **Meter integrity.** A lower reading inside the interval is a reset/rollover: the interval is
   unreliable (named, never negative). Two values at one instant are a conflict (unreliable). Meter
   vs flow×time beyond ±15 % keeps the meter and names the conflict (never averaged). Units come
   from explicit tables (m3, L, US/imperial gallons; L/s, m3/h, US/imperial gpm); a bare "gal"/"gpm"
   or an unknown unit is refused and not stored.
6. **Overrun is recorded and surfaced, not blocked** (`OVERRUN_ABOVE_PLAN`, `overrun_m3`): blocking
   it would hide water that was applied.
7. **Consumers prefer the measurement.** The closed-loop outcome scores the booked depth and names
   its quality; with a provisional run it is blocked and says why. The irrigation recommendation's
   applied-water status reads a device-confirmed automatic run whose water is not booked as
   `volume_untracked` (irrigation happened, amount unknown), so depletion is an upper bound.
8. **v316** adds `application_profile` (`swept_controller` default | `fixed_block_valve`) and
   `actuator_device_id` to the runs table and the `meter_volume` observation type. Code runs on a
   database without v316: the producer refuses (`AS_APPLIED_PRODUCER_MIGRATION_V316_REQUIRED`) and
   the consumer read probes the column first.

## Review of #2010 (2026-12-23): what changed

The first version could book the wrong water, and the same water twice, as measured:

- **A meter is bound to the block it measures.** `iot_devices.metadata ->> 'measures_actuator'`
  names the actuator whose block the meter measures (no hydraulic-graph table links a meter to a
  valve today, so the binding is declared when the meter is registered). An unbound meter of the
  field never counts; each meter is its own series, and two bound meters are ambiguous
  (`METER_SERIES_AMBIGUOUS`), never merged or added.
- **Brackets are tight and exclusive.** A start reading must lie within
  `METER_BRACKET_TOLERANCE_MINUTES` (10) before the confirmed open, an end reading within it after
  the confirmed close, and the bracket must not overlap another run of the same actuator
  (`METER_BRACKET_SPANS_ANOTHER_RUN`). A reading between two runs ends one and starts the next, so
  their total is counted once.
- **Commands are bound to the plan.** The command payload must name the plan
  (`execution_plan_id`), its ack must fall within `COMMAND_WINDOW_TOLERANCE_MINUTES` (30) of the
  plan window, and a command confirms one run only (receipt id `cmd:<command_id>`, unique per
  actuator; reuse is `COMMAND_ALREADY_USED_BY_ANOTHER_RUN`). The plan carries its
  `application_profile` (digest-bound for a valve; the swept-controller digest is unchanged).
- **A provisional run has exits.** It holds the field's applied water at `volume_untracked` only
  while unbooked, not re-anchored in the ledger after it, and within
  `PROVISIONAL_RUN_BLOCKING_HOURS` (72); after that it is listed as `carried_unmeasured`.
- **Conflict base is the meter** (|meter − flow×time| / meter > 15 %; a zero meter against
  measured flow is a conflict of unbounded size). flow × time needs at least
  `FLOW_MIN_SAMPLES_PER_HALF` (2) samples in each half of the confirmed interval (re-review: the
  first rule, two samples spanning half the interval, accepted two samples at the ends of the
  first half).
- **The overlap check is order-free** (re-review N3). Besides registered runs, the actuator's other
  open intervals come from its acked commands in `device_commands_log` (another plan's or no
  plan's OPEN until the next CLOSE ack, its signed duration, or the 1800 s fail-safe), so the run
  reconciled first cannot absorb a neighbour that is not registered yet.
- **Late evidence is never bookable**: the late truth is stored blocked and not ledger-eligible,
  and booking reads only the reconcile's fresh truth when no reconciliation row exists (one per
  run), so a stored truth cannot be booked again.
- **Late evidence after a booking** is stored as an unbookable truth
  (`LATE_EVIDENCE_AFTER_BOOKING`) and returned with its difference to the booked figure.

## Alternatives considered

- **Write measured volume into `irrigation_runs.volume_mm`** (read by the daily worker): rejected —
  that table records valve-API intent, carries no quality or source, and the worker that reads it is
  owned by an open PR; a second measured path would be a parallel ledger.
- **Reuse the manual execution table of #2004**: rejected — it is keyed by a manual execution and
  owned by that module; the contract (quality vocabulary, `book_verified_irrigation`, settle only
  measured) is shared instead.
- **Store quality only in limitations / no migration**: rejected — the meter reading has no
  observation type and the run must say which builder applies; guessing the profile from the
  evidence would let a swept controller without position sensors be booked as a valve.

## Consequences and limits

- Nothing calls the producer at runtime yet: the dispatch path that holds the authorization (and
  could construct the plan) is in the actuator/decision services, owned by other work. Wiring it is
  a follow-up.
- Automatic reservation settlement is not wired: no link exists from a dispatch to its reservation.
  The producer's result says the quality, which is what settlement must check.
- The automatic water-deficit bridge reads `water_ledger_inputs` entries (owned by an open PR) and
  does not yet see a provisional run.
- The firmware has no flow/meter input and closes on its timer over the mesh only; until it publishes
  a signed close on MQTT, timer-closed runs stay provisional.
- The dispatch must put `execution_plan_id` in the command payload; until it does, automatic runs
  stay provisional.
- The recommendation response does not yet list `carried_unmeasured` runs (its route tests use
  fakes this read would break); `provisional_automatic_runs()` returns them.
- No real device was run.
