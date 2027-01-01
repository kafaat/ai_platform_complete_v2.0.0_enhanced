# Vision G2.7 to R18 offline review

From the SAHOOL repository root, run the bridge with Python 3.10+ and Git.
It reads committed blobs only. Uncommitted changes are deliberately excluded.

```sh
python tools/vision_twin/vision_g27_r18_bridge.py --format g27 > /tmp/vision-g27.json
python tools/vision_twin/vision_g27_r18_bridge.py --format r18 > /tmp/vision-r18.json
python -m pytest -q tests_v9/test_vision_g27_r18_bridge.py
```

To inspect another locally available revision, append `--revision FULL_COMMIT_SHA`
before redirection. The declaration template and anchors come from the tool
version in use. Only the nine source files come from the selected commit.
Run against this repository only. The tool does not authenticate repository origin.
Read outputs only after exit code zero. Missing files, nonregular entries,
ambiguous anchors and dangling references stop generation.

The template preserves eight historical relationships and four assets.
The raster entry point represents one file, not its whole service. A source
anchor is a location for review, not a proof of invocation, ownership or
data flow. DEPENDS_ON preserves the pilot's orientation and does not imply
an HTTP call. The nine generated asset links are declarations as well.
Never use these outputs to authorize Farm180 or field operations.

## Independent SDK replay

With the external R18 SDK on PYTHONPATH, after generating both files:

```python
import json
from pathlib import Path
from architecture_twin_sdk import create_default_sdk

sdk = create_default_sdk()
for name, expected in [("g27", (0, 0)), ("r18", (13, 17))]:
    data = json.loads(Path(f"/tmp/vision-{name}.json").read_text(encoding="utf-8"))
    result = sdk.run("import.project", data)
    assert (len(result["nodes"]), len(result["edges"])) == expected
project = result["project"]
assert project["source_repository"] == "kafaat/ai_platform_complete_v2.0.0_enhanced"
assert project["production_verified"] is False
catalog = project["g27_declarations"]
assert catalog["authority"] == "DECLARED_UNVERIFIED"
assert catalog["data_assets"] == data["data_assets"] and len(catalog["data_assets"]) == 4
assert catalog["evidence"] == data["evidence"]
ids = {ev["id"] for ev in catalog["evidence"]}
assert len(ids) == 9
assert all(n["owner"] == "UNKNOWN" for n in result["nodes"])
assert all(a["owner_id"] is a["sor_id"] is None for a in catalog["data_assets"])
for item in result["nodes"] + result["edges"] + catalog["data_assets"]:
    assert item["evidence_ids"] and set(item["evidence_ids"]) <= ids
```

R18 keeps project metadata during normalization. The catalog there mirrors
the validated top-level declarations for compatibility. Regenerate older
R18 snapshots before verification. The unit suite always checks reference
resolution using only the fields R18 retains. Run the separate import
regression from the repository root with pytest and the external Light SDK
available. Pin the full commit and tree from the reviewed candidate in
EXPECTED_COMMIT and EXPECTED_TREE before running from its checkout root.
The check reads committed source blobs, verifies the local adapter, template
and regression against those blobs, and checks the imported revision.
Missing SDK, mismatched pins or disabled assertions fail this command.

```sh
PYTHONPATH=".:${R18_SDK_ROOT:?set the Light SDK root}" python tests_v9/test_vision_g27_r18_bridge.py "${EXPECTED_COMMIT:?}" "${EXPECTED_TREE:?}"
```

## Provenance and scope

Adapted from SAHOOL_Vision_R18_G27_Adapter_v2_20261118.zip
(SHA-256 7b6f6e6856d1ddf1687646aa9dac40fa36dee0711c69865e361789791593fa7f).
The original fixture at 55494b1c46a340acbfcc624ab5ba01bf9c72c015 used reference
identifiers. We now hash the actual raw Git blobs with SHA-256.
The SDK remains external (R18 Light archive SHA-256
4bf471e15b6dcf19db81519c50c9334dbb66bc8a394c62fcf72a601ba6380a47).

Local comparison of the nine GitHub blobs per revision, verified by Git object ID:

| Revision | build_diagnosis line | diagnosis_engine.py SHA-256 |
| --- | ---: | --- |
| 072d61d0e73fe9144f13cd919cf38dc694c3544f | 175 | e0df45a1875fd7c4c6c0d4ed7167da07af1b5a818c9f25aa4deec798cdcfc859 |
| 4d838b322400cbe2352a14a936df734e9e3300e4 (#2297) | 176 | b86d3ed3a5db1508721a184d9560f1ea821244c6f42135232d50f4fe817f7cbe |

The remaining eight selected blobs matched. Both models imported as 13 nodes
and 17 edges via R18. No full application, database or device was run here.

## VIS-01 to VIS-10 requalification

Use the verification entry point for saved artifacts. Conversion by itself
is not source attestation. Verify against the intended commit, never the
revision supplied by an untrusted model. Verification regenerates the entire
selected format, compares evidence, graph, identities and flags, and rejects
duplicate keys. Exit status zero is scoped to source parity.

```sh
python tools/vision_twin/vision_g27_r18_bridge.py --format g27 --verify /tmp/vision-g27.json
python tools/vision_twin/vision_g27_r18_bridge.py --format r18 --verify /tmp/vision-r18.json
python -m pytest -q tests_v9/test_vision_g27_r18_bridge.py tests_v9/test_vision_ndvi_source.py
```

### Evidence boundaries on 072d61d0

| Asset | Producer and consumer found in source | Record and open question |
| --- | --- | --- |
| spectral_observation | indicators observation_timeline.py:308 reads raster timeseries. Vegetation routers/anomalies.py:331 reads observation-timeline. | Raster owns imagery. The timeline can mix stored observations with recomputation. No single database inferred. |
| spatial_anomaly | Vegetation routers/diagnoses.py:36-44 loads the tenant's anomaly, builds a hypothesis and stores a versioned transition. | The anomaly store owns lifecycle state. The active backend and durability need deployment evidence. |
| field_photo_detection | Scout detection_link_api.py:171-175 links detection_provenance and edge_results to scout_photo_detection_link_events. | The link journal records association only. Direct ingestion from the mobile cubit or the edge detector and use by diagnosis remain unproven. |
| decision_candidate | Vegetation decision_bridge.py:73-113 submits a snapshot then a review candidate to decision-service main.py:724,845. | Decision service records the candidate. Submission does not grant approval. No direct NDVI-analysis-to-decision call is established. |

The raster bootstrap delegates computation. The edge detector and platform
NDVI analysis are local processing components. A matching class or function
does not establish a remote consumer. The source model deliberately retains
UNKNOWN ownership and null system-of-record IDs pending authoritative evidence.

The separate advisor path is raster_service_client.get_indicator_grid →
field_ai_context._optional_imagery_timeline → ai_evidence_runtime.py:797-800.
Both zoning and readiness now prefer the nested grid. Missing nested pixels
cannot lend their scene quality to legacy flat pixels. Invalid nested grids
yield no readiness evidence. This is not a diagnosis-to-chat trace.

R18 stays outside the repository. The inspected Light SDK pyproject lists
legacy R10/R11 packages without a license grant. Do not infer redistribution
rights. The bridge reads Git and local files, does not invoke the SDK or
network services and does not write to any operational store. Lab receipt,
independent A9, full live advisory trace and Farm180 remain outside this proof.

## Decision referral concurrency

The route claims version N under the existing tenant-scoped SQLite or
PostgreSQL write lock before sending either request. The transaction ends
before HTTP begins. The pending claim at N+1 blocks competing transitions.
Success records the candidate at N+2. A handled downstream failure returns
424 and leaves the diagnosis at N+2. Refresh the record and retry with the
same references and idempotency keys. A crash or cancellation can leave a
pending claim. Reconcile both downstream receipts before any manual recovery.
There is no automatic expiry or guarantee of exactly-once delivery across services.
