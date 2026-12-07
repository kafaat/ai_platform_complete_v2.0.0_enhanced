"""NDVI must see the original signed reflectances before deciding which pixels count."""

import json
import shutil
import subprocess

import cdse_client
import pytest

pytestmark = pytest.mark.unit


def _payload(index, native):
    return cdse_client.build_process_payload(
        index=index,
        bbox=[44, 15, 44.0015, 15.0015],
        time_from="2026-10-01T00:00:00Z",
        time_to="2026-10-01T23:59:59Z",
        with_native_qa=native,
    )


@pytest.mark.parametrize("native", [False, True])
def test_only_ndvi_changes_the_provider_harmonization_policy(native):
    assert _payload("ndvi", native)["input"]["data"][0]["processing"]["harmonizeValues"] is False
    for other in ("ndwi", "evi", "ndmi", "truecolor"):
        if native and other == "truecolor":
            continue  # This is a display product only.
        assert "harmonizeValues" not in _payload(other, native)["input"]["data"][0]["processing"]


@pytest.mark.parametrize("native", [False, True])
def test_generated_ndvi_preserves_true_zero_and_rejects_signed_and_invalid_samples(native):
    node = shutil.which("node")
    assert node, "Install Node.js to run the generated provider JavaScript regression tests"
    # Keep provider QA valid to isolate the NDVI arithmetic; the same cases
    # must work in the display (one band) and measured (four bands) products.
    run = """
    const samples = [
      [.2,.6], [.2,.2], [0,0], [0,.2], [.2,0], [-.02,.2], [.2,-.02],
      [-.02,-.04], [NaN,.2], [Infinity,.2], [1e308,1.5e308], [1e-12,3e-12]
    ];
    const values = samples.map(([B04,B08]) => {
      const s = {B04, B08, SCL:4, dataMask:1};
      const value = evaluatePixel(NATIVE ? [s] : s)[0];
      return Number.isNaN(value) ? null : String(value);
    });
    console.log(JSON.stringify(values));
    """
    evaluated = subprocess.run(
        [node, "-"],
        input=_payload("ndvi", native)["evalscript"] + run.replace("NATIVE", json.dumps(native)),
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    values = [None if x is None else float(x) for x in json.loads(evaluated.stdout)]
    expected = [0.5, 0.0, None, 1.0, -1.0, None, None, None, None, None, None, 0.5]
    assert values == pytest.approx(expected)
