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
assert len(data["data_assets"]) == 4
assert data["project"]["production_verified"] is False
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
