# ADR-0057 — Corrective findings, a farm asset register and as-built records in field-management-service

- **Status:** Accepted by the owner on 2026-12-24 (16:50 UTC); decisions 6 and 8, as written after that,
  on 2026-12-25 (20:04 UTC). Not deployed: acceptance applies no migration
  and switches nothing on, and v320 in Staging or Production needs its own approval.
- **Date:** 2026-12-24
- **Scope:** `services/field-management-service/` (`fm_farm_scope.py`, `fm_corrective_findings.py`,
  `fm_farm_assets.py`, `fm_as_built.py`, two `include_router` lines in `main.py`) and migration
  `v320_corrective_findings_assets_as_built.sql` with its down file.
- **Origin:** Farmland wave 5, `docs/farmland/PHASE2_BASELINE_main_35c305c2.md` section 07.

## Context

Main already held the inspection chain (pin, task, hand-off, evidence versions, review: v246, v274,
v275, v277, v295), equipment and its maintenance log (v23, v295), irrigation wells, pumps, machines
and hydraulic nodes (v168, v171), and stored irrigation specifications with a digest (v185).

What it did not hold:

- A reviewed inspection could say that something is wrong, and nothing followed: no owner, no due
  date, no proof that the problem was fixed.
- A tank, a road or a main line had no identity anywhere, and nothing related a pump to its well.
- Nothing recorded what was installed against what was designed.

## Decision

1. **A finding cites evidence, and closing it needs new evidence.** It is raised from an evidence
   version that a reviewer approved and that is still the task's current one, by task, version and
   digest. The life cycle is `open -> action_planned -> action_done -> closed`, with `reopened`
   after `action_done` or `closed`. A close names another approved evidence version of the same
   field, recorded after the action was completed.
2. **Separation of duties is in the database.** Only the named owner completes. Whoever completed
   any round of a finding cannot close it, and evidence that person approved does not count,
   whoever closes. v320's triggers refuse both for any writer; the routes only report the refusal.
3. **History is append-only.** A finding is one row and one row per event; the state is derived from
   the last event. `UPDATE`, `DELETE` and `TRUNCATE` are refused by trigger and revoked.
4. **Equipment work stays the platform's record.** A finding is on equipment when its evidence
   names it or its asset stands for it; if the two disagree, the finding is refused. It completes
   only when it names a `done` maintenance record of that equipment, performed on or after the day
   the round began (the finding, or its last reopening) and not used by an earlier round. This
   service reads that record and never writes one.
5. **An asset is an identity with revisions.** It may reference one existing row (equipment, well,
   pump, machine, hydraulic node). The reference is a tenant foreign key and the row is read live.
   An irrigation row's farm is read from its project, the project's field and the machine's own
   field. If any of them names another farm the row is refused, and so is one whose farm nothing
   names (`asset_reference_farm_unknown`). One row stands behind one asset that is not retired. A
   retired asset takes no new revision, child or as-built version.
6. **An as-built version shows its differences, and how much was compared.** It names the design by
   id and digest, and the comparison is stored with it. A version that differs is refused until it
   carries a reason, and the database refuses a comparison that leaves a measured value or a
   difference out. A design quantity nobody measured is stored as `as_built_unknown`.
   Every version says how many measured quantities were compared and which were not, and one with
   none reads `nothing_compared`, never a match.
   The design of an asset is written by sahool-platform, which owns
   `irrigation_system_specifications`: a request with `record: "asset_design"` to the existing
   `POST /api/v1/irrigation/engineering/commissioning/certificates` (added on 2026-12-25 and
   accepted that day). It names the asset, a field of the asset's farm, the
   drawing, and any of: flow, pressure, power, length, depth, internal diameter, volume, irrigated
   area, application efficiency. The key fixes the unit; what the drawing does not say is left out.
   A newer design is one entered later, whatever the date on the drawing. A design follows its field:
   when the field moves to another farm, the asset's list no longer shows it.
   The design is declared by a person: nobody checks the drawing. A retired asset, a road, a
   building, or an asset whose irrigation row is of another field takes none, and an as-built of
   another asset cannot name it. The register lists each asset's designs with what an as-built needs
   to name one. A manual irrigation plan still stores its own two quantities, the area and the
   efficiency, for a field and no asset.
   Where the asset's irrigation row leads to a field,
   the specification must be of that field (`same_field`). Where nothing links the asset to a
   field, the version stores `not_checkable`. A road or a building takes no irrigation
   specification.
7. **Ownership and access.** The five tables belong to field-management-service. The routes sit
   under the existing `/api/v1/field-tasks/` gateway location, so nginx and the platform's route
   budget are unchanged. No permission is added. A caller who is not an owner needs an active
   `farm_access_grants` row for the farm (ADR-0053), whatever `SAHOOL_FARM_SCOPE_ENFORCE` says.
8. **A due date that passes is told once.** Added on 2026-12-25 and accepted
   that day. The platform's scheduler reads the findings every hour and never writes them.
   An overdue finding becomes one row in `alerts` and one `alert.created` event in the same
   transaction: if the event cannot be written the alert is not kept, and the next hour tries again.
   The finding's severity sets the alert's (`critical`, then `warning` for major, `info` for minor).
   Work on the finding does not repeat it. Closing the finding or giving it another date resolves
   the alert, and a second delay is told again, also when the new date came and went between two
   runs. An alert that was resolved otherwise is not told again until the finding changes.

## Alternatives

- **Routes and tables in sahool-platform.** Refused: `platform_shrink_ratchet_guard.py` accepts no
  new platform table, and the domain route budget has little left.
- **A new service.** Refused: the evidence the rules read is here, and one transaction must see both.
- **A state column updated in place.** Refused: it loses who did what and when, which is the
  subject of the record.
- **A work order inside the finding.** Refused: v23 and v295 already are that system.
- **Copying equipment or pump attributes into the asset.** Refused: two copies drift.
- **A tolerance in the as-built comparison.** Refused for now: no accepted tolerance per quantity
  exists in the repository. A person states the reason instead.
- **Checking the clause.** The standards registry is code inside soil-service and offers no lookup
  route. The clause is stored as declared and every answer says `declared_not_checked`.
- **A reference to `irrigation_mainlines`.** Left out: no code writes that table.

- **An event from field-management-service itself.** Refused: nothing is written when a date passes,
  and that service has no scheduler and no alerts. The platform has both.

## Limits

- The alert's text is read in the platform. Outside it, people whose notification preferences list
  `alert.created` are only told that there is an alert: the event carries its type, field and
  severity, and the notification agent prints neither them nor the finding, as for every
  `alert.created`. The finding's named owner is not addressed in person. A pass can be up to an
  hour late.
- `api/routers/policy_learning.py` counts a resolved alert as useful to people. The alerts of this job are
  not counted there, whatever their state: no threshold made them, and the job itself resolves them.
- A writer with raw SQL can post-date `recorded_at` on inspection evidence (v274 does not set it),
  and so make old evidence look newer than the action. The inspection routes never write it.
- The parent-cycle check relies on READ COMMITTED, which the service uses. Two writers under
  REPEATABLE READ could each miss the other's change and close a cycle.
- Equipment, wells, pumps, machines and hydraulic nodes that an asset or a finding names can no
  longer be deleted: the foreign keys refuse it, also after the asset is retired.
- A `not_checkable` design is only known to be of a field on the same farm.
- An answer holds the newest 100 revisions and 100 as-built versions of an asset and says when it
  left older ones out. A retried command older than that answers 409 instead of the current state.
- An asset that is retired keeps the children it already has until each is moved.
- `actor`, the tenant and the role come from session settings that the connecting service sets, as
  in v275. The database checks that the writer is the caller named there, not who that person is.
- The recorder of the closing evidence may be the person who did the action. A different person must
  approve it, and a different person must close.
- Closing needs someone who completed no round of the finding. Where only two people work and both
  have completed a round, neither can close it: a third person has to.
- One finished maintenance record may complete two different findings on the same equipment. The
  rule against reuse holds within one finding.
- Raw SQL only: a measured value stored without its `value` object passes the comparison check. The
  routes don't write one.
- An asset's row is checked against every farm of the tenant, also with `SAHOOL_FARM_SCOPE_ENFORCE`
  on. So a caller can learn that a row is registered at, or belongs to, a farm they cannot see, but
  not which farm.
- With that switch on, some refusals read 404 instead of 403, because the caller no longer sees the
  row. The switch is off by default, and this service's live suite runs with it off but for one test.
- `maintenance_id` has no foreign key: the platform owns that table and may delete a record. The
  record's state is checked when the event is written and shown live afterwards.
- As-built evidence is a pin inspection on a field of the same farm. An asset outside every field
  needs a field nearby to carry the inspection.
- An as-built record is stored on an asset. A design with no registered asset has none.
- A wrong reference is corrected by retiring the asset and registering another.
- `v320` adds a unique constraint to `farms` and one to `irrigation_system_specifications`, which
  the platform owns. Both contain the primary key, so no existing row can violate them.
- The `sc_farm_scope` row policy exists only where v287 does. Its functions create it when v320 is
  applied after it, as MANIFEST orders. While v320 is in place v287's down file fails and changes
  nothing. v320's down file has to run first, and that one refuses once any row exists: from the
  first use on, v287 cannot be taken back without a retention plan for these rows.
- Until v320 is applied the routes answer 503. The service's readiness does not depend on it.

## Rollback

Remove the two `include_router` lines, then run the down file. It refuses while any row exists, so a
recorded finding, asset or as-built version is never dropped silently.
