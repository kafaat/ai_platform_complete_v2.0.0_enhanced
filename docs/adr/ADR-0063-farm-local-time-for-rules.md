# ADR-0063 — The hours of a farm are written on the farm's clock; what happened is kept in UTC

- **Status:** Accepted. The owner decided it on 2026-12-28: «التوقيت المحلي لقواعد التشغيل، وUTC
  للمرجعية والتوثيق، مع اشتراط اجتياز اختبارات التحويل وتأهيل A9 قبل النشر»; and answered «نعم» to
  «هل تعتمد إعفاء أوامر الإغلاق من قيود الوقت والعدد، وتأجيل الميزانية المائية لكل مزرعة إلى مرحلة
  ثانية؟». That does not merge, apply v338, convert a rule, state a farm's zone or deploy.
- **Date:** 2026-12-28
- **Base:** the fifth carrier at `2cebc4510`.
- **Scope of this step:** the automation rules of actuator-service (`_rule_day`, `_field_clock`),
  `shared/farm_clock.py`, migration v338, and the time zone in the two "new farm" forms.
- **Not in this step:** the day of the water ledger and of the daily water budget. It is still one
  setting for the whole server (`WATER_LEDGER_TIMEZONE`, default `Asia/Aden`), which is the farm's
  own day for every farm in Yemen and wrong for a farm elsewhere. See "What is left".

## The owner's table

| What | Clock |
|---|---|
| Irrigation schedules; windows that allow or forbid | the farm's |
| Daily water budget | the farm's day |
| Execution times, receipts, audit, synchronisation | UTC |
| How long a valve is open; safety limits | elapsed time |

## Rules

1. **The zone is the farm's**: `farms.timezone`, the IANA name of a place (`Asia/Aden`), found
   through the field the reading came from, inside the tenant; so a rule that names no field runs on
   the clock of whichever farm the reading is from. `UTC`, `localtime` and `Etc/GMT-3` are
   refused: the second is the server's own, and the third is three hours *ahead* of UTC. Nothing
   falls back to a phone, a server or a setting of the service.
2. **Each rule says which clock it is written on** (`automation_rules.time_basis`): `farm_local`, the
   default for a rule written from v338 on, or `utc`. v338 marks every rule that exists `utc`, so its
   hours do not move. A person converts it (below).
3. For a rule that opens, the clock governs `time_window_start/end`, `days_of_week` and the day
   `max_daily_runs` counts.
   `last_triggered`, `cooldown_sec`, `trigger_duration_sec` and the time a valve is open are elapsed
   time, and the command log is UTC, as before.
4. **No usable zone, no opening.** The rule is recorded `rejected` with `farm_timezone_missing`,
   `farm_timezone_invalid` or `farm_timezone_unreadable`, once per window.
5. **Hours, days and the daily limit do not hold back a close**, whatever the rule's clock, also in
   a rule from before v338. It does not ask for the farm's zone. Neither does the
   rule's `cooldown_sec` hold it back (owner, 2026-12-28). While the valve stays closed the same
   CLOSE is sent once per `ACTUATOR_DEDUP_WINDOW_SEC` (60 s; 0 means at every reading). The window
   does not hold it back after an opening, or when nobody can tell: the database gives no answer, or
   no CLOSE that may have reached the valve is on record. The sensor's condition and how long it must
   hold (`trigger_duration_sec`, counted anew after each CLOSE) stay as they are, so it goes out at the
   next reading that meets both. A valve opened by hand without the service knowing is closed when
   the window ends.
6. **When clocks are moved**, the hours are those on the wall. Of the hour that comes twice, a rule
   with hours opens in the first only, so it never has more time to open than on another day. In the
   hour that is skipped nothing opens, and nothing is moved to another hour in its place: a rule
   whose whole window is inside it does not open that night. (Yemen does not move its clocks.)

## Alternatives

- *A close waits for its hours, and only an unknown zone frees it.* The first version of this branch.
  Replaced by the owner's answer: a valve left open outside the hours of its closing rule stayed open.
- *Read every rule in local time from now on.* Moves the hours of existing rules by three hours
  without anyone having looked at them. Refused by the owner's text.
- *Store the zone with the rule.* Two places to state one fact about a farm, which then differ.
- *Convert the hours to UTC when the rule is written.* Right for Yemen, wrong twice a year elsewhere,
  and a window's day of the week moves with it.

## Converting a rule from before v338

Read-only list, with a role that sees every tenant (forced RLS otherwise shows nothing):

```sql
SELECT r.tenant_id, r.rule_id, r.name, r.field_id, r.action_device, r.action_command, r.enabled,
       r.time_window_start, r.time_window_end, r.days_of_week, f.farm_id, f.timezone
  FROM automation_rules r
  LEFT JOIN fields x ON x.field_id = r.field_id AND x.tenant_id = r.tenant_id
  LEFT JOIN farms f ON f.farm_id = x.farm_id AND f.tenant_id = x.tenant_id
 WHERE r.time_basis = 'utc'  -- without this line: also the rules written since
 ORDER BY r.tenant_id, r.field_id, r.rule_id;
```

A rule that names no field shows no farm here: it takes the clock of whichever field a reading is
from, so its hours are written for all of them at once. For each rule its owner answers one question:
were these hours meant as the farm's, or as UTC?

- *Meant as the farm's* (06:00 was to be six in the morning): set `time_basis = 'farm_local'` and leave
  the hours. The rule moves to the time that was meant.
- *Meant as UTC*: set `farm_local` and write the hours as the farm's clock shows them (03:00 becomes
  06:00 in Yemen). **If a window's start passes midnight on the way, its `days_of_week` move one day
  too**: 22:00 UTC on Monday is 01:00 on Tuesday. A rule with days and no hours needs hours written,
  or its day moves by three hours: 03:00 to 02:59:59.999999 in Yemen, with the same days.

One statement converts one rule: `$1` tenant, `$2` rule, `$3` and `$4` the hours and `$5` the days on
the farm's clock (all three NULL if it has none; days count from 0, Monday), `$6` the farm's zone. It
moves the day of the last run to the farm's, so that a rule with a daily limit of one, converted after
it ran, does not run twice in that day. A rule whose hours pass midnight may miss one night instead.
With a limit above one, convert it on a day of the farm in which it has not run yet: its count was
made for the day in UTC. Switch the rule off while converting it, and check the time it next opens at
before switching it on again. Run it with the tenant's context set, or as a role that passes RLS:
`UPDATE 0` means a rule that is not seen as well as one already converted.

```sql
UPDATE automation_rules
   SET time_basis = 'farm_local',
       time_window_start = $3, time_window_end = $4, days_of_week = $5,
       last_reset_date = (last_triggered AT TIME ZONE $6)::date
 WHERE tenant_id = $1 AND rule_id = $2 AND time_basis = 'utc';
```

A rule without hours, days and daily limit runs the same on either clock, but needs a zone to open
once converted. A closing rule needs no conversion.

## Before deployment

**While the condition of a closing rule holds, irrigation from that valve is cut short**, by hand, by
a governed command or automatically, until the condition ends or the rule is switched off. An OPEN that
was sent is closed at the next reading that meets the condition (and its `trigger_duration_sec`, if it
has one); one that still waits is refused (`superseded_by_close`, nothing sent), and an automatic run
ends there. A rule that nothing held back (no hours, days, daily limit or `cooldown_sec`) always did
this; one with a cooldown used to leave such a run alone until it ended.

A standing condition also sends its CLOSE, and writes a row, up to once per window. Two exceptions
send it at every reading: a window of 0, and a device that refuses every CLOSE and never took one. A
CLOSE that was sent and not confirmed counts as one that may have arrived: its repeat waits for the
window, unless the valve was opened since.

**List the closing rules that have hours, days, a daily limit or a cooldown, and show them to their
owners.** From
this version on they close whenever their condition holds. A pair "open at 06:00, close at 08:00" whose
closing condition is always true (`soil_moisture > 0`) then closes at 06:00 too, and in one reading
the CLOSE wins: that field is not irrigated. Its closing rule is replaced by the opening's own
`duration_sec`, which every opening already needs.

A9 qualification and the conversion tests (the owner's condition); then in this order, with
`FEATURE_AUTOMATION_RULES_ACTUATION` off until the end:

1. Give every field with an opening rule a farm, and every such farm its `timezone`. No screen or
   route does the second for a farm that exists.
2. Apply v338. It waits two seconds at most for the table; run it again if it gives up.
3. Deploy actuator-service. Before v338 it reads every rule in UTC, as today.
4. Convert the rules one by one.

An older image reads every rule in UTC, converted ones and new ones too, and says nothing. Switch the
feature off before rolling the service back.

### Eight scenarios for A9

From a study the owner supplied (`SAHOOL_Valve_Close_Research_AR.pdf`, 2026-12-28; it read `146ed05ca`,
before the cooldown was lifted from closings). "Tests" name what holds the scenario in software today,
in `tests_v9/test_actuator_open_duration_live_pg.py` and `services/actuator-service/test_*.py`.

| # | Scenario | Today |
|---|---|---|
| 1 | close, open, close within ten seconds, cooldown one hour | Tests: `test_a_close_is_repeated_at_once_only_after_an_opening`, `test_the_cooldown_of_a_rule_holds_back_an_opening_only` |
| 2 | a copy of a command, or a late one | Tests: `test_a_repeated_close_*`, `test_a_replay_refusal_*`; the device refuses an old counter |
| 3 | outside hours or days, past the daily limit, without a zone | Tests: `test_without_the_clock_of_the_farm_nothing_opens_and_every_close_goes_out`, `test_a_close_never_asks_for_the_clock_of_the_farm` |
| 4 | no record, no database, an earlier sending that failed | Partly. Tests: `test_a_repeated_close_without_a_record_of_the_first_is_sent`, `test_a_repeated_close_nobody_can_judge_is_sent`. **Not met:** a device that refuses every CLOSE gets one per reading, without a bound. While the database is down no rule can be read, so no rule closes: the device's own timer ends the water |
| 5 | an opening and a closing at once from two replicas | Tests: `test_an_open_of_another_replica_and_a_repeated_close_cannot_miss_each_other`, `test_two_replicas_share_one_close` |
| 6 | no sensor; then, separately, no network | **On a device only.** VALVE-LOCAL-TIMER-WAITS-FOR-THE-RECONNECT-01 |
| 7 | an acknowledgement that is late or missing | Tests: `test_a_late_ack_does_not_ack_and_materialises_expiry`, `test_a_newer_opening_does_not_clear_the_alarm_its_confirmed_close_does` |
| 8 | acknowledged, and the water still flows | **No code.** VALVE-CLOSED-IS-THE-RELAY-NOT-THE-WATER-01 |

## What is left

- The water ledger's day per farm, instead of `WATER_LEDGER_TIMEZONE` for the whole server
  (WATER-LEDGER-DAY-IS-THE-SERVERS-SETTING-01).
- A way to state or change the zone of a farm that exists (FARM-TIMEZONE-HAS-NO-EDITOR-01): ADR-0068,
  whose tab also converts a rule.
