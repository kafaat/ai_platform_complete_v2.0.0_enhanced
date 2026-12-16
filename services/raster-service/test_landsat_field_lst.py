"""Regression for #1637: actual GeoTIFF samples, UTM geometry, holes and COG I/O."""

import asyncio
import hashlib
from pathlib import Path

import db_persist
import landsat_st
import numpy as np
import pytest
import raster_api_models as models
import raster_processing_runtime as runtime
import rasterio
import stac_search
from rasterio.transform import from_origin
from rasterio.warp import transform_geom
from shapely.geometry import Point, Polygon, box, mapping

TENANT = "ce76dba6-2f31-44bd-afbd-3c2169c433d5"
OTHER = "db07980d-e9d7-4fc4-b721-d55f1ddfc15c"
CRS = "EPSG:32638"
GRID = from_origin(500000, 1700000, 30, 30)
SCENE = "LC09_L2SP_fixture"
EXPECTED = 44947 * 0.00341802 + 149
URL = "https://fixture.example/"


def field_polygon():
    def ring(left, bottom, right, top):
        return [GRID * p for p in box(left, bottom, right, top).exterior.coords]

    poly = Polygon(ring(1.05, 1.05, 3.95, 3.95), [ring(2.05, 2.05, 2.95, 2.95)])
    return transform_geom(CRS, "EPSG:4326", mapping(poly))


def write_raster(path, arr, nodata, *, unit=None, transform=GRID, scale=1, offset=0):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=arr.shape[1],
        height=arr.shape[0],
        count=1,
        dtype=arr.dtype,
        nodata=nodata,
        crs=CRS,
        transform=transform,
    ) as dst:
        dst.write(arr, 1)
        dst.scales, dst.offsets = [scale], [offset]
        if unit:
            dst.set_band_unit(1, unit)


def make_case(tmp_path, monkeypatch, calibrated=False):
    arr = np.full((5, 5), 58000, dtype="uint16")
    arr[1:4, 1:4] = 0
    arr[1, 1], arr[2, 2], arr[3, 3] = 44947, 62000, 55000
    dtype, scale, offset, fill = "uint16", 0.00341802, 149, 0
    if calibrated:
        dtype, scale, offset, fill = "float32", 1, 0, -9999
        arr = np.where(arr, arr.astype("float64") * 0.00341802 + 149, fill).astype(dtype)
    write_raster(tmp_path / "st.tif", arr, fill, unit="K" if calibrated else None)
    qa = np.full((5, 5), 64, dtype="uint16")
    qa[3, 3] = 8  # one cloudy interior pixel
    write_raster(tmp_path / "qa.tif", qa, 1)

    def asset(name, band):
        path = tmp_path / name
        return {
            "href": URL + name,
            "raster:bands": [band],
            "file:checksum": "1220" + hashlib.sha256(path.read_bytes()).hexdigest(),
        }

    feat = {
        "id": SCENE,
        "collection": "landsat-c2-l2",
        "properties": {"datetime": "2026-11-13T07:00:00Z", "landsat:correction": "L2SP"},
        "assets": {
            "lwir11": {
                **asset(
                    "st.tif",
                    {
                        "unit": "kelvin",
                        "scale": scale,
                        "offset": offset,
                        "data_type": dtype,
                        "nodata": fill,
                        "spatial_resolution": 30,
                    },
                ),
                "roles": ["data", "temperature"],
                "gsd": 100,
            },
            "qa_pixel": asset("qa.tif", {"data_type": "uint16", "nodata": 1}),
        },
    }
    scene = stac_search.landsat_unique_payload(feat)
    req = models.ProcessRequest(
        tenant_id=TENANT,
        field_id="fld_a",
        raster_url=scene["thermal_urls"]["lst"],
        source_format="landsat8",
        indicator="lst",
        bands={},
        precomputed_index=True,
        provider=scene["provider"],
        scene_id=scene["item_id"],
        capture_datetime=scene["datetime"],
        clip_polygon_geojson=field_polygon(),
        geometry_revision=4,
        apply_cloud_mask=True,
    )
    req._landsat_st = scene.get("thermal_contract")
    ctx = runtime.make_processing_context(upload_dir=str(tmp_path))
    ctx._safe_raster_source = lambda url: str(tmp_path / url.rsplit("/", 1)[-1])

    async def saved(field_id, tenant_id):
        if (field_id, tenant_id) == ("fld_a", TENANT):
            return {"geometry": field_polygon(), "revision": 4}
        return None

    monkeypatch.setattr(db_persist, "fetch_field_geometry_with_revision", saved)
    return ctx, req, feat


@pytest.mark.parametrize("calibrated", [False, True], ids=["DN", "kelvin"])
def test_known_pixel(tmp_path, monkeypatch, calibrated):
    ctx, req, _ = make_case(tmp_path, monkeypatch, calibrated)
    stats, bounds, res, meta = ctx._process_precomputed_pixels(req, "layer")
    print("PIXELS", stats["mean"], stats["valid_pixels"], stats.get("median"), bounds, res)
    assert stats["mean"] == pytest.approx(EXPECTED, abs=2e-5)
    assert stats["median"] == pytest.approx(EXPECTED, abs=2e-5)
    assert stats["valid_pixels"] == 1 and stats["nodata_pixels"] == 7
    assert stats["thermal"]["valid_area_m2"] == 900
    assert stats["thermal"]["qa_mask_version"]
    assert meta["spatial_sampling"]["native_band_resolution_m"] == {"lwir11": 100}
    assert res == 30 and len(bounds) == 4
    assert stats["cog"]["validation"]["valid"]
    with rasterio.open(stats["cog"]["path"]) as src:
        assert src.shape == (3, 3) and src.crs.to_string() == CRS
        assert src.transform == from_origin(500030, 1699970, 30, 30)
        assert src.units == ("K",) and src.scales == (1,) and src.offsets == (0,)
        actual = src.read(1, masked=True)
        assert actual.count() == 1 and actual[0, 0] == pytest.approx(EXPECTED, abs=2e-5)
        assert actual.mask[1, 1] and actual.mask[2, 2]


@pytest.mark.parametrize("calibrated", [False, True], ids=["DN", "kelvin"])
@pytest.mark.parametrize("hole", [False, True], ids=["rectangle", "hole"])
def test_partial_scene_counts_missing_field_pixels(tmp_path, monkeypatch, calibrated, hole):
    ctx, req, _ = make_case(tmp_path, monkeypatch, calibrated)

    def ring(left, bottom, right, top):
        return [GRID * p for p in box(left, bottom, right, top).exterior.coords]

    poly = Polygon(
        ring(-1.95, 0.05, 1.95, 1.95),
        [ring(0.1, 0.1, 0.9, 0.9)] if hole else [],
    )
    req.clip_polygon_geojson = transform_geom(CRS, "EPSG:4326", mapping(poly))

    async def saved(field_id, tenant_id):
        assert (field_id, tenant_id) == ("fld_a", TENANT)
        return {"geometry": req.clip_polygon_geojson, "revision": 4}

    monkeypatch.setattr(db_persist, "fetch_field_geometry_with_revision", saved)
    stats, _, _, _ = ctx._process_precomputed_pixels(req, "partial")
    thermal = stats["thermal"]
    full, observed = (7, 3) if hole else (8, 4)
    assert thermal["field_pixels"] == full
    assert thermal["scene_field_pixels"] == observed
    assert thermal["outside_scene_field_pixels"] == 4
    assert thermal["scene_coverage_fraction"] == pytest.approx(observed / full)
    assert "field_partially_outside_scene" in thermal["limitations"]
    assert stats["valid_pixels"] == observed
    assert stats["nodata_pixels"] == 4
    assert thermal["valid_area_m2"] == observed * 900
    with rasterio.open(stats["cog"]["path"]) as src:
        assert src.shape == (2, 2)
        assert src.read(1, masked=True).count() == observed


def assert_refused(tmp_path, ctx, req, reason):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        ctx._process_precomputed_pixels(req, "refused")
    detail = error.value.detail
    assert (detail["code"] if isinstance(detail, dict) else detail) == reason
    assert not list(tmp_path.glob("lst_*.tif"))


@pytest.mark.parametrize(
    "key,value,code",
    [
        ("unit", None, "band_metadata_conflict"),
        ("unit", "celsius", "band_metadata_conflict"),
        ("scale", None, "ambiguous_encoding"),
        ("offset", 150, "ambiguous_encoding"),
        ("data_type", "float32", "band_metadata_conflict"),
        ("nodata", 1, "band_metadata_conflict"),
    ],
)
def test_band_contract(tmp_path, monkeypatch, key, value, code):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    req._landsat_st["band"][key] = value
    assert_refused(tmp_path, ctx, req, "landsat_lst_" + code)


@pytest.mark.parametrize(
    "attr,value,code",
    [
        ("scene_id", "other", "catalogue_contract_required"),
        ("raster_url", URL + "other", "catalogue_contract_required"),
        ("field_id", "fld_b", "field_unavailable"),
        ("tenant_id", OTHER, "field_unavailable"),
        ("geometry_revision", 2, "field_revision_changed"),
        ("clip_polygon_geojson", None, "invalid_field_geometry"),
        (
            "clip_polygon_geojson",
            {"type": "Point", "coordinates": [45, 15]},
            "invalid_field_geometry",
        ),
        (
            "clip_polygon_geojson",
            {
                "type": "Polygon",
                "coordinates": [[[45, 15], [46, 16], [46, 15], [45, 16], [45, 15]]],
            },
            "invalid_field_geometry",
        ),
        ("clip_polygon_geojson", mapping(box(44, 15, 46, 16)), "clip_outside_field"),
    ],
)
def test_request_binding(tmp_path, monkeypatch, attr, value, code):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    setattr(req, attr, value)
    assert_refused(tmp_path, ctx, req, "landsat_lst_" + code)


def test_public_request_cannot_supply_receipt(tmp_path, monkeypatch):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    external = models.ProcessRequest.model_validate(
        req.model_dump() | {"_landsat_st": req._landsat_st}
    )
    assert_refused(tmp_path, ctx, external, "landsat_lst_catalogue_contract_required")


def test_discovery_requires_one_surface_temperature_band(tmp_path, monkeypatch):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    feat["collection"] = "landsat-c2-l1"
    req._landsat_st = stac_search.landsat_unique_payload(feat)["thermal_contract"]
    assert_refused(tmp_path, ctx, req, "landsat_lst_catalogue_contract_required")
    assets = feat["assets"]
    assets["st_b10"] = assets["lwir11"]
    assert stac_search.landsat_unique_payload(feat) is None
    del assets["st_b10"]
    assets["st_qa"] = dict(assets.pop("lwir11"), title="Surface Temperature Quality")
    assert stac_search.landsat_unique_payload(feat) is None


def test_checksum_and_gdal_scale_conflicts(tmp_path, monkeypatch):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    req._landsat_st["checksum"] = "1220" + "0" * 64
    assert_refused(tmp_path, ctx, req, "landsat_lst_asset_integrity_mismatch")
    with rasterio.open(tmp_path / "st.tif", "r+") as ds:
        ds.scales = [0.1]
    assert_refused(tmp_path, ctx, req, "landsat_lst_tiff_metadata_conflict")


def test_qa_required_on_matching_grid(tmp_path, monkeypatch):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    with rasterio.open(tmp_path / "qa.tif", "r+") as ds:
        ds.transform = from_origin(500001, 1700000, 30, 30)
    assert_refused(tmp_path, ctx, req, "landsat_lst_qa_grid_mismatch")
    req._landsat_st["qa"] = None
    assert_refused(tmp_path, ctx, req, "landsat_lst_qa_pixel_missing")


def test_empty_and_oversized_windows(tmp_path, monkeypatch):
    import raster_settings

    ctx, req, _ = make_case(tmp_path, monkeypatch)
    with rasterio.open(tmp_path / "st.tif", "r+") as ds:
        ds.write(np.zeros(ds.shape, dtype="uint16"), 1)
    req._landsat_st["checksum"] = None
    assert_refused(tmp_path, ctx, req, "raw_raster_no_valid_pixels")
    monkeypatch.setattr(raster_settings, "RASTER_MAX_READ_BAND_PIXELS", 8)
    assert_refused(tmp_path, ctx, req, "landsat_lst_window_too_large")


def test_nonoverlapping_field(tmp_path, monkeypatch):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    req.clip_polygon_geojson = mapping(box(44, 15, 44.1, 15.1))
    with rasterio.open(tmp_path / "st.tif") as src:
        footprint = rasterio.warp.transform_bounds(src.crs, "EPSG:4326", *src.bounds)
    assert not box(*footprint).intersects(box(44, 15, 44.1, 15.1))

    async def stored(*_):
        return {"geometry": req.clip_polygon_geojson, "revision": 4}

    monkeypatch.setattr(db_persist, "fetch_field_geometry_with_revision", stored)
    assert_refused(tmp_path, ctx, req, "landsat_lst_field_outside_scene")


def test_source_cog_reingested_as_kelvin(tmp_path, monkeypatch):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    first, *_ = ctx._process_precomputed_pixels(req, "original")
    path = Path(first["cog"]["path"])
    asset = feat["assets"]["lwir11"]
    asset.update(
        href=URL + path.name,
        **{"file:checksum": "1220" + hashlib.sha256(path.read_bytes()).hexdigest()},
    )
    asset["raster:bands"][0].update(
        data_type="float32", scale=1, offset=0, nodata=ctx.RASTER_NODATA
    )
    req._landsat_st = stac_search.landsat_unique_payload(feat)["thermal_contract"]
    req.raster_url = asset["href"]
    req.apply_cloud_mask = False  # input COG already contains the original per-pixel validity mask
    again, *_ = ctx._process_precomputed_pixels(req, "derived")
    assert again["thermal"]["encoding"] == "kelvin"
    assert again["valid_pixels"] == 1 and again["mean"] == first["mean"]


def test_raw_geotiff_scale_and_stac_scale_applied_once(tmp_path, monkeypatch):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    with rasterio.open(tmp_path / "st.tif", "r+") as ds:
        ds.scales, ds.offsets = [0.00341802], [149.0]
    req._landsat_st["checksum"] = None
    for _ in range(2):
        stats, *_ = ctx._process_precomputed_pixels(req, "repeat")
        assert stats["mean"] == pytest.approx(EXPECTED, abs=2e-5)
        assert stats["thermal"]["asset_integrity"][0]["verdict"] == "no_checksum"


def test_tenant_b_sees_only_its_field(tmp_path, monkeypatch):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    west_field = transform_geom(CRS, "EPSG:4326", mapping(box(500001, 1699851, 500029, 1699999)))
    req.tenant_id, req.field_id, req.clip_polygon_geojson = OTHER, "fld_b", west_field

    async def stored(field, tenant):
        if (field, tenant) == ("fld_b", OTHER):
            return {"geometry": west_field, "revision": 4}
        return None

    monkeypatch.setattr(db_persist, "fetch_field_geometry_with_revision", stored)
    stats, *_ = ctx._process_precomputed_pixels(req, "B")
    assert stats["valid_pixels"] == 5
    assert stats["mean"] == pytest.approx(58000 * 0.00341802 + 149)
    req.clip_polygon_geojson = field_polygon()
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        ctx._process_precomputed_pixels(req, "foreign")
    assert refused.value.status_code == 403


def test_qa_not_requested_and_raw_range(tmp_path, monkeypatch):
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    with rasterio.open(tmp_path / "st.tif", "r+") as ds:
        arr = ds.read(1)
        arr[1, 2] = 292  # non-fill, below USGS valid range
        ds.write(arr, 1)
    req._landsat_st["checksum"] = None
    req.apply_cloud_mask = False
    stats, *_ = ctx._process_precomputed_pixels(req, "noqa")
    assert stats["valid_pixels"] == 2 and stats["nodata_pixels"] == 6
    assert stats["thermal"]["qa_mask_version"] is None
    assert stats["cloud_pct"] is None
    assert not stats["validated_raster_product"]["cloud_mask_applied"]


def test_calibrated_nonfinite_and_internal_mask(tmp_path, monkeypatch):
    ctx, req, _ = make_case(tmp_path, monkeypatch, True)
    with rasterio.open(tmp_path / "st.tif", "r+") as ds:
        arr = ds.read(1)
        arr[1, 2], arr[1, 3], arr[2, 1] = np.inf, np.nan, 299
        ds.write(arr, 1)
        valid = np.full(ds.shape, 255, dtype="uint8")
        valid[2, 1] = 0
        ds.write_mask(valid)
    req._landsat_st["checksum"] = None
    stats, *_ = ctx._process_precomputed_pixels(req, "finite")
    assert stats["valid_pixels"] == 1 and stats["mean"] == pytest.approx(EXPECTED)


def test_official_usgs_objects_are_read_as_the_paying_requester(tmp_path, monkeypatch):
    """LANDSAT-REQUESTER-PAYS-DEPLOY-UNPROVEN-01: the usgs-landsat bucket is requester-pays,
    so GDAL must declare the payer for those objects and for nothing else."""
    import landsat_st

    seen = []

    class Env:
        def __init__(self, **options):
            seen.append(("env", options))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            seen.append(("env_exit",))
            return False

    class Opened:
        def __init__(self, path):
            seen.append(("open", path))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(rasterio, "Env", Env)
    monkeypatch.setattr(rasterio, "open", Opened)
    href = (
        "s3://usgs-landsat/collection02/level-2/standard/oli-tirs/2026/166/049/"
        "LC09_L2SP_166049_20261101_20261102_02_T1/"
        "LC09_L2SP_166049_20261101_20261102_02_T1_ST_B10.TIF"
    )
    with landsat_st._open_raster(href):
        pass
    assert seen == [("env", {"AWS_REQUEST_PAYER": "requester"}), ("open", href), ("env_exit",)]

    seen.clear()
    local = str(tmp_path / "b10.tif")
    with landsat_st._open_raster(local):
        pass
    assert seen == [("open", local)], "a local or HTTPS band must not be read as a payer"


def test_receipt_states_emissivity_source_and_absent_uncertainty(tmp_path, monkeypatch):
    """The LST receipt claimed no limitation: USGS C2 ST emissivity comes from ASTER GED,
    and the ST_QA uncertainty band is not read on this path, so no uncertainty is claimed."""
    ctx, req, _ = make_case(tmp_path, monkeypatch)
    stats, *_ = ctx._process_precomputed_pixels(req, "layer")
    thermal = stats["thermal"]
    assert thermal["emissivity_source"] == "ASTER_GED"
    assert thermal["uncertainty_k"] is None
    assert "st_qa_uncertainty_not_read" in thermal["limitations"]


# Regression probes ported from independent lab receipt 1866-v1.
# Native-grid pixel-centre expectations are independent of landsat_st.read.
PARTIAL_VALID = np.ones((5, 5), bool)
PARTIAL_VALID[1:4, 1:4] = False
PARTIAL_VALID[1, 1] = PARTIAL_VALID[2, 2] = PARTIAL_VALID[3, 3] = True
PARTIAL_VALID[3, 3] = False  # cloudy in QA

PARTIAL_DIRECTIONS = {
    "left": (-1.95, 0.05, 1.95, 1.95),
    "right": (3.05, 0.05, 6.95, 1.95),
    "top": (0.05, -1.95, 1.95, 1.95),
    "bottom": (0.05, 3.05, 1.95, 6.95),
    "top_left_corner": (-1.95, -1.95, 1.95, 1.95),
    "bottom_right_corner": (3.05, 3.05, 6.95, 6.95),
    "inside_control": (1.05, 1.05, 2.95, 2.95),
}


def _expected_partial_direction(c0, r0, c1, r1):
    cols = [c for c in range(-10, 15) if c0 < c + 0.5 < c1]
    rows = [r for r in range(-10, 15) if r0 < r + 0.5 < r1]
    cells = [(r, c) for r in rows for c in cols]
    scene = [(r, c) for r, c in cells if 0 <= r < 5 and 0 <= c < 5]
    valid = [(r, c) for r, c in scene if PARTIAL_VALID[r, c]]
    return len(cells), len(scene), len(valid)


@pytest.mark.parametrize("calibrated", [False, True], ids=["DN", "kelvin"])
@pytest.mark.parametrize("name", list(PARTIAL_DIRECTIONS))
def test_partial_scene_direction(tmp_path, monkeypatch, calibrated, name):
    ctx, req, _ = make_case(tmp_path, monkeypatch, calibrated)
    c0, r0, c1, r1 = PARTIAL_DIRECTIONS[name]
    ring = [GRID * p for p in box(c0, r0, c1, r1).exterior.coords]
    req.clip_polygon_geojson = transform_geom(CRS, "EPSG:4326", mapping(Polygon(ring)))

    async def saved(field_id, tenant_id):
        assert (field_id, tenant_id) == ("fld_a", TENANT)
        return {"geometry": req.clip_polygon_geojson, "revision": 4}

    monkeypatch.setattr(db_persist, "fetch_field_geometry_with_revision", saved)
    stats, _, _, _ = ctx._process_precomputed_pixels(req, "probe")
    full, scene, valid = _expected_partial_direction(c0, r0, c1, r1)
    th = stats["thermal"]
    got = (
        th.get("field_pixels"),
        th.get("scene_field_pixels"),
        th.get("outside_scene_field_pixels"),
        stats["valid_pixels"],
        stats["nodata_pixels"],
    )
    assert got == (full, scene, full - scene, valid, full - valid), (
        name,
        got,
        (full, scene, valid),
    )
    assert th["scene_coverage_fraction"] == pytest.approx(scene / full)
    assert ("field_partially_outside_scene" in th["limitations"]) == (scene < full)


PARTIAL_SHAPES = {
    # L-shapes: the in-scene part differs from the outside part.
    "left_L": (
        [(-1.95, 0.05), (1.95, 0.05), (1.95, 0.95), (-0.95, 0.95), (-0.95, 1.95), (-1.95, 1.95)],
        [],
    ),
    "top_L": (
        [(0.05, -1.95), (1.95, -1.95), (1.95, -1.05), (0.95, -1.05), (0.95, 1.95), (0.05, 1.95)],
        [],
    ),
    "right_L": (
        [(3.05, 0.05), (6.95, 0.05), (6.95, 1.95), (5.95, 1.95), (5.95, 0.95), (3.05, 0.95)],
        [],
    ),
    "bottom_L": (
        [(0.05, 3.05), (0.95, 3.05), (0.95, 5.95), (1.95, 5.95), (1.95, 6.95), (0.05, 6.95)],
        [],
    ),
    "left_hole_outside": (
        list(box(-1.95, 0.05, 1.95, 1.95).exterior.coords),
        [list(box(-1.9, 1.1, -1.1, 1.9).exterior.coords)],
    ),
    # Edge crosses column 1 without covering its centre.
    "edge_touch": (list(box(-1.95, 0.05, 1.4, 1.95).exterior.coords), []),
}


def _expected_partial_shape(ext, holes):
    poly = Polygon(ext, holes)
    cells = [
        (r, c)
        for r in range(-10, 15)
        for c in range(-10, 15)
        if poly.contains(Point(c + 0.5, r + 0.5))
    ]
    scene = [(r, c) for r, c in cells if 0 <= r < 5 and 0 <= c < 5]
    return len(cells), len(scene), sum(1 for r, c in scene if PARTIAL_VALID[r, c])


def _set_partial_geometry(req, monkeypatch, ext, holes):
    def g(ring):
        return [GRID * p for p in ring]

    req.clip_polygon_geojson = transform_geom(
        CRS, "EPSG:4326", mapping(Polygon(g(ext), [g(h) for h in holes]))
    )

    async def saved(field_id, tenant_id):
        assert (field_id, tenant_id) == ("fld_a", TENANT)
        return {"geometry": req.clip_polygon_geojson, "revision": 4}

    monkeypatch.setattr(db_persist, "fetch_field_geometry_with_revision", saved)


@pytest.mark.parametrize("calibrated", [False, True], ids=["DN", "kelvin"])
@pytest.mark.parametrize("name", list(PARTIAL_SHAPES))
def test_partial_scene_shape(tmp_path, monkeypatch, calibrated, name):
    ctx, req, _ = make_case(tmp_path, monkeypatch, calibrated)
    ext, holes = PARTIAL_SHAPES[name]
    _set_partial_geometry(req, monkeypatch, ext, holes)
    stats, _, _, _ = ctx._process_precomputed_pixels(req, "probe2")
    full, scene, valid = _expected_partial_shape(ext, holes)
    th = stats["thermal"]
    got = (
        th.get("field_pixels"),
        th.get("scene_field_pixels"),
        stats["valid_pixels"],
        stats["nodata_pixels"],
    )
    assert got == (full, scene, valid, full - valid), (name, got, (full, scene, valid))
    assert th.get("field_support_version") == "landsat-c2-requested-grid-coverage/1"


@pytest.mark.parametrize(
    "limit,refused", [(6, True), (8, False)], ids=["below-full-window", "at-full-window"]
)
def test_ceiling_counts_the_full_requested_window(tmp_path, monkeypatch, limit, refused):
    # left case: full native window 2x4 = 8 pixels, scene window 2x2 = 4.
    ctx, req, _ = make_case(tmp_path, monkeypatch, False)
    _set_partial_geometry(req, monkeypatch, list(box(-1.95, 0.05, 1.95, 1.95).exterior.coords), [])
    monkeypatch.setattr(landsat_st.raster_settings, "RASTER_MAX_READ_BAND_PIXELS", limit)
    if refused:
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as ei:
            ctx._process_precomputed_pixels(req, "ceiling")
        assert getattr(ei.value, "status_code", None) == 413 and "window_too_large" in str(
            ei.value.detail
        )
    else:
        stats, _, _, _ = ctx._process_precomputed_pixels(req, "ceiling")
        assert stats["thermal"]["field_pixels"] == 8


def test_support_version_is_part_of_product_identity(tmp_path, monkeypatch):
    _, req, feat = make_case(tmp_path, monkeypatch, False)
    contract = stac_search.landsat_unique_payload(feat)["thermal_contract"]

    def key():
        return landsat_st.product_identity(
            req.tenant_id,
            req.field_id,
            req.clip_polygon_geojson,
            req.geometry_revision,
            req.provider,
            req.scene_id,
            contract,
            True,
        ).key()

    before = key()
    monkeypatch.setattr(landsat_st, "FIELD_SUPPORT_VERSION", "lab-probe-other-version")
    assert key() != before
