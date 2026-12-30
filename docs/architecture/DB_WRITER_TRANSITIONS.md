# Field and weather writer transitions

[`db_ownership.yml`](db_ownership.yml) declares owners and permissions. The field
owner remains `field-management-service` and the weather owner remains
`weather-service`. The three remaining `legacy_write_scope` records describe
observed source sites. All have `authorizes_writes: false`. None add writers or
authorize a database grant.

The inventory in [generated triage](db_writer_ownership_triage.json) counts a
table and non-owner writer pair once. The same `_write_inventory()` scan in
`db_writer_ownership_guard.py` also checks the remaining legacy sites, per-file
operation counts and closure criteria. It catches unexpected writers, files,
operation counts, stale observations and permission expansion. Counts include
repeated SQL statements. They measure neither requests nor transactions.
Dynamic SQL, an ORM or reuse of a shared constant can escape the scan.

## Current boundaries

| Finding | Tables | Source and next acceptance step |
|---|---|---|
| DATA-01 | `fields` | Platform create, update and delete remain in `field_context.py`, `platform_runtime.py` and `routers/fields.py`. Delegate all three transaction paths to the owner with tenant checks, version conflicts and retries. |
| DATA-01 | `field_tasks` | The platform task routes now delegate to field management. The five retained write observations are in owner modules. Obtain installed-role and event atomicity evidence before retiring this observation. |
| DATA-03 | `weather_automation_cache`, `weather_automation_locations` | v343 retires both direct platform source sites. The HTTP login calls `weather_register_cell` under tenant scope. The scheduler calls `weather_publish_cell` for a registered cell. Publication is monotonic. The provisioner reapplies and verifies the split after broad grants. |
| DATA-03 | `weather_signals` | The signal engine still deletes and inserts rows. Replace both statements in one owner transaction. Exercise retry and rollback and revoke direct worker DML after migration. |

## Acceptance evidence

The v343 tests cover scoped registration, publication and retries.
`tests_v9/test_writer_provisioning_pg.py` builds the complete manifest in an
isolated PostgreSQL cluster and checks two provisioning passes, including
weather DML revocation and distinct caller privileges. A local pass establishes
that deployed roles *can* be provisioned this way. Verify the actual installed
logins before claiming operational exclusivity.

For the full inventory, delegated producer preflight, remaining ownership work
and deployment sequencing see the [operator guide](../runbooks/writer-boundaries-ar.md).
