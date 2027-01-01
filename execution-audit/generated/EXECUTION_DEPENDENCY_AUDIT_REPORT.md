# Static Execution Dependency and Dead-Code Audit

> Repository evidence only. This report does not prove runtime reachability and performs no automatic deletion.

## Summary

- Python files parsed: **2655**
- FastAPI-style route handlers: **1131**
- Static function-call edges: **189948**
- Registration/dynamic-import edges (not tool executions): **1218**
- Unresolved decorator applications for review: **3806**
- Dead-code candidates: **707**
- Duplicate function groups: **72**
- Automatic deletions: **0**

## Highest-confidence dead-code candidates

| Owner | Symbol | Kind | File | Line |
|---|---|---|---|---:|
| `ai-agronomist` | `_confidence_from_payloads` | function | `services/ai_agronomist/ai_evidence_runtime.py` | 462 |
| `auth` | `_store_recovery_codes` | function | `services/auth/mfa_runtime.py` | 87 |
| `raster-service` | `_scene_band_mapping` | function | `services/raster-service/raster_main_compat_exports.py` | 92 |
| `raster-service` | `_bbox_from_geom` | function | `services/raster-service/raster_main_compat_exports.py` | 97 |
| `raster-service` | `_evict_field_layers` | function | `services/raster-service/raster_main_runtime.py` | 46 |
| `raster-service` | `_require_layer_tenant` | function | `services/raster-service/raster_main_runtime.py` | 89 |
| `raster-service` | `_require_layer_tenant_authorized` | function | `services/raster-service/raster_main_runtime.py` | 93 |
| `sahool-platform` | `_require_field_in_caller_tenant` | function | `services/sahool-platform/api/routers/automation.py` | 54 |
| `sahool-platform` | `_latest_published_soil` | function | `services/sahool-platform/api/routers/season_workspace.py` | 104 |
| `sahool-platform` | `_alert_key` | function | `services/sahool-platform/core/alert_delivery.py` | 34 |
| `sahool-platform` | `_min_conf` | function | `services/sahool-platform/core/crop_inference.py` | 42 |
| `sahool-platform` | `_Day` | class | `services/sahool-platform/tests/test_season_spatial_provenance.py` | 95 |

## Duplicate implementation groups

| Fingerprint | Occurrences |
|---|---:|
| `01e55555d0073910` | 2 |
| `0791c0d18167f804` | 5 |
| `0960e2f931c62dae` | 2 |
| `0978d02a074fea20` | 2 |
| `0ec4d9b5c7911a21` | 2 |
| `1259184f437d28e1` | 3 |
| `1652c685e5ed27fa` | 4 |
| `18a46eb263382a99` | 2 |
| `27213e0b8be4077c` | 5 |
| `28228873eeaa6be6` | 2 |
| `2ac76be9ec8e6a99` | 2 |
| `2cab8792318c3811` | 2 |
| `2ed8e51be38a65b6` | 9 |
| `32d2f14c2fac8b6a` | 2 |
| `3565ba6cb7cbd2dd` | 3 |
| `37df591c1908fe42` | 2 |
| `38f3e26a90604c6a` | 3 |
| `3bdaa4de02900ca1` | 2 |
| `3fa331af9f9461ea` | 9 |
| `40b1c55020ad6fb0` | 2 |
| `40b9faafbad5a23d` | 2 |
| `449d333a8f42efab` | 4 |
| `451e12ae0877302a` | 5 |
| `49b18910194fee42` | 2 |
| `4cb77c1b81129bbe` | 2 |
| `4d3489c6804536ee` | 2 |
| `558f76feaf3a04fa` | 3 |
| `5727c6ada3b74a40` | 2 |
| `5a732986078461ab` | 2 |
| `5c83798b883cda7e` | 2 |
| `60588ee36f766b13` | 9 |
| `6192b8e19852105f` | 2 |
| `62a08c439a5d8220` | 2 |
| `69e415224b4d3b71` | 4 |
| `6dcb6ad9fc0cd5a9` | 2 |
| `732840534ed80cbd` | 5 |
| `734027586cb4dbe9` | 2 |
| `73c262147cbd8622` | 8 |
| `74c8fbe1ded9fcc2` | 2 |
| `7644d918a15bde1e` | 4 |
| `7753afc71b203ca1` | 2 |
| `785941ed0757008e` | 3 |
| `78b53236ba4d4e96` | 2 |
| `78da89549056e9b8` | 3 |
| `81bddc48412d7a77` | 2 |
| `8c325bfd965af37d` | 2 |
| `8e9f69a9666a9587` | 6 |
| `914184c711383573` | 5 |
| `9160c907b799819a` | 2 |
| `9975dc50917af5bc` | 2 |

## Interpretation

A candidate can be invoked dynamically through dependency injection, framework registration, reflection, plugins, task queues, or external entrypoints. Review and focused tests are mandatory before deletion.
