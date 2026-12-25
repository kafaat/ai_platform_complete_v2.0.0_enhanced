# ADR-0060 — An automatic irrigation run carries numbers a person signed, computed twice

- **Status:** Accepted by the owner on 2026-12-24 at 16:19 UTC, and its last three values at 19:08 UTC.
  The stop rule and the runner's five values: accepted on 2026-12-25 at 09:17 and 10:09 UTC.
  Acceptance allows no deployment, no application of v321 and no switching on:
  everything is behind `AUTOMATIC_IRRIGATION_RUN_ENABLED`, off by default.
- **Date:** 2026-12-24
- **Base:** `main` at `4acef527` joined with the farm and irrigation carrier (#2038), `803d750e`.
- **Scope:** `shared/automatic_irrigation_run.py`; the platform's `irrigation_engineering_workspace.py`,
  `irrigation_state_guard.py`, `irrigation_models.py`, `irrigation_commissioning_runtime.py`,
  `routers/irrigation_recommendation.py`, `routers/irrigation_engineering.py`, `routers/irrigation.py`
  and `routers/rbac.py`; migration v321; decision-service's `persistence.py` and `main.py`; the flag in `docker-compose.v9.yml` and
  `.env.example`.
- **Origin:** branches `claude/automatic-run-dose-source-20261224` (slice S3 of the Farm180 loop) and
  `claude/valve-flow-soak-evidence-20261224` (its two missing records).
- **Not in it:** running the openings, reserving, settling, the outcome and the approver's screen.

## Context

An approved irrigation decision said how much water the soil lacks. Nothing it carried said which
valve, for how long, or how that time was reached. The policy bridge sends the NET depth as
`max_irrigation_mm`, which a reservation reads as the GROSS depth pumped. The device opens for at
most 1800 s, so a field of a few hectares needs many openings: 2,560 m3 at 240 m3/h is 22.

A manual run already solves the first half: the platform seals `manual_execution_source` into the
decision and decision-service checks it before it accepts a plan. This ADR follows that pattern.

## Owner decisions (2026-12-24)

1. A valve's flow is accepted only from a commissioning test or a recent metered irrigation of that
   valve, never from the design figure.
2. The irrigation window is at most 24 hours.
3. The agronomist sets the soak between openings per field. There is no default value.

## Values

The owner was asked: «هل تقبل القرار ADR-0060 بقيمه التي عرضتها عليك: صلاحية إثبات التدفق 30 يومًا للعدّاد
و180 لاختبار التشغيل، وحد أدنى 10 دقائق و1 م³، واعتماد الاختبار من شخص ثانٍ يحمل تخصص الري، والتقريب إلى
الأقل دائمًا؟» and answered «نعم». Who "the agronomist" is had been shown to them before that question.

Three values were not in that question. They were listed to the owner with the question «هل تقبل هذه القيم
الثلاث في ADR-0060؟», and the answer was «نعم اقبلها». They are marked "accepted (19:08)".

Each value has one home, `shared/automatic_irrigation_run.py`.

| Question | Value | Owner |
|---|---|---|
| How long does each proof hold? | A metered run 30 days, a commissioning test 180, counted to the END of the window (`FLOW_EVIDENCE_MAX_AGE_DAYS`) | accepted |
| How long must a metered run be to prove a flow? | At least 10 minutes and 1 m3 (`FLOW_RUN_MIN_MINUTES`, `FLOW_RUN_MIN_M3`); a shorter one is passed over | accepted |
| Which flow tests are plausible? | 60 s to 24 h, and 0.1 to 1000 m3/h (`FLOW_TEST_SEC`, `FLOW_TEST_M3_H`; the same numbers in v321) | accepted (19:08) |
| Who approves a flow test? | A second person with the `irrigation` specialty | accepted |
| Who is "the agronomist"? | Whoever holds the `irrigation` specialty now, not the role of that name | shown, not in the question |
| May the window outlive the evidence? | No: neither the water evidence's validity nor the flow's | accepted (19:08) |
| Does a single opening need a soak? | No; the run then states no soak | accepted (19:08) |
| Rounding | The total time is cut down to whole seconds and shared equally by the fewest openings | accepted |

## Decision

1. **The platform seals `automatic_execution_source`** when a request names `automatic_execution`,
   which holds a season and a window and nothing else. Every number comes from a record: the net
   depth from the advice, efficiency and area from the field, the valve from `irrigation_valves`,
   the flow from that valve's newest proof (an approved commissioning test, or a verified
   `measured_meter` run: volume over time), the soak from the field's newest record. A run names an
   actuator, so it is that valve's only if it began on this field after the valve, field and
   actuator were joined; the evidence of either kind names the valve.
   `irrigation_valves.flow_rate_lpm` and `fields.flow_rate_m3h` are typed by hand and never read.
2. **What is unknown is refused by name** (409) and nothing is submitted: efficiency, area, no
   valve, more than one valve, an actuator that also moves another valve, unproven or stale flow, a
   missing soak, `RUN_DOES_NOT_FIT_WINDOW`.
3. **Rounding never exceeds the approved volume.** `T = floor(volume / flow)` in seconds,
   `n = ceil(T / 1800)`, each opening `floor(T / n)`. The run falls short by less than one second per
   opening plus one, and the source states it (`planned_volume_m3`, `volume_shortfall_m3`). Example:
   22 openings of 1745 s deliver 2,559.33 of 2,560 m3. The arithmetic is exact on decimal values.
4. **decision-service computes the run again with its own code** and compares every number, the
   evidence digests, the scope and the limits: when the decision is stored (422) and when a plan is
   made (409). A key it does not know, in the source or in its evidence, is refused: a reservation
   reads `max_irrigation_mm`, and nothing unchecked may travel beside the signed numbers. Such a limit
   anywhere else in the decision is refused too (`automatic_run_has_another_limit`). Inside
   the ledger's `evidence` and `forecast` and the lists, the copy is digested but not itemised; no
   number is taken from it. A name must be visible, a date may not be ahead, and a number that
   `jsonb` gives back differently (-0.0, or 1e16 and above) is refused before anybody signs it.
   The two services share names and limits, not arithmetic, so one mistake cannot approve
   itself. At plan time the run must also fit what is LEFT of the window.
5. **Only the signed run can be planned.** A decision that carries a source accepts one operation,
   `automatic_irrigation`, with every term equal, the same window, exactly the signed actuator and no
   zone. That operation is refused on any decision without a source, with the flag on or off.
6. **Only a person approves it.** The key joins `SELF_APPROVAL_EXCLUDED_VALUE_KEYS`; in addition the
   approver must come from a verified access token, in every environment, and may not be the
   creator, whatever the separation-of-duties switch says. The policy bridge has no such token, its
   decision type is refused a source, and its net-depth plan is refused on a decision that has one.
   The approval is also refused when the evidence has gone since (next section, 7).
7. **It opens nothing.** An execution request that opens water under such a plan is refused
   (`automatic_run_has_no_runner`) until the runner is switched on: `AUTOMATIC_IRRIGATION_RUNNER_ENABLED`
   is off by default and nothing sets it, because the owner has not accepted the runner's rules yet. A close stays free.

## One opening at a time (decision-service migration 041, platform migration v335)

- **decision-service keeps the run.** The first opening starts it, and it is live until somebody ends
  it, once, with a reason. One live run per field and per valve controller.
- **Each opening is its own numbered request**, exactly as long as was signed. The next one is refused
  until the one before it was accepted by its adapter and its length and soak have passed since it was
  claimed, and refused for good once somebody asked for a close of that valve or the run ended. An
  opening admitted while that close was being written is refused when it is claimed.
- **An authorization has one close.** Asked for before the run started, it stops the start: the run
  needs a new approval, and would have no close left to stop it with. Being written while the run
  starts, it stops the run all the same, whichever of the two has the earlier time: no opening of it is
  handed out. The run counts as live, and holds its water, until somebody ends it.
- **A run holds its water until it is over**, also when the valve refused an opening. An opening that
  only flow samples call empty keeps the whole hold (`OPENING_ZERO_NOT_PROVEN`), as for a run of one.
  decision-service does not see the confirmed close or the evidence below: the runner must.
- **An ended run opens nothing.** An opening not handed out yet is refused. One already claimed is
  answered with no time left in the window, so its adapter refuses it and writes a receipt; without a
  receipt its water would stay held for ever.
- **An emergency stop is final for a run's opening.** The actuator refuses it with a receipt instead of
  keeping it queued, or it would open when the switch is released. A switch nobody can read is not an
  engaged one: at the first look that opening waits, and at the two later ones it is refused for good.
  A stop that covers one field or valve already refused by receipt.
  A stop engaged after the opening was asked for refuses it even if it was released, or ran out,
  before the actuator looked; so does one that was on at that moment and ran out since. One released
  before the opening was asked for does not, nor one that was on then and was released by hand before
  the actuator looked, because the row does not say when: whoever asks for the next opening must end
  the run when a stop is engaged.
- **What each opening used is recorded by itself** (v335), so the balance knows the water at once.

## The runner

The owner accepted the stop rule on 2026-12-25 at 09:17 UTC: rain that counts, a manual irrigation or a
newer decision stops the openings that are left, the valve is closed safely, the water really used is
counted, and the need is computed again before anything else opens.

On 2026-12-25 at 10:09 UTC the owner answered «نعم» to: «هل تعتمد هذه القيم الخمس لقواعد الري الآلي: مطر
فوق 20% من ET0، وفرق كمية حتى 15%، و120 ثانية لتأكيد الفتح، و120 ثانية لتأكيد الإغلاق، ومتابعة كل 30
ثانية؟». With that answer:

- accepting them does not switch automatic irrigation on;
- the FAO-56 source of the rain value was read only as other publications quote it, not on FAO's own page;
- the five values are to be reviewed after the first run on a real valve.

A person starts a run with one execution request, which is always its first opening. From there the
platform's scheduler looks at every live run each 30 s (`run_live_automatic_runs`) and does one thing:

| It sees | It does |
|---|---|
| an opening on its way, still open, soaking, or waiting for the meter's last reading (10 min) | waits |
| the last opening confirmed open, confirmed closed after its signed length, measured within 15 % of its share, and soaked | asks for the next one |
| the same for the last opening of the run | ends the run, `completed` |
| anything else | ends the run by name; the rest of the dose needs a new decision and approval |

- **What ends it early:** an emergency stop engaged at any time since the run started (less 60 s, since
  two clocks are compared: one engaged and released just before the start counts), also one released since
  (`emergency_stop`); an opening the device had not confirmed when a pass looked more than 120 s
  after it was handed out, or refused; a close not confirmed within 120 s of the signed length
  (`close_unconfirmed`), or confirmed later than that with openings still to come
  (`closed_late`; the last one is judged by its volume alone); an opening that was cut short, not
  measured, or not what was signed; an approval that no longer stands; a window with no room for one more
  opening; and water the decision did not know of: a manual irrigation, a run of the valve route, another
  command that opened the valve, a farm-ledger water record, or a balance or a day's irrigation a person
  stated, all since the decision was made (less 60 s, since two clocks are compared). A farm-ledger record
  counts when it was last changed, whatever changed; so does a day's irrigation reported again on a day whose
  balance a person stated, also with the same figure. The same water also refuses the start: a balance stated
  less than 60 s before the decision refuses it although the decision knew of it, and the decision has to be
  made again. It is asked for every field, with or without a well. A reservation that
  was released or settled between two openings ends the run too (`run_water_no_longer_held`).
- **Rain and a newer decision** end the run too, and refuse its start:
  - *Rain that counts* (`field_rained_since`) is rain that fell since the decision (less 60 s): what a
    person reported for a day, or what a rain gauge on the field measured, its readings added up. More than
    0.2 of the day's reference evapotranspiration (ET0) counts: less than that evaporates the same day
    (FAO-56). **While no ET0 is known, any rain counts**, never none. A forecast is never rain here: the
    decision had it.
  - *One figure per day.* A day's report replaces the one before it, and is compared with that day's ET0, so two
    reports of one shower are not added up; nor are a report and a gauge. A report has the time it was made:
    rain reported since for the day before counts, whenever that day it fell. A corrected figure is new when
    it differs: raised or lowered, it counts if it is still enough, and one corrected to too little, or
    withdrawn, does not. A run it has already ended stays ended. Rain entered now for an older day counts
    too, as far back as the ledger carries a balance (400 days): it changes today's.
  - *A gauge's readings* since the decision are added up over the days and compared with the latest day's ET0.
    A gauge that sends its running total instead is counted more than once, and stops the run sooner. A
    reading that arrives after the decision counts when it was taken up to a day before it; an older one that
    was kept on the device longer is not seen. Every reading is taken as millimetres, whatever unit it names.
  - *A newer decision* (`newer_decision_for_field`) is another irrigation decision for the field that was
    approved after this one: by a person, or by the deficit policy where
    `WATER_DEFICIT_AUTO_EXECUTION_ENABLED` lets it approve in a person's place (off by default; it then stops
    a run at most once a day per field). A proposal nobody has approved is not one. decision-service itself
    refuses the start, the next opening and the hand-over of one already asked for, so an older run cannot
    go on even when no pass is looking. Manual irrigation under an older decision is not affected.
  - *An opening that may be running* is asked to close first, and the run waits for the device's
    confirmation and the meter. Only then does it end, with the water that was used booked and settled;
    `close_unconfirmed` and `opening_not_confirmed` keep their time limits and their critical alert. The 120 s
    to confirm a close are counted from this CLOSE as well: a valve that has not confirmed it by then, or
    whose CLOSE is refused, is told to people at once with the critical alert, and the run is still followed
    to its measurement. An opening nobody took yet is cancelled at once; one handed out in that very moment
    is closed and measured like any other, and when the CLOSE overtakes it before the valve is asked, people
    are told of the rain or the decision, not of the overtaking. While the CLOSE itself cannot be asked
    (decision-service answers 5xx, 408, 425 or 429) it is asked again at every pass, and for an opening that
    was handed out nobody is told before the opening's own time limits. The alert gives the change that was
    found, also when the opening was only late or a person closed it: the receipt keeps the exact reason. A last opening that was over before the rain is judged as
    it was signed. A manual irrigation, another command and water a person stated do not close an opening
    that runs: a person may be using that valve. It ends at its signed length and the rest is stopped.
  - *An ended run never opens again.* decision-service refuses each later opening and does not hand out a
    waiting one (`automatic_run_ended`). Its water stays held until its volume is measured or stated.
- **Computing the need again is asked for by a person.** The alert says so. The next recommendation reads the
  balance with the booked water and the rain in it, and becomes a new decision through the same gates.
  Nothing asks for it by itself yet.
- **Measured is not booked.** On a day whose balance a person stated, the field's ledger cannot take a
  verified volume. The run goes on with it all the same, and the well is settled with it. The field then
  waits for a person's balance before its next automatic dose, as after any other run.
- **Ending it early**, in this order: ask the valve to close, when it may be open; tell people, with one
  alert per run, critical when the close is in doubt and naming the valve to go and look at (a critical one
  is also written after a milder one); then end the run. A pass that fails in between is repeated and
  writes nothing twice.
- **Two passes may overlap** (two replicas, or a pass longer than 30 s). Each reads the run again before it
  acts, and decision-service ends a run only at the last opening the pass knew of
  (`automatic_run_has_moved_on`), so a slow pass cannot end a run whose next opening it never saw.
- **What it cannot read, it waits for**: decision-service, the database, or the emergency stop. The valve
  closes by its own timer meanwhile. A run that no pass could advance for 25 hours is ended.
- **Values:** 15 % (`OPENING_VOLUME_TOLERANCE`), 120 s twice, 30 s and 0.2 of ET0
  (`EFFECTIVE_RAIN_ET0_SHARE`). All in the same file as the others.

**What follows a run that is over.** The settlement pass (`AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED`) tells the
learning loop of the run once, as a whole: one `irrigation.execution.completed` for the plan, when the run is
over and every opening that may have run is booked in the field's ledger. One opening is not the irrigation, so
it says nothing by itself and cannot be closed by itself. The event only points: the learning worker reads
the bookings again, checks each opening as it checks a run of one, and keeps one closure with their sum.
Its balance is a calculation, not a measurement: the last ledger day's balance as the booking found it, less
the water of that day's openings. A booking that comes before the ledger's own pass finds the balance as that
pass last left it.
A run that was stopped carries `RUN_ENDED_EARLY:<reason>`, so that the water it was not allowed to give is not
read as water the valve could not give. An opening with no booking keeps the whole run untold; the
pass asks again for 7 days after its last opening was recorded. A run that opened nothing is told to nobody.

**A person's report cannot take a run out of the balance.** The day's reported water is its total, and
the daily "no irrigation today" used to replace what the meter had booked that day. Water below the sum
booked for that day, by automatic runs and verified manual ones, is now refused (409,
`irrigation_below_measured_water`) with the booked depth. Who knows the meter is wrong states the day's
depletion instead, and is believed.

**A day a person already reported stays theirs, as before.** Metered water that is measured after that report is
kept as `persisted` and not booked (`ledger_day_owned_by_another_writer`): the field is held as
`volume_untracked` until somebody states its depletion, and the learning loop is not told of the run. "No
irrigation today" is therefore a statement for a day that is over, or on which no run is still to open.

Limits, stated so that nobody relies on more:

- The well's reservation holds a run's volume spread evenly over its window, not the flow of its valve: two
  valves of 240 m3/h with 187.5 m3/h reserved each may open together on a pump that gives 400
  (`FARM180-SEALED-RUN-RESERVES-ITS-AVERAGE-FLOW-01`). Until that is checked, do not let two runs share a pump
  that cannot feed both valves at once.
- The window check at sealing does not count the 10 minutes in which each opening is measured. A run
  with a tight window ends as `window_over` with some of its dose not given.
- The actuator must send a CLOSE at the end of each opening (`FEATURE_ACTUATOR_END_CLOSE`, off by
  default). Without it every run ends after its first opening, as `close_unconfirmed`.
- Rain is known to the platform only. An opening that already waits at decision-service when it rains can be
  handed out until the next pass has asked for the CLOSE: up to 30 s, the rest of a pass that runs long, and
  the actuator's own 10 s. While no pass can run at all, it can be handed out for up to an hour after it was
  asked for, and then runs its signed length. A newer decision has no such gap: decision-service knows it.
- Rain nobody reported and no gauge measured is not seen. The weather archive's rain comes days later and
  is not asked for. Rain that a person reports now keeps its time in the ledger's `rain_provenance`, and the
  worker no longer writes its forecast over it; rain reported before this change has no time and stops nothing.
- Every pass asks decision-service once for each tenant that has a field: about 60 ms each on the test
  machine. After 25 s a pass starts no further run; the next one begins with the tenants, and in the
  tenant it stopped at with the run, that were left out. The run in hand may then take up to about a minute
  more, when each service it asks answers just inside its time limit. A tenant's 200 oldest live runs are
  followed.
- After the window has closed, or once the approval no longer stands, decision-service refuses the runner's
  CLOSE too. The alert is what is left.
- Somebody else's command that opens the valve while the soil soaks ends the run with a warning and no
  CLOSE: it may be a person's own irrigation.
- **The well's volume and the pump's load are two checks.** The hold spreads the approved volume over the whole
  window, soaks included: 3750 m3 over 20 hours are 187.5 m3/h, while the open valve passes 240. The volume is
  judged and held by that average; the capacity of every node on the path by the flow the run was signed with.
  Two such valves on a pump of 400 m3/h are therefore refused (`CONCURRENT_LOAD_EXCEEDED`), also when their
  openings might have fallen between each other: nothing coordinates two runs. An ordinary plan and a manual
  irrigation carry no signed flow, so they still count with their average, and so does a run reserved before
  this rule.
- Switching the runner off in the middle of a run leaves the run live and tells nobody. The valve closes by
  its own timer, and the hold on the well is settled once the window is over.
- An alert is one row and one event. Whether it reaches a phone at night is the notification agent's work.
- **Order of deployment, with every switch off throughout:** the platform's migrations up to v333 and
  decision-service's up to 040; the platform; v334, then v335 (v335 first would break the older platform's
  reservations); 041, then decision-service; the actuator with `FEATURE_ACTUATOR_END_CLOSE`. The switches come
  last: settlement and reservation, then the platform's runner, then decision-service's. An older
  decision-service ignores `last_opening`, so a slow pass could end a run whose next opening it never saw, and
  it knows no newer decision. Each step needs the owner's approval.
- No device was run.

## Where the evidence is recorded (migration v321)

Two of the proofs had no place. Both now live in `irrigation_commissioning_tests_v2` (v186), as
append-only events of one record: `recorded`, `approved`, `withdrawn`.

| | Valve flow test (`valve_flow`) | Field soak (`field_soak`) |
|---|---|---|
| Who records | Anyone with `irrigation:manage` | A person who holds the `irrigation` specialty now |
| What | Volume, duration, instrument, end time. The server computes the flow; a typed flow is refused (422) | Whole seconds, 0 to 86,400, and a reason |
| Approval | ANOTHER person who holds the `irrigation` specialty, naming the digest of the test they saw | None: the specialist decides alone |
| Withdrawal | A specialist, or whoever recorded it, alone and with a reason | A specialist, with a reason |
| Which counts | The newest APPROVED test by test time | The newest by order of writing |

1. **An older record never comes back.** Withdrawing the one that counts leaves none; a metered run
   older than a withdrawn test does not come back either, a newer one counts. A test that is
   pending, withdrawn, dated ahead or outside the plausible limits never counts.
2. **A proof begins after the valve row and after its last change.** A trigger stamps
   `irrigation_valves.binding_changed_at` when the actuator, the field or the valve's name changes,
   and dates `created_at` itself: a writer's own date is replaced when a row is inserted and ignored
   when it is updated, so a row that is deleted and put back starts without proof. Only whoever may
   switch triggers off, a superuser or the table's owner, can choose these times. The application's
   role cannot, and it cannot change a flow test or a soak once recorded. That covers the valve's
   times and these two records only, not a metered run (see the limits below). A test counts only if
   it BEGAN after the later of the two times, and so does a metered run;
   fitting the first actuator again, or moving the valve back, does not revive them. The route refuses
   such a test by name (`valve_registered_after_test`, `valve_changed_since_test`), the trigger refuses
   the row, and the reader does not count one that got in another way.
3. **The newest proof of either kind is the only one asked.** An older commissioning test does not
   answer for a newer metered run that expired.
4. **The specialty is the server-side grant of ADR-0052** (v317), read in the same transaction. It is
   required here whatever `SAHOOL_SPECIALTY_ENFORCE` says, because these records let water flow
   without a person.
5. **The database holds the rules on its own**: author is the session's user, second person, present
   actuator, dates, limits, one approval and one withdrawal per record, no UPDATE, DELETE or
   TRUNCATE. A session's own temporary tables do not stand in for the real ones (`pg_temp` is searched
   last). The specialty is checked by the route only. The database's clock decides what is in the
   future, and the measured volume is kept to its last digit.
   The database takes the author from the session setting `app.current_user_id`, which the platform sets.
   Someone who runs raw SQL as the application role can set it to another person's id, so these rules
   protect against a faulty route, not against a person holding the database password.
6. **Written through an existing route**, `POST /api/v1/irrigation/engineering/commissioning/certificates`,
   whose body may now name a `record`: `valve_flow_test`, `valve_flow_approval`, `field_soak` or
   `withdrawal`. An `Idempotency-Key` is required. `GET /api/v1/irrigation/valves` shows the test that
   counts, the one that waits, with the digest to approve, and the field's soak. A body without
   `record` is a certificate and is checked as before: same errors, and its `Idempotency-Key` is still
   not read. Sent again, a record's request writes nothing and answers what the record is now, so an
   approval replayed after a withdrawal reads `withdrawn`.
7. **An approval reads the evidence again.** With the switch on, the platform reads the candidate from
   decision-service and refuses it (409 `automatic_run_evidence_not_in_force`, naming what `changed`)
   unless the valve and its actuator, the flow proof, the soak, the area and the efficiency are still
   exactly those the run was sealed with. A newer proof also counts as a change: ask for the advice
   again. No lock is taken. While the platform's switch is on, EVERY approval, of any decision type,
   needs this one extra read to succeed: when decision-service cannot answer it, the approval is
   refused (503).
8. **Both units are answered.** The server gives the computed flow as `flow_m3_h` and `flow_l_s`, in
   the answer to the write and in the list the approver reads. Litres typed as cubic metres are only
   refused when the flow leaves the limits (0.1 to 1000 m3/h); otherwise the approver has to see it.

**The approval rule was proposed here and accepted by the owner.** It copies two neighbours: v186's
certificate, whose issuer cannot be its reviewer, and `require_specialist_approver` (ADR-0052), which
manual irrigation already uses. The other candidate was ADR-0045's water sample, where one specialist
is enough for a routine result; a valve's flow scales every opening after it, so it was not used.

**Why this table.** It is the commissioning evidence table, the platform owns it, and nothing had
ever written to it. The platform is also the only service that can read the specialty grants. A soak
is a setting, not a test: its `outcome` is `not_graded` and the column says so. A table of its own
would be cleaner, and needs an owner exception to the platform's shrink ratchet.

**Why not Farmland wave 5** (ADR-0057, v320, #2034). Its asset register belongs to
field-management-service, which cannot read the grants; its assets have a kind `valve` but no
reference to an `irrigation_valves` row; and its as-built record compares area and efficiency with
a design, with no measured flow, approval or withdrawal. Once an asset can name the irrigation valve
it stands for, it can point at these records by `test_id`; nothing is copied.

Still without a place in production: a metered run per valve. `record_automatic_irrigation_as_applied`
has no runtime caller (ADR-0049); that is the settlement slice (S4). A commissioning test is
therefore the first proof a valve can get.

## Alternatives considered

- **Compute the run in the actuator when it opens:** rejected. Nobody would have signed the numbers.
- **One shared function for both services:** rejected. The check would repeat the mistake it is for.
- **Let the plan state the numbers, as pre-v1 manual plans do:** rejected. The plan is made after the
  approval, by another person.
- **Unequal openings (21 full and one short):** rejected. Equal openings are one number to sign, and
  the loss is under a cubic metre in the example.
- **Use the declared flow with a tolerance:** rejected by owner decision 1.
- **Several valves or zones:** later. A zone has no recorded area.

## Consequences and limits

- With the flag off a request that does not name `automatic_execution` behaves as before. One that
  names it is refused (`automatic_irrigation_run_disabled`); before, the unknown key was ignored.
- Approving any decision reads its row once more inside the same transaction.
- **decision-service's switch is the one that decides** whether a sealed run is stored, approved and
  planned. The platform's only opens the request and the re-read at approval: with only the
  platform's off, a run that is already pending can still be approved, WITHOUT that re-read. To stop
  pending runs, turn decision-service's switch off.
- Both services read one switch. If only the platform has it on, a decision-service that RUNS THIS
  CODE refuses to store the decision. An older one stores it unchecked, and would let any plan be
  made from it. So the order is fixed: deploy decision-service first, then the platform, then turn
  the switch on in decision-service, then in the platform. Rolling decision-service back removes the
  guards: turn the platform's switch off first, and do not approve or plan the automatic decisions
  that are already stored. Helm does not carry the switch yet.
- decision-service proves that the numbers agree with the evidence they carry, not that the evidence
  is true: it never looks up the run, the area, the valve's actuator or the soak. The platform does,
  once, when it seals.
- **A valve physically replaced under the same row and actuator is not visible to the software**, and
  the old flow stays accepted until its age limit. Whoever changes it must do one of two things the
  same day: record a new flow test, which replaces every older proof once a specialist approves it,
  or register the new valve as a new row, which starts without proof. Until the new test is
  approved the old proof still counts, so withdraw the old test, if there is one, first.
- The window check counts openings and soaks, not the time to confirm and measure each opening. The
  runner stops at the window's end.
- The flow is the average of one run. Pressure that changes during a longer run is not modelled; the
  meter at settlement is what says how much was delivered.
- The meter wins over flow x time when they disagree (ADR-0049), and is accepted as proof here too.
- **A withdrawal stops new requests and pending approvals, nothing later.** A run that is already
  approved can still be planned after its soak or test was withdrawn, or its valve lost its actuator,
  and nobody is told: neither the approver nor whoever makes the plan gets a warning. A withdrawal
  committed between the platform's read and decision-service's approval is missed in the same way,
  because no lock spans the two services. An approval that reaches decision-service without the
  platform does not read the evidence at all. Such a plan opens nothing: the evidence is
  read again before every opening (below).
- A specialty that is revoked later does not void what its holder recorded; a withdrawal does.
- A metered run from before the valve was registered here proves nothing.
- **A metered run whose length is uncertain proves nothing either.** Its CLOSE was confirmed well after
  the device's own timer, or another CLOSE may have ended it earlier (`RUN_LENGTH_UNCERTAIN`). The meter
  is right and the time too long, so volume / time is too small and the opening would be too long:
  measured, 120 m3 in 30 minutes with the CLOSE confirmed at 58 read as 124 m3/h instead of 240. An
  older run with a known length still counts. A CLOSE within 5 % of the timer is accepted, so a proven
  flow can be up to 5 % too small and the dose up to 5 % too large.
- **A metered run could be moved by SQL; closed by v334.** The application's role could change the time
  of a stored truth, or the actuator and field of its run. UPDATE, DELETE and TRUNCATE are now refused
  on the four as-applied tables, for the owner of the tables too. The reader also compares the run and
  its truth with the digests they were written with, so where v334 is not applied, or somebody lifts
  its triggers, a changed run is no proof (`metered_run_changed_after_it_was_recorded` in the log).
  A changed newest run also hides the older proofs of that valve, and one whose end was moved into
  the future hides later commissioning tests too: the valve stays shut to automatic irrigation until
  the row is repaired by a person who lifts the triggers.
  Left: the digests carry no key. A whole false run and truth INSERTED by the application's role, or,
  without the triggers, a stored one rewritten together with its digests, still agrees with itself.
- There is no screen for recording, approving or withdrawing yet.
- For a well with reservation enabled (ADR-0058), the approved gross `target_volume_m3` is
  held for the run. The signed plan cannot carry a second depth limit. With the runner's switch
  off the execution request is refused with `automatic_run_has_no_runner`. A definitive refusal
  releases the reservation and does not book any water.
- Two runs for one field and deficit may both be approved and planned. The reservation's
  second-dose check applies to well fields when the reservation is on, and to every field before
  each opening of a sealed run once the runner is.
- **Settlement of several openings (S4).** Each opening is recorded and booked in the water balance by
  itself (v335), with an equal share of the signed volume. The well's hold is one and stays whole while
  the run is live, because the next opening relies on it. It is settled once, with the sum, when
  decision-service says the run ended or its window has closed. Every opening that may have run must be
  measured: one that is not, or that the device never confirmed, keeps the whole hold and is named
  (`OPENING_NOT_MEASURED#2`). A run that ended before anything opened gives all its water back. The sum
  is only as good as its weakest measurement. A better reading of one opening after the settlement is
  kept beside it and counts on the aquifer, as for any other run (v298).
- **What must be read again before EVERY opening, not once per run (S5).** The run stops, with a name,
  when one of these is not what was signed or cannot be read:
  1. the flow proof: the same test or metered run is still the newest one, it is not withdrawn, and it
     is inside its age limit;
  2. the soak: the same record is still the newest one and is not withdrawn;
  3. the valve: the same row is still the field's only valve, on the same field;
  4. its actuator: still that device, moving no other valve, and the binding not changed since the
     proof began (put back is changed);
  5. the field's area and efficiency;
  6. the approval and the plan: still approved, not superseded, still inside the window, with the time
     left enough for this opening;
  7. the water source and the field's water state, by their own rules, and what was already delivered.

  **1 to 5 are read by the platform's own answer before each opening** (`automatic_irrigation_preopen`,
  which the actuator asks twice: after its claim, and again at the broker). The actuator
  names the plan and the opening's number inside the signed request. The platform asks decision-service
  what that plan was approved on, and compares it with its records. A difference is
  `automatic_run_evidence_changed`; a plan that is not this authorization's, or whose approval no longer
  stands, is `automatic_run_not_in_force`. Both are final: nothing is sent and the receipt says so. No
  answer within 1.5 seconds is not a refusal: the opening waits. The age limit was carried by the window
  at sealing, and decision-service checks the window at every claim (6).
  The run's own openings are left out when its flow proof is looked for: the first one, once measured,
  is the valve's newest metered run, and would otherwise stop the second.
  No lock is shared with a withdrawal. One committed after the last answer does not stop the opening
  already being sent, which runs to its own end; the next one is refused.
  With `AUTOMATIC_IRRIGATION_RUNNER_ENABLED` on at the platform, an actuator that does not name the plan
  gets no answer at all, so an older actuator cannot open a run unchecked. Switch it on at the
  platform before decision-service. The new actuator needs the new platform: an older one refuses the
  two new names in the request, and every automatic opening waits.
  Of item 7 the water source is read again there too. The field's water, and what was already
  delivered, are read by the runner before it asks ("The runner").
- **Rolling v321 back is refused** while a flow test or soak exists, or once any valve has changed its
  actuator, field or name: that time is kept nowhere else, and after a later re-apply an old proof would
  count again. The older code runs with v321 in place, so roll back the code and leave the schema.
- **Restoring a backup:** a full restore keeps a valve's times. A data-only restore of
  `irrigation_valves` (what `restore_postgres.sh --table` does) dates every valve anew, so no older
  proof counts and each flow is tested again. That stops runs; it never lets one through.
- The manual source had the same `-0.0` weakness. New ones are normalised before their digest; stored
  ones keep theirs, which is still computed the same way.
- No device was run. Weather and soil are simulated in the live tests.
