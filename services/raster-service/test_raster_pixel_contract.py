"""What a pixel may count as, one calibration for one request, and a picture that is no measurement.

Every case runs the product's own reader on a small GeoTIFF written here: synthetic pixels, no
remote raster, no store. The figures in the comments were read on the code before the change.
"""

from __future__ import annotations

import itertools

import numpy as np
import pytest
import raster_job_orchestration
import raster_processing_runtime
import rasterio
from fastapi import HTTPException
from indicator_batch_claim import batch_claim_key
from pydantic import ValidationError
from raster_api_models import (
    BandMapping,
    BatchProcessRequest,
    IndicatorKind,
    JobStatus,
    ProcessRequest,
)
from raster_cloud_mask_strategies import LandsatQAPixelStrategy, Sentinel2SCLStrategy
from raster_indices_evidence import assess_layer
from rasterio.transform import from_origin
from rasterio.warp import transform_geom

pytestmark = pytest.mark.unit

SIZE = 32
CRS = "EPSG:32638"
LEFT = np.arange(SIZE) < SIZE // 2  # the western half of every row
DECODED_LANDSAT = 11 / 45  # DN 15000/20000 x 2.75e-5 - 0.2
RAW_LANDSAT = 1 / 7
CALIBRATION = {"reflectance_scale": 2.75e-5, "reflectance_offset": -0.2}


def _clip(west=400000 - 90, east=400000 + 30 * (SIZE + 3)):
    """A field boundary; by default one that holds the whole scene."""
    north, south = 1770000 + 90, 1770000 - 30 * (SIZE + 3)
    ring = [[west, south], [east, south], [east, north], [west, north], [west, south]]
    return transform_geom(CRS, "EPSG:4326", {"type": "Polygon", "coordinates": [ring]})


def _scene(folder, *bands, dtype="float32", nodata=-9999, scale=None, offset=0.0):
    path = folder / f"scene_{len(list(folder.iterdir()))}.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=SIZE,
        height=SIZE,
        count=len(bands),
        dtype=dtype,
        crs=CRS,
        transform=from_origin(400000, 1770000, 30, 30),
        nodata=nodata,
    ) as ds:
        for index, band in enumerate(bands, 1):
            ds.write(np.broadcast_to(np.asarray(band, dtype=dtype), (SIZE, SIZE)), index)
        if scale is not None:
            ds.scales, ds.offsets = (scale,) * len(bands), (offset,) * len(bands)
    return path


def _request(path, **options):
    values = {
        "tenant_id": "t",
        "raster_url": path.as_uri(),
        "indicator": "ndvi",
        "source_format": "sentinel2_l2a",
        "bands": BandMapping(red=1, nir=2),
        "apply_cloud_mask": False,
    }
    return ProcessRequest(**(values | options))


def _stats(path, **options):
    request = _request(path, **options)
    return raster_processing_runtime.process_pixels(request, "p", upload_dir=str(path.parent))[0]


def _refused(path, **options):
    with pytest.raises(HTTPException) as refusal:
        _stats(path, **options)
    assert refusal.value.status_code == 422
    return refusal.value.detail["code"]


# --- a QA sample that the file declares missing -------------------------------------------------


def _verdict(stats):
    names = ("valid_pixels", "nodata_pixels", "cloud_pct", "raw_quality_score")
    return {name: stats[name] for name in names} | {"mean": round(stats["mean"], 6)}


@pytest.mark.parametrize(
    "source_format,name,clear,missing,nodata",
    [
        # Unclipped, the missing half counted as clear: every pixel, mean 0.25, quality 1.0.
        ("sentinel2_l2a", "scl", 4, -9999, -9999),
        ("sentinel2_l2a", "scl", 4, 255, 255),
        # Clipped, the missing half was filled with 0, which both of these read as clear sky.
        ("sentinel2_l2a", "clm", 0, -9999, -9999),
        ("sentinel2_l2a", "clm", 0, 200, 200),
        ("landsat8", "qa_pixel", 21824, 1, 1),
    ],
)
def test_a_missing_qa_sample_is_no_observation_with_or_without_a_clip(
    tmp_path, source_format, name, clear, missing, nodata
):
    red = np.where(LEFT, 0.6, 0.2)  # NDVI 0 where the class is missing, 0.5 where it is clear
    path = _scene(tmp_path, red, 0.6, np.where(LEFT, missing, clear), nodata=nodata)
    options = {
        "source_format": source_format,
        "bands": BandMapping(red=1, nir=2, **{name: 3}),
        "apply_cloud_mask": True,
    }
    whole = _verdict(_stats(path, **options))
    clipped = _verdict(_stats(path, clip_polygon_geojson=_clip(), **options))
    assert whole == clipped
    half = SIZE * SIZE // 2
    assert (whole["valid_pixels"], whole["nodata_pixels"]) == (half, half)
    assert (whole["mean"], whole["cloud_pct"]) == (0.5, 0.0)
    assert whole["raw_quality_score"] == pytest.approx(0.53)


@pytest.mark.parametrize("clip", [None, _clip()], ids=["unclipped", "clipped"])
def test_a_clear_sample_is_not_missing_for_being_zero(tmp_path, clip):
    """NoData 0 belongs to the optical bands of such a stack; 0 is CLM's clear class too."""
    path = _scene(tmp_path, 2000, 6000, 0, dtype="uint16", nodata=0)
    stats = _stats(
        path,
        bands=BandMapping(red=1, nir=2, clm=3),
        apply_cloud_mask=True,
        reflectance_scale=1e-4,
        clip_polygon_geojson=clip,
    )
    assert stats["valid_pixels"] == SIZE * SIZE and stats["mean"] == pytest.approx(0.5)


def test_a_number_that_is_no_scl_class_is_no_clear_sky(tmp_path):
    path = _scene(tmp_path, np.where(LEFT, 0.6, 0.2), 0.6, np.where(LEFT, 255, 4))
    stats = _stats(path, bands=BandMapping(red=1, nir=2, scl=3), apply_cloud_mask=True)
    assert (stats["valid_pixels"], round(stats["mean"], 6)) == (SIZE * SIZE // 2, 0.5)


@pytest.mark.parametrize(
    "stored,seen", [(c, 1 < c < 12 and c not in (3, 8, 9, 10, 11)) for c in range(14)]
)
def test_which_scl_classes_are_seen_ground(stored, seen):
    """Dark, vegetated, bare, water and unclassified ground stays; 12 and 13 are no classes."""
    result = Sentinel2SCLStrategy().apply(
        np=np,
        band_reader={1: np.array([[stored]])}.get,
        band_mapping=BandMapping(scl=1),
        target_shape=(1, 1),
    )
    assert result.mask.tolist() == [[not seen]]


def test_a_missing_clm_sample_makes_the_cloud_probability_beside_it_missing():
    """CLP keeps 0 for missing data too, and only CLM says which zero it is."""
    clm = np.ma.array([[0, 7]], mask=[[False, True]])
    result = Sentinel2SCLStrategy().apply(
        np=np,
        band_reader={1: clm, 2: np.zeros((1, 2))}.get,
        band_mapping=BandMapping(clm=1, clp=2, clp_encoding="percent"),
        target_shape=(1, 2),
    )
    assert "sentinel2_clp_invalid_or_nodata" in result.warnings
    assert result.mask.tolist() == [[False, True]]


@pytest.mark.parametrize(
    "source_format,name,clear", [("sentinel2_l2a", "clm", 0), ("landsat8", "qa_pixel", 21824)]
)
def test_a_qa_sample_that_is_no_number_is_no_clear_sky(tmp_path, source_format, name, clear):
    """All pixels counted, quality 1.0, in a float file without a declared NoData."""
    qa = np.where(LEFT, np.nan, clear)
    path = _scene(tmp_path, np.where(LEFT, 0.6, 0.2), 0.6, qa, nodata=None)
    bands = BandMapping(red=1, nir=2, **{name: 3})
    stats = _stats(path, source_format=source_format, bands=bands, apply_cloud_mask=True)
    assert (stats["valid_pixels"], round(stats["mean"], 6)) == (SIZE * SIZE // 2, 0.5)


def test_pixels_outside_the_field_raise_no_warning_about_the_mask(tmp_path):
    clm = np.zeros((SIZE, SIZE))
    clm[:3, :3] = 255  # the corner that the triangle below leaves out
    south_west, south_east, north_east = _clip()["coordinates"][0][:3]
    stats = _stats(
        _scene(tmp_path, 0.2, 0.6, clm),
        bands=BandMapping(red=1, nir=2, clm=3),
        apply_cloud_mask=True,
        clip_polygon_geojson={
            "type": "Polygon",
            "coordinates": [[south_west, south_east, north_east, south_west]],
        },
    )
    assert "sentinel2_clm_nodata" not in stats["cloud_mask_strategy_warnings"]
    assert 0 < stats["valid_pixels"] < SIZE * SIZE and stats["cloud_pct"] == 0.0


@pytest.mark.parametrize(
    "strategy,name,clear",
    [(Sentinel2SCLStrategy(), "scl", 4), (LandsatQAPixelStrategy(), "qa_pixel", 21824)],
)
def test_the_mask_decides_whatever_class_is_stored_under_it(strategy, name, clear):
    """A file with a mask band keeps an ordinary class where it says there is none."""
    qa = np.ma.array([[clear, clear]], mask=[[False, True]])
    result = strategy.apply(
        np=np,
        band_reader={1: qa}.get,
        band_mapping=BandMapping(**{name: 1}),
        target_shape=(1, 2),
    )
    assert result.mask.tolist() == [[False, True]]
    assert result.cloud_pct == 0.0


# --- one calibration ----------------------------------------------------------------------------


def _batch(path, *indicators, **options):
    values = _request(path, **options).model_dump(
        include=set(BatchProcessRequest.model_fields) - {"indicators"}
    )
    return BatchProcessRequest(indicators=list(indicators or ("ndvi",)), **values)


def _run_batch(path, batch):
    """The real batch loop and the real single run; only the database write is left out."""
    ctx = raster_processing_runtime.make_processing_context(upload_dir=str(path.parent))
    ctx._persist_raster_asset = lambda *a, **k: True
    ctx._jobs.set("batch_contract", {"job_id": "batch_contract", "status": JobStatus.pending})
    raster_job_orchestration.run_batch_processing(ctx, "batch_contract", batch)
    return ctx


@pytest.mark.parametrize("dtype", ["float32", "uint16"])
def test_a_batch_decodes_like_the_single_request(tmp_path, dtype):
    """Float DN gave 0.142857 in a batch, and untagged uint16 was refused there."""
    path = _scene(tmp_path, 15000, 20000, dtype=dtype, nodata=0)
    options = {"source_format": "landsat8", "pixel_values": "raw_dn"} | CALIBRATION
    single = _stats(path, **options)
    ctx = _run_batch(path, _batch(path, **options))
    job = ctx._jobs.get("batch_contract_ndvi")
    assert job["status"] == JobStatus.completed, job
    batch = job["result"]["stats"]
    assert single["mean"] == pytest.approx(DECODED_LANDSAT, abs=1e-6)
    assert batch["mean"] == single["mean"] and _verdict(batch) == _verdict(single)


CHANGED = {
    "tenant_id": "other",
    "field_id": "field-1",
    "raster_url": "file:///other.tif",
    "source_format": "landsat8",
    "bands": BandMapping(red=2, nir=1),
    "clip_polygon_geojson": _clip(),
    "apply_cloud_mask": True,
    "reflectance_scale": 2.75e-5,
    "reflectance_offset": -0.2,
    "pixel_values": "raw_dn",
    "scene_id": "scene-2",
    "capture_datetime": "2026-12-01T00:00:00Z",
    "geometry_revision": 3,
    "raw_qa_required": False,
    "min_raw_quality_score": 0.9,
    "sun_azimuth_deg": 90.0,
    "sun_altitude_deg": 15.0,
}


def test_every_field_of_a_batch_reaches_the_single_requests_and_the_claim_key(tmp_path):
    """A field added to the model and to neither of the two hand-written lists is red here."""
    assert set(CHANGED) == set(BatchProcessRequest.model_fields) - {"indicators"}
    path = _scene(tmp_path, 0.2, 0.6)
    plain = _batch(path)
    seen = []
    ctx = raster_processing_runtime.make_processing_context(upload_dir=str(tmp_path))
    ctx._run_processing = lambda _job, single: seen.append(single)
    keys = {batch_claim_key(plain)}
    for name, value in CHANGED.items():
        changed = plain.model_copy(update={name: value})
        keys.add(batch_claim_key(changed))
        if name != "raster_url":  # there is no other file to open
            raster_job_orchestration.run_batch_processing(ctx, "batch_fields", changed)
            assert getattr(seen.pop(), name) == value, name
    assert len(keys) == len(CHANGED) + 1


def test_a_scale_of_zero_is_refused_not_a_field_of_zeros(tmp_path):
    """NDVI was 0 over every pixel with quality 0.90."""
    path = _scene(tmp_path, 15000, 20000, dtype="uint16", nodata=0)
    for model in (ProcessRequest, BatchProcessRequest):
        for bad in ({"reflectance_scale": 0.0}, {"reflectance_scale": -1e-4}):
            with pytest.raises(ValidationError):
                model(**(_batch(path).model_dump() | {"indicator": "ndvi"} | bad))
        for name, value in itertools.product(CALIBRATION, (float("nan"), float("inf"))):
            with pytest.raises(ValidationError):
                model(**(_batch(path).model_dump() | {"indicator": "ndvi", name: value}))


@pytest.mark.parametrize(
    "scale,offset", [(0.0, 0.2), (-1e-4, 0.2), (float("nan"), 0.0), (1e-4, float("inf"))]
)
@pytest.mark.parametrize("indicator", ["ndvi", "truecolor"])
def test_a_scale_in_the_file_that_is_none_is_refused_too(tmp_path, indicator, scale, offset):
    path = _scene(
        tmp_path, 15000, 20000, 9000, dtype="uint16", nodata=0, scale=scale, offset=offset
    )
    bands = BandMapping(red=1, nir=2, green=2, blue=3)
    code = _refused(path, indicator=indicator, source_format="landsat8", bands=bands)
    assert code == "reflectance_scale_invalid"


@pytest.mark.parametrize("indicator", ["ndvi", "truecolor"])
def test_floats_declared_reflectance_in_a_file_that_decodes_them_are_refused(tmp_path, indicator):
    """The tags were applied to them: 0.3333 where the declared reflectance gives 0.5."""
    path = _scene(tmp_path, 0.2, 0.6, 0.3, scale=0.5, offset=0.1)
    options = {
        "indicator": indicator,
        "bands": BandMapping(red=1, nir=2, green=2, blue=3),
        "pixel_values": "reflectance",
    }
    assert _refused(path, **options) == "reflectance_declaration_contradicted"
    # Half of the way out is none: the offset of the tags would still be added.
    assert (
        _refused(path, reflectance_scale=1.0, **options) == "reflectance_declaration_contradicted"
    )
    # The caller who knows that the tags are stale says so, and they are not applied.
    stats = _stats(path, reflectance_scale=1.0, reflectance_offset=0.0, **options)
    if indicator == "ndvi":
        assert stats["mean"] == pytest.approx(0.5)


def test_tags_still_decode_a_file_nobody_declared_otherwise(tmp_path):
    floats = _scene(tmp_path, 15000, 20000, nodata=0, scale=2.75e-5, offset=-0.2)
    for declared in ({}, {"pixel_values": "raw_dn"}):
        stats = _stats(floats, source_format="landsat8", **declared)
        assert stats["mean"] == pytest.approx(DECODED_LANDSAT, abs=1e-6)
    # Whole numbers are no reflectance as stored, so tags beside the word contradict nothing.
    whole = _scene(tmp_path, 15000, 20000, dtype="uint16", nodata=0, scale=2.75e-5, offset=-0.2)
    stats = _stats(whole, source_format="landsat8", pixel_values="reflectance")
    assert stats["mean"] == pytest.approx(DECODED_LANDSAT, abs=1e-6)


# --- a picture is no measurement ----------------------------------------------------------------

RGB = {"indicator": "truecolor", "bands": BandMapping(red=1, green=2, blue=3, scl=4)}


def _colours(path, **options):
    request = _request(path, **(RGB | options))
    stats, _, _, meta = raster_processing_runtime.process_pixels(
        request, "p", upload_dir=str(path.parent)
    )
    with rasterio.open(meta["cog_url"].removeprefix("file://")) as picture:
        return stats, picture.read()[:, 0, 0].tolist()


@pytest.mark.parametrize("declared", [{}, {"pixel_values": "reflectance"}])
def test_a_float_reflectance_picture_is_not_black(tmp_path, declared):
    """Scaled by 0.0001 once more, it was [0, 0, 0, 255] unless scale 1 was sent."""
    path = _scene(tmp_path, 0.2, 0.3, 0.15, 4)
    assert _colours(path, **declared)[1] == [51, 76, 38, 255]
    assert _colours(path, reflectance_scale=1.0)[1] == [51, 76, 38, 255]


@pytest.mark.parametrize(
    "dtype,declared", [("uint16", {}), ("float32", {"pixel_values": "raw_dn"})]
)
def test_stored_numbers_keep_the_sentinel_scale(tmp_path, dtype, declared):
    path = _scene(tmp_path, 2001, 3001, 1501, 4, dtype=dtype, nodata=0)
    assert _colours(path, **declared)[1] == [51, 76, 38, 255]


def test_undeclared_numbers_do_not_become_a_white_picture(tmp_path):
    red = np.where(LEFT, 0, 2001)  # the file declares some of them missing
    path = _scene(tmp_path, red, 3001, 1501, 4, nodata=0)
    assert _refused(path, **RGB) == "reflectance_scale_not_declared"
    landsat = _scene(tmp_path, 15000, 20000, 9000, 4, dtype="uint16", nodata=0)
    for source in ("landsat8", "sentinel2_l1c", "custom"):
        code = _refused(landsat, **RGB, source_format=source)
        assert code == "reflectance_scale_not_declared"
        # Sent or in the file, an offset alone declares no scale: it passed for one, and was white.
        code = _refused(landsat, **RGB, source_format=source, reflectance_offset=-0.2)
        assert code == "reflectance_scale_not_declared"
    tagged = _scene(tmp_path, 2001, 3001, 1501, 4, scale=1.0, offset=-0.1)
    for path, options in (
        (tagged, {}),
        (_scene(tmp_path, 2001, 3001, 1501, 4), {"reflectance_offset": -0.1}),
    ):
        assert _refused(path, **RGB, **options) == "reflectance_scale_not_declared"
    # The caller who sends a scale has declared it, whatever it gives.
    assert _colours(landsat, source_format="landsat8", reflectance_scale=1.0)[1][0] == 255
    assert _colours(_scene(tmp_path, 1.6, 1.6, 1.6, 9))[1] == [255] * 4  # a bright cloud
    photo = _scene(tmp_path, 51, 76, 38, 4, dtype="uint8", nodata=None)
    assert _colours(photo, source_format="custom")[1] == [255] * 4  # bytes are left as they were
    glint = np.where(np.arange(SIZE) < 3, 40.0, 0.2)  # a few impossible pixels refuse nothing
    assert _colours(_scene(tmp_path, glint, 0.3, 0.15, 4))[1][0] == 255


@pytest.mark.parametrize("scl", [4, 9], ids=["clear", "under cloud"])
def test_a_picture_says_that_it_measures_nothing_and_why(tmp_path, scl):
    """Under full cloud it reported every pixel valid beside a mean of 0.0."""
    stats, _ = _colours(_scene(tmp_path, 0.2, 0.3, 0.15, scl), apply_cloud_mask=True)
    assert stats["valid_pixels"] == SIZE * SIZE  # they have a colour, and that is all it says
    assert stats["measurement"] is False
    assert stats["not_a_measurement_reasons"] == [
        "display_image_has_no_index_value",
        "cloud_not_assessed",
    ]
    assert [stats[name] for name in ("min", "max", "mean", "std")] == [None] * 4
    assert (stats["cloud_pct"], stats["cloud_mask_applied"]) == (None, False)


def test_a_picture_made_by_the_provider_says_the_same(tmp_path):
    path = _scene(tmp_path, 51, 76, 38, 255, dtype="uint8", nodata=None)
    request = _request(path, precomputed_index=True, **RGB)
    stats, *_ = raster_processing_runtime.process_precomputed_truecolor(
        request, upload_dir=str(tmp_path)
    )
    assert stats["valid_pixels"] == SIZE * SIZE and stats["mean"] is None
    assert stats["measurement"] is False and stats["not_a_measurement_reasons"]


def test_an_empty_picture_is_refused_and_no_file_is_left(tmp_path):
    """A transparent file was published with 0 valid pixels."""
    path = _scene(tmp_path, -9999, -9999, -9999, 4)
    before = set(tmp_path.iterdir())
    assert _refused(path, **RGB) == "raw_raster_no_valid_pixels"
    assert set(tmp_path.iterdir()) == before


def test_no_reader_takes_a_picture_for_evidence(tmp_path):
    """Neither the job's own answer nor a layer that every other rule would accept."""
    path = _scene(tmp_path, 0.2, 0.3, 0.15, 4)
    batch = _batch(path, IndicatorKind.truecolor, bands=RGB["bands"])
    ctx = _run_batch(path, batch)
    job = ctx._jobs.get("batch_contract_truecolor")
    assert job["status"] == JobStatus.completed, job
    assert job["result"]["stats"]["measurement"] is False
    evidence = job["result"]["evidence"]
    assert evidence["sufficient"] is False
    assert "display_image_not_a_measurement" in evidence["reasons"]
    clear = {"cloud_pct": 0, "valid_pixel_ratio": 1.0, "field_coverage": {"valid_pixel_ratio": 1.0}}
    assert assess_layer(clear | {"index": "ndvi"})["sufficient"] is True
    assert assess_layer(clear | {"index": "truecolor"})["reasons"] == [
        "display_image_not_a_measurement"
    ]


# --- the evidence of a layer --------------------------------------------------------------------

GOOD = {
    "index": "ndvi",
    "cloud_pct": 0,
    "quality_score": 0.9,
    "valid_pixel_ratio": 1.0,
    "field_coverage": {"valid_pixel_ratio": 1.0},
}


@pytest.mark.parametrize(
    "change,reasons,score",
    [
        ({}, [], 0.9),
        ({"quality_score": 1.0}, [], 1.0),
        ({"quality_score": 1.2}, ["quality_score_invalid"], None),
        ({"quality_score": -0.1}, ["quality_score_invalid"], None),
        ({"quality_score": "0.1"}, ["quality_score_invalid"], None),
        ({"quality_score": "0.9", "confidence": 0.9}, ["quality_score_invalid"], None),
        ({"quality_score": True}, ["quality_score_invalid"], None),
        ({"quality_score": float("nan")}, ["quality_score_invalid"], None),
        ({"quality_score": 0.0, "confidence": 0.9}, ["quality_score_below_minimum"], 0.0),
        ({"quality_score": None, "confidence": 0.1}, ["quality_score_below_minimum"], 0.1),
        ({"quality_score": None, "confidence": 1.2}, ["quality_score_invalid"], None),
        ({"quality_score": None, "confidence": 0.55}, [], 0.55),
        ({"quality_score": None}, [], None),
        ({"quality_gate_passed": False}, ["upstream_quality_gate_failed"], 0.9),
        ({"quality_gate_passed": None}, ["upstream_quality_gate_failed"], 0.9),
        ({"quality_gate_passed": True, "real_data": True}, [], 0.9),
        ({"real_data": False}, ["not_real_data"], 0.9),
        ({"real_data": None}, ["not_real_data"], 0.9),
    ],
)
def test_the_quality_recorded_with_a_layer_is_read_as_it_was_recorded(change, reasons, score):
    evidence = assess_layer(GOOD | change)
    assert (evidence["reasons"], evidence["quality_score"]) == (reasons, score)
    assert evidence["sufficient"] is not bool(reasons)


@pytest.mark.parametrize("name", ["source_format", "source", "satellite"])
def test_a_drone_image_is_one_whichever_name_the_word_is_kept_under(name):
    """``raster_assets.satellite`` holds the source format raster wrote there."""
    drone = GOOD | {name: "drone_orthomosaic"}
    assert assess_layer(drone)["reasons"] == ["cloud_not_accounted_for"]
    accepted = {"drone_quality": {"accepted": True, "reasons": []}}
    assert assess_layer(drone | accepted)["sufficient"] is True
    assert assess_layer(GOOD | {name: "sentinel2_l2a"})["sufficient"] is True


def test_product_key_tracks_the_effective_pixel_calibration(tmp_path, monkeypatch):
    """Same scene, same algorithm, different optical products must not share a row."""
    import db_persist
    from raster_asset_persistence import persist_raster_asset

    path = _scene(tmp_path, 2000, 6000, dtype="uint16", nodata=0, scale=0.0001)
    inserted = []

    async def record(**kwargs):
        inserted.append(kwargs)
        return True

    monkeypatch.setattr(db_persist, "insert_raster_asset", record)
    monkeypatch.setattr(db_persist, "ATOMIC_OUTBOX", True)

    def store(**overrides):
        req = _request(
            path,
            field_id="fld_calibration",
            tenant_id="11111111-2222-4333-8444-555555555555",
            scene_id="SCENE_01",
            capture_datetime="2026-09-01",
            **overrides,
        )
        stats, bounds, _, meta = raster_processing_runtime.process_pixels(
            req, "p", upload_dir=str(tmp_path)
        )
        assert persist_raster_asset(req, path.as_uri(), meta, bounds, stats)
        return inserted[-1]["product_identity_key"], stats["mean"]

    original, first = store(pixel_values="raw_dn")
    explicit, _ = store(pixel_values="raw_dn", reflectance_scale=0.0001, reflectance_offset=0.0)
    changed, second = store(pixel_values="raw_dn", reflectance_offset=-0.1)
    repeated, _ = store(pixel_values="raw_dn", reflectance_offset=-0.1)
    implicit, _ = store()
    assert first == pytest.approx(0.5)
    assert second == pytest.approx(2 / 3)
    assert original == explicit and changed == repeated
    assert len({original, changed, implicit}) == 3
    with rasterio.open(path, "r+") as src:
        src.offsets = (0.0, -0.1)
    per_band, _ = store(pixel_values="raw_dn")
    assert per_band not in {original, changed, implicit}
    params = inserted[-1]["provenance"]["optical_calibration"]["bands"]
    assert params["1"]["offset"] == 0.0 and params["2"]["offset"] == -0.1
    # The kind of pixel values is told beside the bands: it alone can part two keys.
    kinds = [row["provenance"]["optical_calibration"]["pixel_values"] for row in inserted]
    assert kinds == ["raw_dn"] * 4 + [None, "raw_dn"]
    # All of them are the one product of that scene to the publication, which shows the last.
    shared = {row["provenance"]["undeclared_product_key"] for row in inserted}
    assert len(shared) == 1 and not shared & {original, changed, implicit, per_band}


def test_rgb_calibration_records_sentinel_fallback_and_override(tmp_path):
    path = _scene(tmp_path, 2001, 3001, 1501, 4, dtype="uint16", nodata=0)

    def calibration(**options):
        request = _request(path, **(RGB | options))
        _, _, _, meta = raster_processing_runtime.process_pixels(
            request, "p", upload_dir=str(tmp_path)
        )
        return meta["optical_calibration"]

    implicit = calibration()
    assert implicit["roles"] == {"red": 1, "green": 2, "blue": 3}
    assert implicit["bands"]["1"] == {"dtype": "uint16", "scale": 0.0001, "offset": 0.0}
    assert implicit == calibration(reflectance_scale=0.0001, reflectance_offset=0.0)
    assert calibration(reflectance_offset=-0.1)["bands"]["3"]["offset"] == -0.1
    # -0.0 is no other calibration, and a band that the picture does not read is not in it.
    assert repr(calibration(reflectance_offset=-0.0)) == repr(implicit)
    assert calibration(bands=BandMapping(red=1, green=2, blue=3, nir=4)) == implicit


@pytest.mark.parametrize("options", [{}, RGB], ids=["ndvi", "truecolor"])
def test_a_band_taken_from_the_batch_cache_is_recorded_as_a_read_one(tmp_path, options):
    path = _scene(tmp_path, 2001, 3001, 1501, 4, dtype="uint16", nodata=0, scale=0.0002)
    with rasterio.open(path, "r+") as src:
        src.offsets = (0.0, -0.01, 0.0, 0.0)
    ctx = raster_processing_runtime.make_processing_context(upload_dir=str(tmp_path))
    cache, recorded = {}, []
    with rasterio.open(path) as src:
        for _ in range(2):
            before = len(cache)
            _, _, _, meta = raster_processing_runtime.raster_pixel_processing.process_pixels(
                ctx,
                _request(path, **options),
                "p",
                shared_src=src,
                shared_cache=cache,
            )
            recorded.append(meta["optical_calibration"])
    assert before == len(cache) > 0  # the second one read nothing
    assert recorded[0] == recorded[1]
    assert recorded[0]["bands"]["2"] == {"dtype": "uint16", "scale": 0.0002, "offset": -0.01}
