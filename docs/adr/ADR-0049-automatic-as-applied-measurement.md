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
- **Unbooked water holds the balance, and has exits.** The field's applied water reads
  `volume_untracked` while water is missing from its balance: a registered valve run with a confirmed
  OPEN that is not booked, or a dispatched OPEN no run holds as its confirmed open. The second is read
  from the command log alone, so it does not depend on the settlement task, its 7 days, the plan's
  window or decision-service. An OPEN does not hold only when the log says that it cannot have run:
  rejected by the device or before dispatch, or simulated. One without an answer may have run and
  holds; so does one marked `publication_unconfirmed`, where the log cannot say whether it was sent.
  - **`publish_failed` holds.** This record said that such an OPEN cannot have run. It can: the broker
    may accept the OPEN and its PUBACK get lost, and the device's signed ack is then refused, because
    only a `published` command takes one. actuator-service writes the same row, with no reason, for a
    broker that is down, a refused signature and a lost PUBACK, so the log cannot tell them apart and
    the reader takes the cautious side. The cost: while the broker is down, every field with a
    dispatched OPEN is held until its release. What would end that belongs to actuator-service: a
    `delivery_reason` that separates "not sent: <cause>" from "PUBACK not confirmed", and accepting
    the signed ack after the second.
  - **The field is the command's own** (`payload.field_id`, always written for a dispatched OPEN), so
    a valve moved, unassigned or deleted since still holds the field it watered. The device's current
    field is asked only when the command names none.
  - **The same status holds for water on a day whose balance a person had already stated**, whatever
    applied it and with the settlement task off: a report made after the balance, a verified manual
    irrigation not booked, a completed `irrigation_runs` row or a farm water record. Nothing is
    written over the person's figure. Water that ended before the entry is in it; water that ended
    after it, or whose end is not known, holds the field by name until a later anchor. Lowering the
    next day's start instead was rejected: the balance has no column for such a carry, and every
    reader and rebuild of the chain would have to learn it, for a case that one entry ends.
  - Released by booking, or by a ledger day that is an **anchor**: its balance does not rest on the
    days before it, and today's balance rests on it. A worker's anchor releases water that ended on a
    day before it (opened + 30 min when no CLOSE is confirmed). A person's releases water that ended
    by its day **and** before it was stated: an entry may be dated tomorrow (no later: the ledger
    refuses a figure of a later day), and water between the two is not in it. `created_at` is that time. The same depletion sent again, as an outbox does, does
    not move it. An anchor is:
    - a bootstrap row, or a zero **of the worker** (an upper bound of zero is exact), unless its own
      inputs show that it was computed from another start or it rests on an unknown one;
    - a person's depletion, zero included, when every later balance is the one it gives. That is
      computed again from the stored inputs, not read from `updated_at`, which any write moves. A
      later balance that cannot be computed again releases nothing.
  - **A person's depletion for a past day is carried to today in the same transaction**, by the rule
    that already rebuilds the days after a verified booking. Before, the worker, which computes only
    its own today, never used it. The walk ends at the next day with a start of its own (another
    person's entry, a calibrated measurement, a bootstrap after a gap), and the response names that
    day and the reason (`ledger_carry_ended_at`, `ledger_carry_ended_by`). The first day that cannot
    be rebuilt (it followed a skipped day, or has no stored TAW) keeps its figure and is marked
    `depletion_direction_unknown`; the response names it and asks for today's depletion.
  - **A person's report for a day the worker computed is carried the same way.** It was stored in its
    row and reached no balance. Water added to today's own row counts from the worker's next pass;
    until then the row's figure is not the one its inputs give, and it holds the field by name
    (`ledger_day_not_recomputed:<day>`). A today that followed a skipped day does not
    show this and is marked instead.
  - **A day made drier behind a skipped day** (a report lowered from 12 to 2 mm, less rain, more ETc)
    leaves the old balance too low, not an upper bound. The first day not reached is marked
    `depletion_direction_unknown`, and a zero that rests on it is no longer read as exact or
    `recorded`; the response asks for today's depletion. Known limit: until then the recommendation
    still names the stored figure `depletion_upper_bound_mm` (it gives no amount from it), and a farm
    record lowered or withdrawn behind a skipped day still gets the mark of an upper bound.
    Both last until the worker's next pass (next item), unless a row's inputs are not stored.
  - **Each pass of the worker first settles the past days today's balance rests on**
    (`catch_up_past_days`), in a transaction of its own: a failure there is logged and costs today
    nothing. The worker computed today only, so water stored for a day after its last pass (a run
    that ended late, a report) was in no balance, and with the rule above that would have held every
    field with one such day, on the day this code is deployed, until somebody stated a depletion. A
    past day of the worker now gets the sum of its completed runs when nobody reported its water, and
    is rebuilt when its balance is not the one its figures give; the days after it follow, and a day
    after skipped ones is estimated again by the worker's own rule. A person's depletion, a measured
    start and a bootstrap stay as they are. Water without a stored depth stays unknown and says so.
    It belongs to the hourly worker (`WATER_LEDGER_AUTO_ENABLED`), not to the settlement task.
  - **One writer of a field's days at a time** (`lock_field_ledger`, a lock held to the end of the
    transaction). An entry, a booking, a farm record and the worker each write their own day and go on
    into others: a balance into the days after it, water also into the day before. Two of them on
    nearby days could each hold the day the other waited for. PostgreSQL then ended one, and a person
    got a 503. Locking the days in date order instead was rejected: every writer would have to lock
    them all before its own, and a day that has no row yet cannot be locked.
  - **A ledger older than this code is read by what it can prove.** The older code did not keep when a
    person entered a day's total or its balance: `created_at` was when the row was opened. The first
    version took an older total as the water of its whole day, so any water that came after that
    statement on the same day, measured or not, dropped out without a name. The lab upgraded 1,500
    random fields from `main` ec5f41a5 (seeds 1001-1500, 2001-2500, 3001-3500): 42 showed a wrong
    figure that nothing held, 20 of them from the upgrade on. The rule was for people to enter a new
    balance after the deployment, and a step that people must remember is weak protection. So the
    reader now asks for proof, and a field without it is held by name until a new balance is entered:
    - **An older total speaks only for water that ended before its row was opened.** Any recorded water
      after that on the same day, measured or not, holds the field: a run, a plan, a manual
      irrigation, a farm record. When the question is whether a balance followed the total, the total
      counts as made as late as the row's last write.
    - **An older balance with irrigation on its day holds** (`entry_order_not_kept:<day>`) when the row
      was written more than once: the irrigation may have been entered after it. The same goes for a
      balance entered on a day the worker had computed. The older route left that day with the worker,
      so its flags stayed and only the missing `taw_mm` tells it from the worker's own.
    - **A zero is not exact when the day before it now gives a drier figure** (an earlier day was
      corrected and nothing was carried). The next pass of the worker carries it and ends that.
    - **What cannot be told is held by name, never read as `recorded`.** The first version of these
      rules asked each computed day whether it still rests on the day before it, and took "cannot
      tell" for yes. A day that follows skipped ones always answered that. So an earlier balance that
      the older code corrected behind a skipped day was not seen (independent review: 27.6 mm stored
      against 58.8, and 80.7 against 18.8, both `recorded`). Such a day is now computed again as the
      worker does, from the balance before the gap and the water stored for the days in it, both by
      the reader and by the worker's pass. A different figure holds the field as
      `ledger_day_not_recomputed:<day>` until the worker's next pass stores it. When the day cannot be
      computed again and has no start of its own, it holds under the same name, and a zero after it
      is not exact. A person's note on a skipped day changes nothing here: a worker that found it
      there would have started from field capacity, so an estimated day was computed before it.
    - **Archive rain that corrects a day behind a skipped one reaches today in the same pass.** The
      walk over the rain ends at a skipped day, and today was then computed from the balance as it
      was before: the automatic bridge got a deficit of 44.94 mm for 7.5 (same review). The worker
      now settles the past days once more after it stored the rain, and reads yesterday's balance
      again. Letting the walk skip over days without a balance was considered and rejected: it knows
      neither the water of those days nor how an estimated day used it.
    - **What frees it: one new balance, at once,** entered after all irrigation has ended, for the
      newest day the ledger has a balance of (today, or a later day entered ahead). So do a later
      start of the worker's own (a bootstrap, an exact zero) and time alone, once such a start comes.
      Nothing else does: the same total or the same depletion sent again is no new statement (below).
    - **What is held: only days where water may be missing.** Holding every balance that rests on any
      older entry was measured too and rejected: in 300 of these histories #2031 stated 42 fields as
      holding all their water at the switch, 5 of them wrongly. This rule states 21 and the broad one
      6, none wrongly.
    - **What still needs a new balance:** an older balance with irrigation on its day whose order was
      not kept; irrigation or rain reported after a person's balance of that day or after a balance dated ahead of it, or irrigation onto an older balance on
      a computed day; water that came after a balance and that no computed day holds (unmeasured, not
      booked, or a farm record); a day computed from estimates over a day whose own balance was later
      withdrawn; a computed day whose capacity, ETc or rain was not stored, when the days before it
      changed; and an `as_applied` row of the former writers when the day before it was written
      later. **What the worker's next pass frees alone:** a corrected balance, a report or archive
      rain behind skipped days, when those figures are stored.
    - **The cost** (measured before the rule for skipped days was added; the later measurement
      follows) is in held fields, not in wrong ones. All 1,500 upgrades: 0 wrong figures, with and
      without the new balance. Without it 1,400 are held by a name at the switch; half of those are
      free after 39 to 59 hours, 90 % after 95 to 120, all before the 8 days end, because these random
      histories contain later balances. Where nobody enters one, 76 of 277 came free by themselves in
      the same time and 201 stayed held (88 and 174 of 262 under #2031), so the field says what it
      needs. With a balance entered for today, 1,161 are free at once. The other 239 have water that
      had not ended yet (an open valve, a manual irrigation, a dispatched opening), or a balance
      already entered for a later day; none is held after both are settled.
    - **The same with skipped days raised.** Those 1,500 histories did not show the skipped-day faults:
      such a day beside a correction by the older code was rare in them. The random histories now
      have a kind with 40 % of the days without weather, more corrections of earlier days, rain that
      the archive changes and little water that would hold the field by itself. Upgraded on the lab's
      harness from `main` ec5f41a5, 100 seeds (1001-1100) show 5 wrong figures on this branch before the
      rule and 27 on `main` 847586e4 (14 more ended in an error of the harness's own model there). With
      it 1,500 seeds (the same three ranges), with and without the new balance: 0 wrong. 1,014 of them
      are held by a name at the switch, 426 by a day not recomputed, and half of those held are free
      after 15 to 28 hours. These runs leave out what follows a figure that the older worker had written over
      (98 such figures), the limit below.
    - **Who knows which entries are older:** `water_report_times_since` in `settings` (scope
      `irrigation`), stored with the first entry a person makes through this code. Scope: the tenant.
      Entries are the only thing it dates, so one moment is right for all the tenant's fields, and
      before it every entry is an older one. A field without older entries is never held by this rule,
      and neither is a new tenant. Having the worker store it on its first pass was built and
      rejected: with this rule a moment that comes late only holds, and one that comes early loses
      water (an entry made by an instance of the older code after it is taken as timed).
    - **Known limit: a rolling update or a rollback.** For the same reason, an entry made through the
      older code after a first entry through this one can hide water of its day. Deleting the tenant's
      setting after a rollback makes every row an older one again.
    - Rejected: a new column (a migration).
  - **Known limit: what the older worker wrote over is gone.** A balance entered for a day the worker had
    already computed was replaced by its next pass, within the hour. The row holds the worker's own
    figure and no trace of the person's, so nothing can hold the field. This is why one new balance per
    field stays a step of the deployment, and why automatic irrigation needs it first.
  - **A held field says so in words.** `inputs.applied_water_hold` of the field's irrigation
    recommendation carries `field_id`, `field_name`, `reasons` (each a `code`, its `ledger_date` or
    `record`, and `text_ar`), `freed_by` (`new_depletion_entry`), `entry_column` (`depletion_mm`) and
    `message_ar`; the message is also one of `limitations`. The sentence names the field, says that
    automatic irrigation and the calculated manual target are both refused, and says to close open
    valves and to stop a manual irrigation that was started and never stopped. Ids and column names
    stay in keys of their own. When no record is missing but a day still carries the mark of a past
    that did not reach it, that day is the reason. It is `null` when no water is known to be missing.
    The `decision.water_deficit` event carries the same object. The recommendation gives no amount
    for such a field, as for any unknown irrigation, the calculated manual target is refused (409),
    and starting or recording a manual irrigation is not affected.
  - **Known limit: the three MPC answers say it and do not refuse.** `/irrigation/mpc/recommendation`,
    `/mpc/hourly-recommendation` and `/mpc/plan` (when the depletion comes from the ledger) carry
    `applied_water_status` and `applied_water_hold` beside their amounts; the status is `unreadable`
    when that read fails. They are advice (`execution_allowed: false`), and still give an amount for
    a held field. A candidate that `/recommendation` submits (behind its own bridge flag) and a schedule
    that the hourly answer stores do not carry the status.
  - **What a balance holds is read from its rows, not from its dates.** A person's day total holds
    the runs that ended before it was stated. A valve run is in a computed day only when the day's
    figure is the sum of that day's completed runs. Water on a skipped day is in the next balance if
    it had ended when that day began. A balance that started from a calibrated reading holds older
    water only if it ended before the reading, whatever a person states of the day before.
    A manual irrigation holds from its start until it is booked or an anchor follows it.
  - **A completed run with a volume of 0 is no water** and holds nothing: the record states the
    volume. A run without a volume, still running or aborted is unmeasured water and holds.
  - **A CLOSE ends every `running` run of its valve.** `POST …/valves/{id}/state` ended the newest run
    only, so OPEN, OPEN, CLOSE left the first one running and it held its field for good: the web
    client sends CLOSE only for a valve it shows open. No volume is booked, so the field stays
    `volume_untracked` until a person states a balance after that CLOSE.
  - **A run left `running` before that ends on read, by evidence only** (`run_closed_sql`): at the
    earliest CLOSE recorded after it opened, which is the stop time of a completed run of the same
    valve opened later, or `last_changed_at` of a valve recorded closed. The water counts up to that
    moment. A run's age ends nothing: a valve still recorded open, of unknown state, or whose close
    has no time holds, and so does a run that names no valve. The next OPEN or CLOSE of the valve
    stores that end before it changes the valve's own row, which may be its only record; a later
    CLOSE stamps only the runs whose end was not known. Rewriting the stored rows was rejected:
    it needs a migration, and the reader can be corrected later while a rewritten time cannot. The
    rule that lets a probe reading start a day uses the same evidence.
  - **Irrigation that never stopped has no exit by entry alone.** A depletion entered while a valve is
    still open does not hold what flows after it. The advice therefore says: close the valve first.
    After the CLOSE either a depletion or the irrigation's amount, reported on the day it began (a
    day the worker computes), releases the field. The amount is what the mobile app can send, for the
    last 30 days. **No client has a form for a depletion** (checked 2026-12-24): the web application
    writes nothing to the water ledger. An older run then needs the API.
  - **An unchanged depletion needs another entry.** The same figure for the same day does not show
    that it follows the water. The exits are the next day's depletion, which the refusal and the
    advice name, or another figure for the same day, even when the first one is restored after it
    (20, 20.1, 20). If the next day's entry was made ahead, repeating its figure on that day does not
    release either: the field holds until another figure or the entry of the day after. The change that
    reserves automatic irrigation (ADR-0058, not merged when this was written) adds one more: the same
    figure with a new note in `decision` that says when it was checked.
  - A verified manual irrigation refused on such a day is no longer called retryable: the refusal says
    whether its water is already in the person's figure or came after it, and what to do.
  - A person's depletion on a day the worker computed now makes the day that person's (`created_by`).
    Before, the day stayed the worker's: its next pass overwrote the figure, and the correction could
    not be told from the worker's own balance. The worker's flags, deficit and confidence, and any
    figure it had only assumed, leave the row with its balance; its other values stay. From then on it
    is a manual entry like any other: the worker does not compute that day, and a run of that day
    cannot be booked on it. The status of a person's newest row is undeclared, not `recorded`, until
    the worker's next day, and `volume_untracked` if later water is unbooked.
  - Age never releases. The first version did so after 72 hours, and the advice then read `recorded`
    although the balance still lacked the water. The cost: a run nobody can measure keeps the field's
    depletion an upper bound, and its canonical manual target refused, until such a day.
- **An efficiency below 20 % books nothing** (`MIN_APPLICATION_EFFICIENCY`). The booking reads the
  field's record at booking time, so an edit to 1 % after the approval booked 0.64 mm of 64 mm pumped.
  The water now stays unbooked under `application_efficiency_implausible`, as with an unknown
  efficiency, and is booked once the record is corrected.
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

## Wiring (2026-12-24): the platform settles dispatched runs itself

- **Who calls the producer.** One task of the existing platform scheduler,
  `automatic_irrigation_settlement`, behind `AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED` (default off,
  not registered while off), under `cluster_singleton`. The jobs pool names the tenants; every row
  is read and written on the application pool under that tenant's RLS.
- **How it finds its work.** It keeps no cursor and no queue. The work is every device-acknowledged
  OPEN with `triggered_by='decision_dispatch'` whose run has no reconciliation, has one that could
  not be booked (`persisted`), or got a bound-meter reading after its booking. Seven days back for
  the first and last kind; the second has no age limit.
- **Where the link was broken.** The plan's depth, window, zones, authorization and command are
  stored only in decision-service. `GET /v1/execution-plans/{id}` returned none of them; it now
  returns them (additive, no migration). The command names its plan through
  `payload.execution_plan_id`, which actuator-service writes from the claimed request in PR 2017.
  A command without it is reported as `COMMAND_NAMES_NO_PLAN`. The sweep checks that the named
  plan's own execution request is this command, on this device, for this field.
- **What closes a run.** decision-service allows one command per plan, so a dispatched CLOSE always
  belongs to another plan and the rule "both commands name the plan" refused every real one. The
  run ends at the first CLOSE the same device acknowledged after the OPEN, sent after it, within the
  fail-safe maximum plus 30 minutes, with no other possible OPEN in between. A CLOSE acknowledged
  after the valve's own timer still bounds a meter delta but not flow x time. So does one with
  another CLOSE that may have acted during the run: confirmed after the OPEN although sent before
  it, never confirmed, or never tracked (`delivery_state` NULL). Only a CLOSE repeated within the
  last 5 % of the run leaves flow x time usable, the margin already allowed for the timer.
- **Exactly once.** Unique keys on the run (plan), the receipts (command) and the observations;
  one reconciliation row per run under an advisory transaction lock; one transaction per run. The
  cluster lock only saves work. Settlement waits until the meter bracket (10 minutes after the
  CLOSE) has passed, because a booked run is never booked again; meanwhile the run and its OPEN are
  registered, so the next advice reads `volume_untracked`.
- **Approval that expired or was withdrawn after the valve opened does not stop the booking**, and
  an overrun is booked in full and logged with its excess.
- **Evidence not on record.** v178 requires a capability and a commissioning digest. The sweep takes
  the canonical capability graph and commissioning certificate on record when the dispatch was
  authorized. Where there is none it stores the digest of the statement `NOT_ON_RECORD_AT_AUTHORIZATION`
  and names it in the run's account. Refusing instead would hide real water; a borrowed digest would lie.
- **What the evidence cannot support is held.** The readings stay, nothing is booked, and the run is
  reported by name on every change:
  - `VOLUME_EXCEEDS_HARDWARE_FLOW_LIMIT`: more than `maximum_flow_lps` of the capability graph the
    run was authorized with, from the moment the OPEN was published (its ack may come late; time in
    a queue does not count) to the confirmed CLOSE, plus 15 %. With no graph (or a blocked
    one, flow 0) there is no invented limit: the run is booked and says
    `HARDWARE_FLOW_LIMIT_NOT_ON_RECORD`, as a warning.
  - `METER_ZERO_WHILE_FLOW_MEASURED`: a meter that did not move while any flow reading inside the
    open interval was positive, also when flow x time itself cannot be used. Any other meter/flow
    conflict keeps the meter and is reported beside the booking.
  - `METER_SHARED_WITH_OVERLAPPING_VALVE`: the meter also measured another valve open in the same
    bracket. A meter row names one valve, so sharing shows in two ways: the meter was moved between
    valves (its readings are in the other valve's runs), or two meter rows report the same totals at
    the same instants. What cannot be detected: a meter registered to one valve that physically
    measures another valve, or both. The platform books what the registration says. The same holds
    for a meter moved before any of the runs was read.
  - `MANUAL_IRRIGATION_VERIFIED_FOR_SAME_WINDOW`: a verified or booked manual irrigation of the field
    overlaps the open time.
- **Why a manual booking holds the run instead of only flagging it.** A manual execution, on `main`
  and in PR 2004 (whose reservation is keyed by `manual_execution` and the execution id), names the
  field, the start and stop and a volume. It names no valve and no meter device, so nothing on record
  says whether it is this run's water or other water. A booked run is never undone. A held one keeps
  its readings, but its water is missing from the balance: if it was other water, the depletion is
  too high by it, and the applied water reads `volume_untracked` until the ledger re-anchors.
  **When the automatic run was booked first, the later manual booking is added to it**: both stand in
  the ledger, and the next pass within 7 days only warns with the same name, because the manual route
  is not changed here. A held run needs a person: there is no release command yet, only their
  depletion for the run's day or a later one, entered after the water. After 7 days the sweep stops retrying a held run (verified but unbooked
  water excepted); its hold on the applied water does not end with that.
- **One pass is bounded.** 60 s in all, 15 s per run, 5 s per answer of decision-service, 200 runs per
  tenant. Two reads in a row without an answer end the asking for the whole pass. What is left is
  counted (`deferred`, `tenants_deferred`) and logged. Runs never tried go first, newest first, then
  the longest untried; the next pass starts with the first tenant that was left out. The order lives
  in the process: a restart loses the order, not the work.
- **What a pass holds.** `cluster_singleton` covers only the claim of the period. The pass runs after
  the jobs connection and the shared admission lock are released, and holds no connection while it
  waits for HTTP. Without Redis two replicas can overlap: that repeats reads, not bookings.
- **How the search reads the command table.** Per registered device through `idx_devcmd_device
  (device_id, sent_at DESC)`, so a command of a device no longer in `iot_devices` is not found. The
  join of commands to runs on `payload ->> 'execution_plan_id'` cannot use an index under RLS. If it
  ever costs, the index to add is `device_commands_log (tenant_id, device_acked_at DESC) WHERE
  triggered_by = 'decision_dispatch' AND delivery_state = 'device_acked'`; none is added here.
- **Visibility.** Each run that cannot be settled is logged with its reasons and recorded in the
  automation ledger when its account changes. One failing run or tenant never stops the next.

## Alternatives considered

- **Call the producer when the ack arrives** (in actuator-service): rejected. The CLOSE, the meter
  reading and the plan arrive later or live elsewhere, and a missed call would never be retried.
- **Copy the plan into the platform database at dispatch**: rejected. It needs a table and a second
  authority for what was approved.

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

- The task is off by default. Before it is switched on: v316 applied; PR 2017 deployed;
  decision-service the system of record; `JOBS_DATABASE_URL` set; each meter bound to its valve and
  to one valve only; field area, irrigation efficiency and the capability graph (its maximum flow)
  recorded; one real run compared with its meter by a person.
- Automatic reservation settlement is not wired: no link exists from a dispatch to its reservation.
  The producer's result says the quality, which is what settlement must check.
- The automatic water-deficit bridge read the newest day's own flags and did not see water that is in no
  row, so it could approve a held field by itself. The worker now gives it the status the
  recommendation uses: a held field goes to a person's review.
- The firmware has no flow/meter input and closes on its timer over the mesh only; until it publishes
  a signed close on MQTT, timer-closed runs stay provisional.
- Openings that were not dispatched from a decision (a person's direct command, an automation rule)
  are neither settled nor do they hold the applied-water status. With the settlement task off, every
  dispatched opening holds it until a release.
- An entry made offline counts from when the server received it, so water between the two is taken as
  already in it.
- `recorded` is about the water the platform has evidence of. An irrigation nobody reports, and an
  opening by a direct command or an automation rule, are not seen.
- `tests_v9/test_water_ledger_random_history_live_pg.py` checks the status against a water balance of
  its own over seeded random histories (25 in CI; `RANDOM_WATER_HISTORIES` runs more).
- A pass of the worker that read yesterday before a correction and writes today after it leaves today
  on the old balance until its next pass, within the hour. Unbooked water holds the field meanwhile.
- An efficiency edited after the approval to another plausible value is used without a warning. Booking
  with the approved one is the better rule, but no caller has it: the plan that decision-service
  returns for a dispatch and the manual execution's row carry the gross depth only. It would go in the
  plan's `constraints` and in the manual execution's row (a migration), and from there to
  `book_verified_irrigation`.
- A manual irrigation refused on a person's day stays `verified`: its table has no other closing state.
- The status reads the tenant's commands since the last anchor (40,000 of one tenant in 200,000: 18 to
  38 ms). An index on `(tenant_id, sent_at)` would need a migration; none is added here.
- A plan that targets zones of a field is refused (`PLAN_ZONE_AREA_UNKNOWN`): no zone area is read.
- The recommendation response does not yet list `carried_unmeasured` runs (its route tests use
  fakes this read would break); `provisional_automatic_runs()` returns them.
- No real device was run: physical valve behaviour is NOT VERIFIED.
