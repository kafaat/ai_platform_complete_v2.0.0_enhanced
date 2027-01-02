"""Private scoring after the NDVI observation has been frozen."""

import hashlib
import json

import pytest

from tools.eo_acceptance import raster


def frozen(tmp_path):
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin
    from rasterio.warp import transform_geom

    paths = {}
    for band, value in (("red", 2000), ("nir", 6000), ("scl", 4)):
        path = tmp_path / (band + ".tif")
        paths[band] = str(path)
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=8,
            height=8,
            count=1,
            dtype="uint16",
            nodata=0,
            crs="EPSG:32638",
            transform=from_origin(430000, 1680000, 10, 10),
        ) as ds:
            a = np.full((8, 8), value, dtype="uint16")
            if band == "scl":
                a[3, 3] = 9
            else:
                ds.scales = (0.0001,)
            ds.write(a, 1)
    geom = transform_geom(
        "EPSG:32638",
        "EPSG:4326",
        {
            "type": "Polygon",
            "coordinates": [
                [
                    [430010, 1679990],
                    [430070, 1679990],
                    [430070, 1679930],
                    [430010, 1679930],
                    [430010, 1679990],
                ]
            ],
        },
    )
    return raster.compare_window(paths, geom, tmp_path)


def test_frozen_window_private_control(tmp_path):
    result = frozen(tmp_path)
    receipt = raster.freeze_window(result)
    digest = hashlib.sha256(receipt).hexdigest()
    # Separate evaluation input: 6x6 inside less one cloud, analytical NDVI=0.5.
    assert (
        raster.score_window(receipt, digest, expected_pixels=35, expected_mean=0.5)["status"]
        == "PASS_SCOPED"
    )
    for pixels, mean in [(36, 0.5), (35, 0.6), (True, 0.5), (35, float("nan"))]:
        with pytest.raises(ValueError):
            raster.score_window(receipt, digest, expected_pixels=pixels, expected_mean=mean)
    with pytest.raises(ValueError, match="digest"):
        raster.score_window(receipt + b" ", digest, expected_pixels=35, expected_mean=0.5)


@pytest.mark.parametrize(
    "key,value",
    [
        ("mask_equal", False),
        ("valid_pixels", 0),
        ("mean_ndvi", float("inf")),
        ("correctness_pass", False),
        ("max_error", 0.01),
    ],
)
def test_failure_stops_at_evaluator(tmp_path, key, value):
    result = frozen(tmp_path)
    result[key] = value
    with pytest.raises(ValueError):
        raster.freeze_window(result)
    bad = json.dumps(result).encode()
    with pytest.raises(ValueError):
        raster.score_window(
            bad, hashlib.sha256(bad).hexdigest(), expected_pixels=35, expected_mean=0.5
        )


def test_batch_identity_and_completeness(tmp_path):
    result = frozen(tmp_path)
    key = ("plot-A", "2026-11-01")
    other = ("plot-B", key[1])
    a = raster.freeze_window(result)
    b = raster.freeze_window({**result, "grid_sha256": "0" * 64})

    def control(receipt):
        return raster.WindowControl(
            hashlib.sha256(receipt).hexdigest(),
            json.loads(receipt)["grid_sha256"],
            result["mask_sha256"],
            35,
            0.5,
        )

    refs = {key: control(a), other: control(b)}
    assert raster.score_batch([(other, b), (key, a)], refs)["windows"] == 2
    for rows in (
        [],
        [(key, a)],
        [(key, a), (key, a), (other, b)],
        [(other, b), (key, a), (("plot-C", key[1]), a)],
        [(other, a), (key, b)],
    ):
        with pytest.raises(ValueError):
            raster.score_batch(rows, refs)
    from dataclasses import replace

    for attribute in ("grid_sha256", "mask_sha256"):
        with pytest.raises(ValueError, match="spatial"):
            raster.score_batch([(key, a)], {key: replace(refs[key], **{attribute: "f" * 64})})
    with pytest.raises(ValueError):
        raster.score_batch([], {})
    with pytest.raises(ValueError):
        raster.score_batch([(("plot-A", "2026-02-30"), a)], {("plot-A", "2026-02-30"): refs[key]})


def test_separate_evaluator_binds_scope_and_frozen_bytes(tmp_path):
    result = frozen(tmp_path)
    key = ("A", "2026-11-01")
    receipt = raster.freeze_window(result)
    rows = [(key, receipt)]
    controls = {
        key: raster.WindowControl(
            hashlib.sha256(receipt).hexdigest(),
            result["grid_sha256"],
            result["mask_sha256"],
            35,
            0.5,
        )
    }
    path = tmp_path / "frozen"
    scope = dict(tenant="a", revision="v2")
    with pytest.raises(ValueError):
        raster.freeze_submission(path, rows + rows, **scope)
    assert not path.exists()
    pin = raster.freeze_submission(path, rows, **scope)
    with pytest.raises(FileExistsError):
        raster.freeze_submission(path, rows, **scope)
    for change in (dict(tenant="b"), dict(revision="v1")):
        with pytest.raises(ValueError, match="scope"):
            raster.evaluate_submission(path, pin, controls, **(scope | change))
    assert raster.evaluate_submission(path, pin, controls, **scope)["windows"] == 1
    path.chmod(0o600)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest"):
        raster.evaluate_submission(path, pin, controls, **scope)


@pytest.mark.parametrize("side", [0, 1])
def test_hidden_ndvi_error(side):
    import numpy as np

    pair = [np.array([0.0, 1.0]), np.array([0.0, 0.0])]
    pair[side] = np.ma.array(pair[side], mask=[False, True])
    with pytest.raises(AssertionError):
        raster.checked_error(*pair)


@pytest.mark.parametrize("component", ["tenant", "revision", "field"])
def test_invisible_window_scope(tmp_path, component):
    receipt = raster.freeze_window(frozen(tmp_path))
    scope = dict(tenant="a", revision="v1")
    field = "A"
    if component == "field":
        field += "\u200b"
    else:
        scope[component] += "\u200b"
    with pytest.raises(ValueError):
        raster.freeze_submission(tmp_path / "snapshot", [((field, "2026-11-01"), receipt)], **scope)
