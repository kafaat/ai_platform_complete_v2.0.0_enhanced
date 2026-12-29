# ADR-0064 — Agronomic values a farm sets for itself: with unit, limits, who decided and what was there

- **Status:** Accepted for a branch. The owner answered «نعم أوافق للأشياء المماثلة و التى تتطلب ذلك»
  on 2026-12-28 to «هل توافق على أن أبني المرحلة الأولى من الإعدادات في فرع مستقل، باختباراتها ومراجعة
  مستقلة، دون دمج أو نشر أو تطبيق هجرة؟», and «نعم قوم بعمل ماتراه مناسب» the same day to building one
  version out of draft #2223 and `claude/agronomic-settings-20261228`. That does not merge, set a value
  or deploy.
- **Date:** 2026-12-28
- **Base:** the branch of ADR-0063 (`claude/farm-local-rule-time-20261228`, `b1249e64c`).

## Why

Some values belong to an agronomist and to one farm, and stood in the code as a constant or as
"no agreed limit" (`TWO-PROBES-NO-AGREED-TOLERANCE-01`). The table `settings` existed, took any value
for any key, was read by nobody for these, and kept no earlier value.

Two versions of this were built on one day. Draft #2223 stored a value per farm, with versions, in the
rows of `settings` and without a migration, and its screen chose the farm. The branch
`claude/agronomic-settings-20261228` stored one value per company, kept the changes in a new column
(v339), and had the readers. This one takes the storage of the first and the readers of the second.

## Rules

0. **A value is one farm's.** A field has the values of the farm it is on when it is read. A field
   without a farm has none, and so has a farm that set none.

1. **One list**, `shared/agronomy/agronomic_settings.py`, for writer, readers and screen: name, unit,
   minimum, maximum and where the value is used. What is not on it is a setting as before, with
   six refusals (422) of what was saved until now and then broke a reader or was read by none: an
   alert threshold that is no number, that no reading can reach or that has no known name; a name
   with a space at either end or a character that is not seen, or that differs from an agronomic one
   in case; a name that begins with `fs1`, which belongs to these values; text the database cannot
   hold; a value over 256 KB; and `irrigation/water_report_times_since`, which the water ledger itself
   writes and trusts. A row that was stored under such
   a name before can no longer be changed through the route. A threshold sent as text (`"20"`) is still a number.
2. **Unset is unset.** Nobody has set anything on the day this is deployed, and the system then does
   what it did before. No default and no suggestion is shown.
3. **The limits keep typing errors out.** They never pass a limit of safety or of the owner: advice
   ages stop at the owner's maxima of 2026-12-26 (24, 48 and 72 hours). They recommend nothing.
4. **A value names who decided it** (`decided_by`), and is refused (422) without, or with control
   characters or marks that turn the direction of the text after them.
5. **A value that cannot be read is not unset.** Each reader names it: see the table. A stored value
   that is no value stops the work it is for and no other. A spoilt row of a change is shown as spoilt
   and stops nothing: the keys of these rows, not what is in them, count the versions.
6. **The previous value is kept.** The value stands in the row `fs1:<farm>:<setting>` of `settings`
   and each change of it in a row of its own, `fs1r:<farm>:<setting>:<version>`: before, after, account
   and time, written in the same transaction. No migration, no new table and no new route: the owner's
   ceilings stay as they are.
7. **Nobody writes over a change they did not see.** The list is read in one statement, so
   that a value never comes with the version of the next one. A save names the version its form was
   opened with, and the form cannot save once that is no longer the last one; another one in
   between is answered with 409. The versions are counted in the changes, so a value that somebody
   spoilt in the database is shown as spoilt, stops only its own work, and can be replaced on the screen.
8. **A result says when a setting had a part in it.**
9. **Who may save:** `SETTINGS_MANAGE` on that farm; who may see: `SETTINGS_VIEW` on it. The farms of a
   person are the ones the server knows (ADR-0053), whatever `SAHOOL_FARM_SCOPE_ENFORCE` says: the owner
   has all, a manager those granted. Any other farm answers 404. The company's list of settings does
   not show the rows of farms. That list now gives the real values to everybody with `SETTINGS_VIEW`,
   also to a viewer or a worker; before, every value in it was read as `{}` because of a fault.

| Setting | Range | Unset | Set | Cannot be read | Said in |
|---|---|---|---|---|---|
| Accepted difference between two moisture sensors of one depth | 0.1–10 points | any difference is a dispute | not a dispute up to it; the lower of two channels of one probe that read at one instant starts the water day | the soil snapshot: as unset. The water day: no new start from readings that differ; one that is stored stays | the snapshot's `conflicts[].accepted_difference`; the day's note `calibrated_difference_accepted:<points>` |
| Smallest NDVI change between two images drawn as a change | 0.02–0.2 | 0.1, the service's | that value, unless the request names one | 0.1 | `thresholds.slight_from` |
| Age of advice at the start of an execution, by kind | 1 h to the owner's maximum | the deployment's own limit alone | the shorter of the two | the start of that work is refused | `advice_older_than_farm_limit` |
| Lowest acceptable application efficiency, by irrigation method | 20–95 % | no minimum | a warning beside manual advice; an automatic run is not sealed | the same warning, by its own name; no automatic run | the advice's `limitations` and `application.farm_minimum_efficiency`; the refusal `automatic_application_efficiency_below_farm_minimum` |

## What follows from it

- **A stop is never held**, neither by an age nor by an age that cannot be read. A device's close and a
  plan to stop are not asked at all. A person who is sent to stop under a plan to irrigate is asked,
  as before, whether the field is still the one of the advice, but decision-service names no work
  (`operations: []`), and no setting is then read. The plan's own zone names are taken as they are,
  in one word or several, here and where water is reserved.
- An old decision-service does not say what is being done; the shortest age that is set then holds,
  for a person's stop under a plan to irrigate as well. Deploy decision-service before a farm sets an age,
  and apply its migration 042 before that version: without it a request that has an end fails with a server error and
  opens nothing; stops are not affected.
- **A run that is over is not measured again.** The age is asked when a manual run is made, approved and
  started. At confirm only the field and the deployment's own limit are asked, and recorded.
- The refusal of an age names the farm's limit in hours.
- Moving a field to another farm changes its values at the next reading, like a change of the value.
- A changed value counts from the next snapshot, water day, question or sealing. A run that is already
  sealed is not measured again against a changed efficiency minimum; approval and its other checks stay.
- **A stored water day keeps the difference its note names.** Its evidence is asked for again on
  every pass; a farm that later accepts less, or nothing, does not change such a day. A day whose
  sensor stood alone names none: when another channel of that instant arrives later, the day stands
  for as long as the farm accepts their difference, its row does not say so, and it is withdrawn
  when the farm no longer does. Without the setting it would be withdrawn on that arrival.
- The farm's age limit is read when an execution is requested. The request keeps the end of that
  time (decision-service migration 042), and a device adapter that claims it later is refused
  (`advice_older_than_farm_limit`). A limit the farm changes in between counts from the next
  request; the longest age of a request bounds that time (`DECISION_EXECUTION_REQUEST_MAX_AGE_S`,
  one hour unless set). A stop keeps no end and waits for none.
- With three sensors, the reading that is chosen is compared with each of the others. Two that lie on
  either side of it may be further apart from each other than the accepted difference.
- The NDVI value governs the change map. No alert is raised from the change between two images today;
  the vegetation alert keeps its own thresholds.

## Not settings

Safe close, emergency stop and opening limits; the rule of 60 % of the field; missing evidence, such
as the Farm180 installation; code faults. The day of the water budget follows the farm's zone
(ADR-0063, phase two) and has no setting of its own.

## Alternatives

- *A table of its own for these values.* A second place for the settings of one tenant.
- *History written by a trigger into a column* (v339, the second version above). It cannot be
  forgotten by a writer, but it needs a migration before the first value can be saved. Here one route
  writes these rows and refuses their names to every other request. A statement typed into the
  database leaves no change; that is so for every table without a trigger.
- *History in a table of its own.* The platform may get no new domain table without the owner's
  exception.
- *One value for the company.* Two farms of one company may have other sensors and other methods.
- *One row for all values of a farm, or of a kind.* One spoilt number then stops the others, and two
  people who change different numbers meet.
- *An event for each change* (#2223). Nobody consumes it, and readers of the company's events need not
  have the farm.
- *The age limit inside the signed policy of the receipt* (#2223). A change of the number then voided
  every advice in waiting, and a stop was refused with it.
- *Defaults from the literature.* Then nobody could tell a decision from a guess.
- *Limits in the screen only.* The API is open to every client that may save.

## Before deployment

- No migration. The platform, soil-service, raster-service and decision-service are independent: a
  service from before this step does what it did. One order matters once an age is set: the
  decision-service of this step first (see "A stop is never held").
- A manager needs a grant for the farm (v287) to see or set its values; without v287 only the owner can.
- Rollback: an older platform reads none of these rows, but lists them among the company's settings
  and could write one if somebody sent its exact name.

## What is left

- The answers of the API say when a setting had a part; two web panels do not show it yet, because open
  drafts edit their files: the soil panel (`accepted_difference`) and the change map (`slight_from`).
- A screen for irrigation rules and valves (phase two) needs three routes, and the ceiling of domain
  routes raised by the owner.
