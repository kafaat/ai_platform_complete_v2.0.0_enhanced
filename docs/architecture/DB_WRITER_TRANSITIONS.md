# Field and weather writer transitions

## Contract and observation have different meanings

[`db_ownership.yml`](db_ownership.yml) remains the permission and intended-owner
contract. Its `owner`, `writers`, `readers` and existing `mirror` declarations
are unchanged by this transition inventory. The fields/task owner remains
`field-management-service`; the weather owner remains `weather-service`.

The five `legacy_write_scope` records describe observed source debt. They are
explicitly `pending_owner_cutover`, with `authorizes_writes: false`. They neither
grant a database permission nor turn an observed legacy writer into a permitted
writer. The original five table/service violations remain in the descending
baseline and in [generated triage](db_writer_ownership_triage.json).

The existing `db_writer_ownership_guard.py` checks these records using the shared
`_write_inventory()` scan, so there is no second writer detector. It rejects a new
writer, a new source file under an existing writer, a stale recorded file,
changed per-file counts by SQL operation, missing closure criteria, a claim of closure, or a permission/mirror expansion
inside one of these observation records. This is a source inventory and growth
boundary; it does not enforce runtime database access.

The five records currently contain 14 literal write matches across nine files.
Counts include repeated statements and distinguish INSERT, UPDATE and DELETE.
A replacement with the same verb and count, reuse of a shared SQL constant,
dynamic SQL and ORM calls can escape this comparison. Counts do not measure
requests or executed transactions. Review changed statements before editing
the per-file counts in `observed_operations` and regenerating triage.

## Current cutover boundaries

| Finding | Table(s) | Measured source responsibility | Required implementation boundary |
|---|---|---|---|
| DATA-01 | `fields` | The platform contains the observed create/update/delete SQL in `field_context.py`, `platform_runtime.py` and `routers/fields.py`. No owner SQL write was measured by this scanner. | Add owner create/update/delete APIs before delegating these platform paths. Preserve tenant/field scope, row versions and retry behavior. |
| DATA-01 | `field_tasks` | Owner scouting/inspection helpers and platform task/weather routes both contain writes. | Delegate platform PATCH, weather-plan creation and optional work-order task creation to the owner; retain transactionally consistent task events and replay identity. |
| DATA-03 | `weather_automation_cache`, `weather_automation_locations` | Platform `weather_automation.py` uses one first-writer location insert for both callers. The job reads the persisted row before updating its scheduler. Cache upserts remain separate. | Supply owner persistence APIs and delegate every platform upsert after testing tenant ownership and retry identity. |
| DATA-03 | `weather_signals` | `weather-signal-engine/src/main.py` replaces signals with DELETE/INSERT. | Move both statements into one owner API transaction; the worker becomes its caller. Test retry and rollback without exposing a partial replacement. |

The exact file list and table-specific closure criteria live in
`legacy_write_scope` in the canonical ownership contract. This table is an
implementation guide, not another permission source. The scan covers Python SQL
literals and does not prove execution reachability, runtime exclusivity, dynamic
SQL/ORM coverage or current deployment.

## Acceptance remains open

A complete cutover needs owner APIs and delegated callers, tenant and field
isolation tests, concurrency/retry tests, event atomicity where applicable, and
a receipt showing that actual application database roles reject direct writes
from former writers. Then remove the retired sites from the transition metadata
and decrease the baseline as part of the same reviewed change. An empty observed
scope is not a substitute for that runtime receipt.

This change supplies truthful, checked transitional metadata and guards against
unreviewed expansion. It does not change application routes, move persistence,
change PostgreSQL grants, or close DATA-01/DATA-03 as single-writer migrations.
The current GATE-01 policy is OPEN under the recorded 2026-11-12 ruling; older
CLOSED-state runbooks are not a blocker for this source maintenance.
