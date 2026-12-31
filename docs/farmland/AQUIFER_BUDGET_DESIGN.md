# Shared-aquifer budget on the existing allocation source — design

Gap: `IRRIGATION-AQUIFER-ALLOCATION-UNVERIFIED-01` (issue #1648). Madar #322: the software is
tested against a **declared synthetic** budget, while real operation stays tied to an
**approved** budget. A well pumping test is never evidence of a shared-aquifer share.

Measured on the worktree base `58c2cb22`. Paths are relative to the repository root;
`SP` = `services/sahool-platform`.

## 0. What already exists and what it does not do

| Fact | Evidence |
|---|---|
| The volumetric allocation source already exists: `irrigation_water_allocations`, one row per tenant / water source / season / day, with `daily_allocation_m3`, `daily_used_m3`, seasonal columns, `source` and `evidence`. | `migrations/v170_water_source_well_digital_twin.sql:71-89` |
| It is tenant-isolated with ENABLE + FORCE RLS and a fail-closed `WITH CHECK`. | `migrations/v170_water_source_well_digital_twin.sql:122-136` |
| The database already refuses `daily_used_m3 > daily_allocation_m3`. | `migrations/v170_water_source_well_digital_twin.sql:78` |
| ADR-IRR-F01 makes it the only allocation system of record, forbids a second one, and forbids turning it into a per-field flow/priority ledger. A benign `ADD COLUMN` is allowed. | `docs/architecture/ADR-IRR-F01-OWNERSHIP.md:26`, `:46`, `:48-55` |
| CI enforces the forbidden columns (`allocated_flow_m3h`, `allocated_flow_lps`, `priority`, `allocation_basis`, `allocation_share_pct`, `farm_id`, `field_id`). | `scripts/ci/irrigation_convergence_guard.py:60-69`, `:137-143` |
| No Python code reads or writes `irrigation_water_allocations` today; the well capability builder takes an allocation dict from its caller. | `SP/api/canonical_well_capability.py:263-274`, `:329-341` (grep over `services/` finds no SQL on the table) |
| A source's self-reported `aquifer_safe_yield` JSONB is read for provenance only and never grants flow. | `SP/api/canonical_well_capability.py:58-112` |
| Every field bound to an active well source is blocked with `AQUIFER_ALLOCATION_UNVERIFIED`, on daily and hourly MPC. | `SP/api/irrigation_source_binding.py:71-125`; `SP/api/routers/irrigation_mpc.py:263-283`; `SP/api/irrigation_runtime_orchestrator.py:363-366`, `:456-464` |
| The reservation path already has an opt-in period-volume seam: an owner-side resolver returns `PeriodVolumeBudget` (quota net of settled use, before outstanding reservations); the adapter counts outstanding reservations under the same lock. | `SP/api/irrigation_capacity_reservation.py:64-85`, `:103-128`; `SP/api/irrigation_reservation_adapter.py:186-188`, `:224-226`, `:266-301` |
| That seam counts reservations **on one hydraulic node only** (`OVERLAP_WINDOWS_SQL` filters `resource_node_id = $2`) and locks per node. | `SP/api/irrigation_reservation_adapter.py:55-64`, `:251-256`, `:286-288` |
| The reservation lifecycle is reserved/active/released/expired/cancelled, driven by the v205 transition function. | `migrations/v195_irrigation_capacity_reservation_core.sql:82-83`; `migrations/v205_irrigation_reservation_runtime_hardening.sql:109-131`; `SP/api/irrigation_reservation_lifecycle.py:9-46` |
| Capacity evaluations are immutable after insert. | `migrations/v205_irrigation_reservation_runtime_hardening.sql:59-69` |

The missing pieces are therefore: an **authority** on the allocation row (who approved it,
which version, for what validity, revoked or not); a **shared identity** so wells on the same
aquifer draw on one budget instead of each well's node; and an **accounting rule** that does
not count consumption twice.

## 1. How an approved budget binds to the existing allocation source

Binding: the approved budget **is** an `irrigation_water_allocations` row. No new ledger.
The row keeps its existing meaning (one day's volumetric quota for one water source and
season, plus proven use); v293 adds the authority to it:

| Concern | Column (v293) | Rule |
|---|---|---|
| Kind | `budget_kind` | `NULL` = a legacy quota with no aquifer authority (unchanged behaviour: the well stays blocked). `approved` = issued by a water authority. `declared_synthetic` = a test budget declared as such. |
| Authority | `budget_authority_ref`, `budget_approved_by`, `budget_approved_at` | Required and non-blank when `budget_kind` is set. A synthetic row must use `synthetic:` references; an approved row must not. |
| Shared resource | `shared_resource_ref` | The authority's aquifer identifier. Required when `budget_kind` is set, and canonical: `^[a-z0-9][a-z0-9:._-]*$` (no upper case, no whitespace), so one aquifer has one spelling for the exclusion constraint and for the aquifer lock (`aquifer_lock_key` refuses any other spelling). |
| Version | `budget_version` | Required. Any change to the quantity, period, validity, authority, shared resource, source, season or date of a budget row is refused unless the version changes in the same statement (trigger). |
| Validity period | `budget_valid_from`, `budget_valid_to` | Both required, `to > from`. A window outside them has no budget. |
| Accounting period | `quota_period` (`tstzrange`) | The explicit instant interval of this row's quota, at most 25 h. `valid_date` is a `DATE` with no time zone (`v170:76`); the explicit range removes that ambiguity and must sit within one day of `valid_date`. |
| Revocation | `budget_revoked_at`, `budget_revocation_reason` | One-way. A revoked row is never deleted and can only be reinstated with a new version. |

Database invariants added by v293 (all enforced as constraints or a trigger, not in Python):

- one budget row per aquifer per instant: `EXCLUDE (tenant_id =, shared_resource_ref =,
  quota_period &&)` over every budget row, **revoked included**, so proven use for an aquifer
  and period lives in exactly one row and a revocation cannot be dodged by issuing a fresh row
  with zero use;
- one budget row per water source per instant: `EXCLUDE (tenant_id =, water_source_id =,
  quota_period &&)`, so a field's well source resolves to one budget, never two;
- a budget row is not deleted (revoke instead), cannot be demoted to a legacy row, and its
  `daily_used_m3` never decreases;
- `seasonal_allocation_m3` is `NULL` on budget rows. In v170 each daily row carries its own
  seasonal pair (`v170:79-80`), which cannot express one season-wide ceiling consistently
  across rows; a seasonal aquifer budget is the set of its approved period rows.

## 2. One shared-resource identity at lock time and at evaluation time

The shared identity is the authority's aquifer reference, `shared_resource_ref`, resolved
the same way on both paths:

```
field --(field_irrigation_source_assignments, active, source_type='well', overlapping the window)-->
water_source_id --(budget row of that source whose quota_period contains the window)-->
shared_resource_ref
```

This is the same assignment predicate that `aquifer_allocation_blocker` uses
(`SP/api/irrigation_source_binding.py:84-94`: `status='active'`, `source_type='well'`,
`valid_from < end`, `valid_to IS NULL OR valid_to > start`), so the gate and the budget agree
on which wells a field draws on. Wells hang off a water source
(`migrations/v168_irrigation_engineering_foundation.sql:44-65`, `irrigation_wells.water_source_id`),
so every well of one source resolves the same row; two sources that claim the same aquifer
cannot both hold a budget for the same period (exclusion constraint in §1). A field bound to
two well sources is refused as ambiguous rather than summed.

**Scope limit — one water source per aquifer per period.** Because the aquifer exclusion
covers every budget row, an aquifer can be budgeted through only one water source at a time.
Wells registered under a second water source on the same aquifer cannot share that budget:
their fields resolve no budget and stay blocked (fail-closed). The identity answer above
therefore holds for wells under one source; multi-source aquifers are owner decision O6.

- **Evaluation time (MPC read):** `irrigation_source_binding.remaining_aquifer_allocation` resolves the
  row and counts reservations bound to `shared_resource_ref` (§3).
- **Lock time (reservation):** the resolver handed to the existing
  `reserve_and_request_dispatch_db(resolve_period_volume_budget=...)` takes
  `pg_advisory_xact_lock` on `(tenant, 'aquifer_shared_resource', shared_resource_ref)` with the
  existing key scheme (`SP/api/irrigation_capacity_reservation.py:131-145`), then re-reads the
  row `FOR SHARE` after the lock. The adapter has already locked the hydraulic nodes in their
  canonical order (`SP/api/irrigation_reservation_adapter.py:251-256`); the aquifer lock is
  always taken after them, so every reserver takes locks in the same order. Before the nodes comes
  the field's water-source lock, which every writer of its sources takes too (v353, ADR-0067).
- **Persisted binding:** the adapter already records
  `derating_factors.period_volume_budgets[<node>]` on the immutable evaluation
  (`SP/api/irrigation_reservation_adapter.py:280-285`, `:337`). v293 adds
  `shared_resource_id` to that entry. The aquifer-wide read joins reservations to their
  evaluation and keeps the ones whose entry for their own node names the aquifer, so each
  reservation is counted once, at the node that carried the budget.

A request that budgets two of its resources against the same shared resource is refused
before any write (`SHARED_RESOURCE_BUDGET_DUPLICATED`): the second evaluation could not see the
first's not-yet-inserted reservation, and both persisted rows would later be counted.

## 3. Available share without double counting

```
remaining_m3 = share_m3 − used_m3 − unsettled_reserved_m3 − unbooked_use_m3   (never below 0)
share_m3              = budget row daily_allocation_m3
used_m3               = budget row daily_used_m3            (proven, settled consumption)
unsettled_reserved_m3 = Σ reserved_flow_m3h × hours, clipped to quota_period,
                        over reservations in state reserved/active bound to shared_resource_ref
unbooked_use_m3       = real use on the manual runs' append-only events that no settlement booked,
                        above any reservation still held for the run (ADR-0046)
```

Consumption moves from the third term to the second in one transaction, through
`irrigation_source_binding.settle_aquifer_reservation`: under the aquifer lock it locks the budget row
`FOR UPDATE`, adds the proven volume to `daily_used_m3`, and moves the reservation
`active → released` through the existing transition function
(`migrations/v205_irrigation_reservation_runtime_hardening.sql:109-131`). Either both happen
or neither. A second settlement of the same reservation fails because the reservation is no
longer `active`. A reservation that expired or was cancelled leaves the third term without
adding to the second. An `active` reservation whose window has passed stays counted until it
is settled, which errs toward refusing.

"Never counted twice" holds for reservations settled through `settle_aquifer_reservation`.
Before v298 the database did not enforce it for other exits: an `active` budgeted reservation
could leave the lifecycle without recording use, through the adapter's dispatch-failure
compensation (`state IN ('reserved', 'active')` → `cancelled`) or a plain v205 transition
`active → released|cancelled`
(`migrations/v205_irrigation_reservation_runtime_hardening.sql:118-119`), so water drawn on it
was **under-counted**. With v298 (owner decision O8, atomic settlement) an aquifer-charged
reservation leaves `active` only as `released`, and only in the transaction that recorded its
settlement on the reservation row (`aquifer_settled_*`); see §6 O8.

The reservation path follows the `PeriodVolumeBudget` contract as written
(`SP/api/irrigation_capacity_reservation.py:64-70`): the resolver returns
`share_m3 − used_m3`, and the adapter adds the aquifer-wide outstanding reservations it reads
under the lock. The same SQL constant serves both paths, so the MPC read and the reservation
check count the same set.

v170 refuses proven use above the quota (`v170:78`). Settlement does not cap or hide it: the
transaction fails, the reservation stays `active` and stays counted. Recording overuse is an
owner decision (open issue O3).

## 4. Daily and hourly MPC read the same version; re-verification at reservation

> **Status (independent review of #1682, 2026-11-29; updated 2026-11-29):** the reservation
> seam below is certified on PostgreSQL and the **governed entry point now enforces it**:
> `reserve_authoritative_intent` (`irrigation_authoritative_reservation.py`) resolves the
> target's field (a `management_zone` through `management_zones.field_id`), asks
> `aquifer_allocation_blocker` on the caller's tenant-scoped connection, and for a field that
> draws on a well marks the path's origin `source` node and passes
> `aquifer_period_budget_resolver(..., allow_synthetic=False)` with the planned
> `aquifer_budget_digest` (missing → `AQUIFER_BUDGET_DIGEST_REQUIRED`, reservoir origin →
> `AQUIFER_BUDGET_NODE_NOT_SOURCE`, unresolved binding → `WATER_SOURCE_BINDING_UNRESOLVED`).
> A field without a well reserves exactly as before. Still open: that entry point has **no
> production caller** (no route or worker reserves through it), and `settle_aquifer_reservation` /
> `revoke_aquifer_budget` have no production caller: no production path moves a reservation to
> `active` or `released` (the only lifecycle worker expires elapsed `reserved` rows, which then
> stop counting without proven use). Tracked as `IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01`;
> certified in `tests_v9/test_aquifer_budget_live_pg.py` (`test_governed_reservation_*`).

- Both MPC paths call `remaining_aquifer_allocation(conn, tenant_id, field_id, start, end)`.
  The exclusion constraints leave at most one budget row per source per instant, so for one
  accounting period both read the same row and version. The view carries `budget_digest`
  (budget identity only: row, version, authority, shared resource, kind, share, period,
  validity) and `digest` (the whole view including the moving numbers).
- A window that crosses a `quota_period` boundary returns `None`: no single version covers
  it. A daily plan spanning several periods asks per period. An hourly plan normally sits
  inside one period.
- At reservation the resolver **requires** `expected_budget_digest` (the `budget_digest` of
  the view the plan used; no default, blank refused with `AQUIFER_BUDGET_DIGEST_REQUIRED`).
  If the row was re-versioned, revoked or replaced after the plan, it refuses with
  `AQUIFER_BUDGET_VERSION_CHANGED`, or with `PERIOD_VOLUME_BUDGET_REQUIRED` when no active
  budget covers the window. Volume is re-checked under the lock regardless.
- The budgeted resource must be a `source` hydraulic node (`AQUIFER_BUDGET_NODE_NOT_SOURCE`),
  so a valve, zone or junction never carries the aquifer charge. With v297 (owner decision O7)
  the node must also name the field's own water source: `AQUIFER_BUDGET_NODE_SOURCE_UNBOUND`
  when its `water_source_id` is NULL, `AQUIFER_BUDGET_NODE_SOURCE_MISMATCH` when it names
  another source. See §6 O7.
- A `declared_synthetic` budget is visible to the read (with `operational_authority=False`)
  but the reservation resolver refuses it with `AQUIFER_BUDGET_SYNTHETIC_NOT_OPERATIONAL` unless
  the caller passes `allow_synthetic=True`. Only certification tests pass it. Real dispatch
  needs an `approved` row.
- MPC wiring (track 2). `aquifer_allocation_blocker` is unchanged; both MPC paths consult
  the budget only when it returns `AQUIFER_ALLOCATION_UNVERIFIED`, through
  `irrigation_source_binding.approved_aquifer_plan_budget(conn, tenant_id, field_id, start, end)`:
  - A plan window spans several quota periods (a 1–14 day daily plan, a 1–72 h hourly plan).
    `aquifer_plan_budget` walks the live periods in order, reads each with
    `remaining_aquifer_allocation` (the same row and version a reservation re-verifies), and
    returns `None` on any gap, revoked or expired period, change of well source or
    ambiguous field. Its `remaining_m3` is the **smallest** period remainder: a plan whose
    total volume fits it fits every period wherever the volume lands. This is conservative
    for multi-day plans (a week is capped by its tightest day); per-period placement would
    need the solvers to map days/hours to quota periods.
  - Only an all-`approved` plan counts; a declared synthetic budget, no budget, or a read
    failure keeps `AQUIFER_ALLOCATION_UNVERIFIED`.
  - Daily (`SP/api/routers/irrigation_mpc.py`): the share becomes the solver's existing
    horizon budget `season_budget_mm` (m³ → mm on `fields.area_ha`, rounded down;
    `min` with the request's own budget), so every candidate policy stops at it. Zero
    remaining yields `hold` with `WATER_BUDGET_LIMITED`. The plan digest and each period's
    `budget_id`/`budget_version`/`budget_digest`/`authority_ref` enter
    `constraint_trace.water_allocation` (so the decision `content_digest` covers them);
    the full view is in `facts_provenance.aquifer_allocation`. The well gate still runs
    before an unresolvable water state surfaces; a budgeted field now surfaces that error.
  - Hourly (`SP/api/irrigation_runtime_orchestrator.py`): the share is passed as
    `water_allocation` to `solve_hourly_energy_aware_mpc`, which applies it as one more
    ceiling on the same running balance as `remaining_seasonal_volume_m3`. Zero remaining
    blocks with `AQUIFER_ALLOCATION_EXHAUSTED`, as an exhausted seasonal balance does. The
    plan digest is `source_digests.aquifer_allocation_digest` and the view is
    `schedule.aquifer_allocation`. A persisted well graph passes only with a budget.
  - Neither path reserves or settles volume; a dispatch must still pass each period's
    `budget_digest` to `aquifer_period_budget_resolver`.

## 5. Minimal schema change — options compared

| | A. Columns + constraints on `irrigation_water_allocations` (chosen) | B. Small authority/version table referenced by allocation rows | C. JSONB `evidence` keys only |
|---|---|---|---|
| New tables | none | one (`…_allocation_authorities`) | none |
| ADR-IRR-F01 | benign `ADD COLUMN`s; none in the forbidden list; still one allocation SoR | arguably a second allocation-authority store; needs a new `db_ownership.yml` entry, RLS, grants and convergence-mapping review | no schema change |
| Revocation | one `UPDATE … WHERE shared_resource_ref = $1 AND budget_version = $2`, atomic per statement | one row update | one `jsonb_set` per row, with no constraint behind it |
| Version history | current version per period in place; earlier versions are not kept as rows (material changes require a new version; ledger identity — row, tenant, source, aquifer, period and kind — is immutable) | each version kept as a row | none |
| DB-enforced invariants | CHECKs, two EXCLUDEs, mutation trigger | same, split over two tables plus a composite FK | none: the self-report problem the gap describes (`SP/api/canonical_well_capability.py:58-69`) |
| Grants / RLS | unchanged: new columns inherit the table's grants and the existing `tenant_isolation` policy | new table needs its own FORCE RLS, policy and app grants in every environment | unchanged |
| Compatibility | existing rows get `budget_kind = NULL` and behave exactly as before; no reader exists today | same | same |
| Rollback | `.down.sql` drops the trigger, constraints and columns; it refuses while any budget row exists, so authority evidence is never discarded silently | drop FK column and table | n/a |

A is chosen because it adds no store, keeps the existing grants and RLS policy, and every
rule is enforced by the database. B's advantage (version rows) is a follow-up if the owner
wants per-version history. C is rejected because JSONB cannot carry constraints.

Effect on grants/RLS: none beyond the existing table. `tenant_isolation`
(`v170:132-134`) already scopes every new column. The restricted app role keeps
`SELECT/INSERT/UPDATE` on the table, so before v296 **who may write an approved row was not
enforced by the database** (O1). The lab proved it on 2026-12-02: the restricted role approved a
budget and the MPC produced a plan from it. v296 closes it (see §6 O1).

## 6. Decisions only the owner can make (also in the track report)

- **O1 — approver write authority. Decided 2026-12-02: a dedicated approver role, enforced by
  the database (v296).** In every environment the app role has DML on the table
  (`.github/workflows/ci.yml:1474`), and the v293 constraints guarantee an approved row names an
  authority, a version and a validity, not that the writer was entitled to approve.
  - `migrations/v296_aquifer_budget_approver_authority.sql` adds
    `trg_water_allocation_budget_guard_approver` (it sorts after the v293 guard, so existing
    SQLSTATEs are unchanged). An INSERT of `budget_kind = 'approved'`, or any UPDATE of an
    approved row, needs membership of `sahool_water_budget_approver`, else `42501`.
  - Proven use (`daily_used_m3`, `seasonal_used_m3`), `updated_at` and one-way revocation stay
    with the app role, because they only lower authority. Every other column, including any
    added later, is approver-only on an approved row. `declared_synthetic` and legacy rows are
    unchanged.
  - The role is a NOLOGIN group with no members, created by
    `migrations/helpers/provision_water_budget_approver.psql` from both bootstrap paths. The
    helper strips a direct membership from the app and jobs roles on every run, and fails if
    either still reaches the role through a nested grant. Until the role exists, nobody can write
    an approved budget, a superuser included (fail closed). The owner grants it to a named
    approver login: `GRANT sahool_water_budget_approver TO <login>;`.
  - Not re-validated: approved rows written before v296. Review them with
    `SELECT id, tenant_id, budget_authority_ref, budget_version, budget_approved_by,
    budget_approved_at FROM irrigation_water_allocations WHERE budget_kind = 'approved'`.
  - Certified by `tests_v9/test_aquifer_budget_live_pg.py::test_only_the_approver_role_writes_an_approved_budget`.
    It fails without v296: the app role's INSERT succeeds.
  - The signed-authority alternative remains part of O2.
- **O2 — which authorities count, and how their references are verified** (registry, document
  hash, signature). Today `budget_authority_ref` is an opaque, required string.
- **O3 — proven use above the share.** v170 refuses it. Recording overuse needs either relaxing
  that CHECK on budget rows or a separate overuse record.
- **O4 — outstanding reservations at revocation.** Revocation stops new reservations and makes
  the MPC read return `None`. It does not cancel reservations already made. Cancelling them
  automatically, or letting them run, is a policy choice.
- **O5 — aquifers shared across tenants or projects.** RLS is per tenant
  (`v170:132-134`) and reservations reference nodes of one project
  (`migrations/v205_irrigation_reservation_runtime_hardening.sql:12-25`). A cross-tenant basin
  needs an authority above tenants; this design covers wells within one tenant.
- **O6 — aquifers drawn by several water sources.** `ex_water_allocation_budget_shared_resource`
  allows one budget row per aquifer per instant across all sources and seasons, so wells under
  a second source on the same aquifer cannot be budgeted (their fields stay blocked). Options:
  an aquifer-level authority row that several source rows reference (option B of §5), or
  per-source sub-shares of one approved aquifer share with a database-enforced sum. The MPC
  wiring track must not assume multi-source support.
- **O7 — which hydraulic node is a water source's node. Decided 2026-12-02: composite FK.**
  - `migrations/v297_hydraulic_source_node_water_source.sql` adds
    `irrigation_hydraulic_nodes.water_source_id` with
    `FOREIGN KEY (water_source_id, tenant_id) REFERENCES irrigation_water_sources (id, tenant_id)
    ON DELETE RESTRICT`, plus a CHECK that only a `source` node carries it.
  - The resolver (`SP/api/irrigation_source_binding.py`) charges an aquifer only at a source
    node bound to the field's resolved water source. Otherwise it refuses with
    `AQUIFER_BUDGET_NODE_SOURCE_UNBOUND` or `AQUIFER_BUDGET_NODE_SOURCE_MISMATCH`.
  - Certified by `test_an_aquifer_share_is_charged_only_at_the_fields_own_source_node` and
    `test_the_database_binds_a_node_only_to_a_source_of_its_tenant`. Both fail on the
    previous resolver.
  - Existing source nodes start unbound, so aquifer-charged reservations on them are refused
    until an operator records each binding. This errs toward refusing.
- **O8 — budgeted reservations leaving the lifecycle without settlement. Decided 2026-12-02:
  atomic settlement.**
  - `migrations/v298_aquifer_reservation_settlement_guard.sql` records the settlement on the
    reservation row: `aquifer_settled_budget_id` (composite FK to the budget, RESTRICT),
    `aquifer_settled_proven_m3` (≥ 0), `aquifer_settled_xact` and `aquifer_settled_at`,
    all-or-none. It adds no table, because the platform shrink ratchet
    (`docs/architecture/platform_shrink_ratchet.json`) forbids new platform-owned domain tables.
  - The trigger `trg_aquifer_reservation_settlement` (INSERT, UPDATE, DELETE) applies to a
    reservation whose stored evaluation recorded a `shared_resource_id`, read from the old row so
    re-pointing the evaluation or node cannot remove it.
    - While the reservation is `active` it may change only its settlement and its release. Its
      only exit is `released`, once its settlement is written: `cancelled`,
      `expired`, a return to `reserved`, and any change to volume, interval, evaluation or node
      are refused, even through direct SQL that bypasses the v205 function.
    - An active or settled reservation is never deleted.
    - A settlement is written once, only while the reservation is `active`, stamped with the
      writing transaction, and naming the budget of the charged aquifer (same tenant,
      `shared_resource_ref`, period covering the reservation). **Writing it books its proven use**
      into that budget's `daily_used_m3` in the same statement (v170's share CHECK still applies),
      so a settlement can never claim use the budget did not record. It is never changed after.
  - `settle_aquifer_reservation` records the settlement (which books the proven use, zero
    included) and releases, in one savepoint.
  - The dispatch-failure compensation (`SP/api/irrigation_reservation_adapter.py`) refuses
    with `COMPENSATION_AQUIFER_SETTLEMENT_REQUIRED` when a live group holds an active
    aquifer-charged member. It writes nothing, so the share stays counted.
  - The equipment emergency stop never touches reservations. After a stop the reservation
    stays `active` and keeps blocking the share until a settlement reconciles it.
  - Certified by `test_an_aquifer_charged_reservation_leaves_active_only_through_settlement`
    and `test_dispatch_compensation_keeps_an_aquifer_charged_active_member_counted`. They
    fail without the trigger, and also with the trigger but the previous code.
  - Limits:
    - The "unsettled stop" is implicit (an `active` row past its window). It is not a
      separate record, because the reservation event CHECK fixes the event types.
    - The database binds a settlement to its booking, not to a measurement: the proven volume is
      whatever the app role reports, as for every settlement path.
    - Between a settlement and the release, the reservation is still counted while its use is
      already booked. That errs toward refusing; `settle_aquifer_reservation` does both in one
      savepoint. The app role can write both, as it
      can every other settlement write.
