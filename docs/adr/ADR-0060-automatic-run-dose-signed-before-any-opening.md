# ADR-0060 — An automatic irrigation run carries numbers a person signed, computed twice

- **Status:** Proposed. The owner has not accepted this ADR. Three of its values are owner
  decisions already (below). Everything is behind `AUTOMATIC_IRRIGATION_RUN_ENABLED`, off by default.
- **Date:** 2026-12-24
- **Base:** `main` at `4acef527` joined with the farm and irrigation carrier (#2038), `803d750e`.
- **Scope:** `shared/automatic_irrigation_run.py`; the platform's `irrigation_engineering_workspace.py`,
  `irrigation_state_guard.py`, `irrigation_models.py` and `routers/irrigation_recommendation.py`;
  decision-service's `persistence.py` and `main.py`; the flag in `docker-compose.v9.yml` and
  `.env.example`.
- **Origin:** branch `claude/automatic-run-dose-source-20261224`, slice S3 of the Farm180 loop.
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

## Proposed, owner to confirm

Each value has one home, `shared/automatic_irrigation_run.py`.

| Question | Proposed |
|---|---|
| How recent must the metered run be? | 30 days, counted to the END of the window (`FLOW_EVIDENCE_MAX_AGE_DAYS`) |
| May the window outlive the evidence? | No: neither the water evidence's validity nor the flow's |
| Does a single opening need a soak? | No; the run then states no soak |
| Rounding | The total time is cut down to whole seconds and shared equally by the fewest openings |

## Decision

1. **The platform seals `automatic_execution_source`** when a request names `automatic_execution`,
   which holds a season and a window and nothing else. Every number comes from a record: the net
   depth from the advice, efficiency and area from the field, the valve from `irrigation_valves`,
   the flow from that valve's newest verified `measured_meter` run (volume over confirmed time).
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
   made (409). The two services share names and limits, not arithmetic, so one mistake cannot approve
   itself. At plan time the run must also fit what is LEFT of the window.
5. **Only the signed run can be planned.** A decision that carries a source accepts one operation,
   `automatic_irrigation`, with every term equal, the same window, exactly the signed actuator and no
   zone. That operation is refused on any decision without a source, with the flag on or off.
6. **Only a person approves it.** The key joins `SELF_APPROVAL_EXCLUDED_VALUE_KEYS`; in addition the
   approver must come from a verified access token, in every environment, and may not be the
   creator, whatever the separation-of-duties switch says. The policy bridge has no such token, its
   decision type is refused a source, and its net-depth plan is refused on a decision that has one.
7. **It opens nothing.** An execution request that opens water under such a plan is refused
   (`automatic_run_has_no_runner`) until the runner exists. A close stays free.

## What no table records today

| Evidence | Finding | Where it would go |
|---|---|---|
| A field's soak, who set it, when | No column or table. Every run of two or more openings is refused (`automatic_soak_missing`) | An append-only table keyed by tenant and field: `soak_sec`, `set_by`, `reason`, `set_at` |
| A commissioning test per valve | `irrigation_commissioning_tests_v2` has no writer and no valve or device column | Add `valve_id`, `actuator_device_id` and a measured flow in m3/h, with a writer |
| A metered run per valve | The place exists (`as_applied_irrigation_runs` with its truth), but `record_automatic_irrigation_as_applied` has no runtime caller (ADR-0049) | The settlement slice (S4) |

So in production no valve has an accepted proof yet, and switching the flag on refuses every
automatic run by name. The first proof has to come from a commissioning test, or from a metered run
that somebody opens under another authority.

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
- Both services read one switch. If only the platform has it on, decision-service refuses to store
  the decision; nothing half-enabled runs. Helm does not carry the switch yet.
- The window check counts openings and soaks, not the time to confirm each close. The runner (S5)
  must stop at the window's end.
- The flow is the average of one run. Pressure that changes during a longer run is not modelled; the
  meter at settlement is what says how much was delivered.
- The meter wins over flow x time when they disagree (ADR-0049), and is accepted as proof here too.
- `set_by` names whoever set the soak. That the person is an agronomist must be enforced where the
  soak is written, once it has a place.
- The reservation reads `max_irrigation_mm`. This source has `target_depth_mm` (gross) and
  `target_volume_m3` instead, and refuses that key in a plan: S4 and S5 must read the signed volume.
- No device was run. Weather, soil and (in one test) the soak are simulated in the live tests.
