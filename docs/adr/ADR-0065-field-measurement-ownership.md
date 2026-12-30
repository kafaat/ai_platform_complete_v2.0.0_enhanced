# ADR-0065 — Manual field measurements belong to the field service; device bindings wait for calibrated devices

- **Status:** Accepted by the owner on 2026-12-29: «نعم أوافق على التوصية بنقاطها الأربع وإلزام
  #2247 بها». #2247 was merged by automatic merge (`656946dda`, 2026-12-30) before it met the four
  points; this change brings the tree to them. It does not deploy anything or apply a migration.
- **Date:** 2026-12-30
- **Branch:** `claude/four-conditions-20261230`

## The four points

1. The table of manual readings, `field_measurement_events` (v348), stays. The field service owns it
   and writes it, not the platform.
2. The table of device bindings, `field_connector_events` (v340), and its module wait until calibrated
   devices exist.
3. The functions of `decision_access.py`, `decision_execution_inputs.py` and `field_owner.py` stay,
   inside existing files where that is possible.
4. The platform keeps its ceiling of 689 modules.

## Decision

**The journal has one writer.** `services/field-management-service/field_commands/measurements.py`
holds the only statement that inserts into `field_measurement_events` and the two reads the insert
depends on. The platform calls it in its own transaction, as it calls the other field commands. With
`SAHOOL_OWNER_CALLS=required` the insert runs as a fixed routine of the owner, and the platform's own
login has no INSERT on the table. The rules of a reading (append only, active season, a reviewer who
is not the author) stay in the trigger and the row policies of v348.

**v340 is withdrawn.** It was applied nowhere, so its number is left free and no down-migration of a
live table is needed. With it go the platform module, its routes' forms, the signed-reading tools and
the compose file. A station's daily report (v341) is still imported and stored by the weather service.
Two calculations of the recommendation page needed a bound device and go too: `station_et0` and
`crop_etc`. A reading taken from a device is typed in with its reference and reviewed by a second
person, like every other manual reading.

**No new platform modules.** #2247 added 27 modules. Two went with v340; the other 25 now stand in
the file that already served the subject, and `platform_python_module_baseline.json` is again the list from before #2247.

| Subject | File |
|---|---|
| Measurement catalogue, coverage, water assessment | `core/sensor_intake.py`, `core/data_quality.py`, `core/irrigation_water_analysis.py` |
| Selecting, storing and calculating with readings; evidence of a recommendation | `api/field_readiness.py` |
| Context of a recommendation | `api/recommendations_hub.py` |
| Who may act on a decision, and its execution inputs | `api/decision_lineage.py`, `api/api_models.py` |
| Bridge to the field commands | `api/field_aggregate_ports.py` |
| Review of a water sample, optional evidence, delivery attempts | `api/canonical_well_capability.py`, `api/idempotency.py`, `api/alert_delivery.py` |
| Fixture of the projection worker's live check | `workers/canonical_execution_learning_worker.py` |
| Calls to other owners | `api/phase_runtime_store.py`, `api/device_registry.py`, `core/farm_operations_ledger.py`, `shared/owner_calls.py` |
| Commands other services embed | `core/identity.py` (auth), `core/automation_ledger.py` (actuator), `api/raster_service_client.py` (raster) |

The three embedded files are copied one by one into the images of those services. They may import only
the standard library and `shared/`; `tests_v9/test_service_owner_packaging.py` loads each of them in a
tree that holds nothing else.

## Alternatives

- **Revert #2247.** It also carries the owner commands and the decision access rules, which the owner
  wants kept.
- **Raise the ceiling to 716.** The owner's rule of 2026-12-29 allows that only where a benefit is shown
  and the code cannot go into an existing service or route. It could.
- **Move the code to `shared/`.** That lowers the count and leaves the ownership as it was. Only the
  generic caller helper, which every owner call uses, went there.
- **Keep v340 switched off.** An unused table with grants and a module that nobody can exercise with a
  real device, and whose binding step answered 503 with the platform's production login.

## When devices exist

A new migration number and a new decision, starting from the lab's findings on the first version: a
reading signed or dated before the binding was approved, one older than its limit, a binding that
outlives a change of the field, a device registered again that inherits the old binding, and the
platform login's missing right to lock `iot_devices`.
