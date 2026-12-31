# ADR-0068 — The tab «الري والصمامات»: a farm's clock and its valve rules, with three routes

- **Status:** Accepted for a branch. The owner answered «نعم أوافق مع رفع السقف» on 2026-12-31 to «هل
  توافق على بناء هذه الأربعة، مع رفع السقف إلى 626، في فروع مستقلة دون دمج أو نشر أو تطبيق هجرات؟».
  That does not merge, apply a migration, state a farm's zone, convert a rule or deploy.
- **Date:** 2026-12-31
- **Base:** `main` at `1c8da47b2`.
- **Builds on:** ADR-0063 (the farm's clock; a close is never limited) and ADR-0064 (farm settings).

## Why

ADR-0063 reads the hours of a rule on the farm's clock and opens nothing without one. No screen and no
route could state the zone of a farm that exists, show a rule, or convert one from before v338: each
needed a statement on the database.

## Three routes, and why no existing one can hold each

The owner's rule of 2026-12-29: «يتم الرفع في حالة وجود جدوى من اضافة مسارات و في حالة عدم امكانية
استيعابها ضمن خدمات او مسارات قائمة». The ceiling of domain routes goes from 623 to 626, by exactly
these. Modules stay at 689 and no other ceiling moves.

| Route | Why it is needed | Why nothing that exists absorbs it |
|---|---|---|
| `PUT /api/v1/farms/{farm_id}/timezone` | without a zone no rule on the farm's clock opens | `farms` has a route that creates a farm and routes that read. `PUT /api/v1/settings` writes rows of `settings` and never `farms`: a zone stored there would be a second statement of the same fact, which the actuator does not read. It also takes any value for a name it does not know, unchecked |
| `GET /api/v1/farms/{farm_id}/valve-rules` | a person must see a rule on both clocks before touching it | no route reads `automation_rules`: `/api/v1/automation/*` is the platform's own scheduler. `GET /api/v1/settings` lists rows of `settings`, to everybody in the company who may see settings, not by farm |
| `PATCH /api/v1/farms/{farm_id}/valve-rules/{rule_id}` | hours, days, daily limit, cooldown and conversion | no route writes a rule. `PUT /api/v1/settings` saves one named value of one farm, with a version of that value; a rule is five values and a clock that are only right together, and are checked against the farm's zone |

One route for both writes was looked at: the zone moves every rule of the farm and a rule moves alone,
and each has its own "what was seen". Folding them saves one route and makes a request that means two
things. Editing in actuator-service was refused: its routes are frozen (GATE-01), and a service that opens
valves is not where a person's settings belong.

## Rules

1. **What can be set:** the zone of the farm; for a rule that OPENS its hours, days, daily limit (1 to
   999, where 999 is "none") and cooldown (0 to 7 days); and the conversion of one old rule.
2. **What is never a setting:** that a close is allowed at any time; the safety limits on how long a
   valve is open; the emergency stop; that execution and audit are kept in UTC. Neither is the condition
   of a rule, its device, or whether it is on. Any other name is refused (`rule_value_is_not_a_setting`).
3. **A rule that closes takes no hours, days, limit or cooldown** (`close_rule_is_never_limited`). One that
   carries them from before is shown with a note that they have no effect.
4. **The hours of a rule on UTC are not edited, only converted.** Its limit and cooldown can be.
5. **A conversion is one rule at a time and one of two meanings**, both shown before and after, on both
   clocks: `same_time` (it keeps opening at the same moments; its days move when its start passes
   midnight) or `same_hours` (the figures were meant for the farm; the moments move). The person picks
   one and confirms having looked. The day of its last run becomes the farm's, as the actuator counts
   it: past midnight, that of the evening its hours began on. A rule with a daily limit above one is
   refused on a day it has run (`rule_ran_today`), as ADR-0063 asks. Where the clocks move, `same_time`
   holds until they do, and the form says so. The screen offers no way back.
6. **Nobody saves over what they did not see.** A rule carries a `version`, a digest of its values, of what
   it does and to what (on or off, condition, device, field) and of the farm's zone and offset. The zone
   is saved against the zone that was read and against `rules_version`, the versions together of the
   opening rules on the farm's clock: a rule converted or changed in between moves with a zone its person
   chose without it. Either is answered 409, and the screen reloads. A run of a rule changes no version.
7. **Every change is kept**: account, time, before and after, in a row of its own in `settings`
   (`fs1t:<farm>:<n>`, `fs1v:<rule>:<n>`), in the transaction of the change. If it cannot be written, the
   change is not made. The general settings route neither lists nor writes these rows.
8. **Who:** `SETTINGS_VIEW` on the farm sees, `SETTINGS_MANAGE` on it changes, as in ADR-0064: a manager
   needs a grant on that farm. Any other farm answers 404.
9. **A rule belongs to the farm of its field; without a field, of the field its valve is registered in.**
   A rule on no farm never runs. The number of these is told to who has every farm.
10. **Unknown stays unknown.** Without a usable zone the other clock is shown as «غير معروف».

11. **A command never waits for a save.** `device_commands_log` names its rule, so queueing a command, a
   close too, locks the rule's row FOR KEY SHARE. A save therefore takes `FOR NO KEY UPDATE`, never
   `FOR UPDATE`, and only on an opening rule of that farm. The actuator's own note of a run does wait for
   it, and it for the note. A zone locks no row but its farm's, by an UPDATE of a column that is no key.
   The whole save waits 2 s for a lock and runs 5 s in one statement (503, nothing saved); the database
   ends one that stands idle for 5 s.
12. **An empty box is not "no limit".** «بلا حدّ» is chosen by itself; a figure that cannot be read, in
   Latin or Arabic digits, keeps Save off and says why.

## What the owner of a rule is told, and is not stopped by

Hours that pass midnight; the rules that a first zone lets open; a close that carries hours, days, a limit or a cooldown; no zone; still on UTC;
stored days that are no days; and an opening and a closing threshold on one valve that leave no band
between them. How wide a band should be is the agronomist's number and is not guessed.

## No migration

`farms.timezone` (v34), `automation_rules.time_basis` (v338) and `settings` hold everything. The zone is
written by field-management-service, which owns `farms`, as one more routine of its catalogue
(`migrations/helpers/owner_calls_v7.json`); the platform owns `automation_rules`.

## Limits

- Moving the zone also moves the farm's day in what is kept by that day. After a move to an earlier clock
  (east) a new day of the farm may begin at once, and a rule's daily count with it.
- In a farm whose clocks move, the hours in UTC on the screen are today's.
- An opening that the actuator is sending at the moment its rule is converted is still noted on the UTC day
  it was read with. Between midnight and the farm's offset (03:00 in Aden) a rule limited to one run a day
  can then open a second time that day, once, if its cooldown has passed. Convert while the actuation of
  rules is off (step 1 below), or outside the rule's hours.
- Rules are not created, deleted, switched on or off here.
- The phone app has no such screen.

## Before deployment

1. The conditions of ADR-0063, among them the qualification of A9. `FEATURE_AUTOMATION_RULES_ACTUATION`
   stays off until the end.
2. v338, then actuator-service, then this platform and the web app. Before v338 the list is shown and a
   conversion is refused with the reason.
3. If `SAHOOL_OWNER_CALLS=required` is or will be in force: run the installation of
   `scripts/staging/writer_cutover.py` again first, or saving a zone fails for want of its routine.
4. v287, or a manager who does not own the company sees no granted farm.
5. The platform's image must hold the zones, or every zone is refused. It names no `tzdata` of its own; its
   base, `python:3.11-slim-bookworm`, installs Debian's (read in the base's Dockerfile, not in a built
   image). Check `python -c "import zoneinfo; zoneinfo.ZoneInfo('Asia/Aden')"` in the image.
6. Show their owners every rule whose hours pass midnight, and every close that carries hours, days, a
   limit or a cooldown. Then the zone of each farm, then the conversions, one by one.
