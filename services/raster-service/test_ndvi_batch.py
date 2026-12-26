"""Current NDVI batch: service boundary, source pixels and local cache coherence."""

import os
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Event

import field_series
import layer_lookup
import ndvi_batch
import numpy as np
import object_store
import pytest
import raster_field_runtime as runtime
import raster_security_context as security
import raster_settings
import rasterio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rasterio.transform import from_origin
from routers import fields, observation_feed

pytestmark = pytest.mark.unit

TENANT = "7ea7e233-3c45-481e-9dc1-ffb296aab7bf"
DAY = "2026-01-03"
PATH = "/internal/v1/ndvi/current-batch"
HEADERS = {"X-Agent-Token": "batch-fixture", "X-Tenant-Id": TENANT}
BODY = {"field_ids": ["one"]}


@pytest.fixture
def api(monkeypatch):
    """Use production token check and tenant extraction, substituting only the DB selection."""
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", HEADERS["X-Agent-Token"])
    monkeypatch.setenv("RASTER_NDVI_BATCH_READ", "1")
    app = FastAPI()
    seen = []

    async def lookup(ids, tenant):
        seen.append((ids, tenant))
        return {fid: [] for fid in reversed(ids)}

    monkeypatch.setattr(ndvi_batch, "select_candidates", lookup)

    @app.middleware("http")
    async def request_scope(request, call_next):
        token = security.REQ_TENANT.set(security.tenant_from_request(request))
        try:
            return await call_next(request)
        finally:
            security.REQ_TENANT.reset(token)

    app.include_router(observation_feed.router)
    with TestClient(app) as client:
        yield client, seen


def test_disabled_by_default(api, monkeypatch):
    client, seen = api
    monkeypatch.delenv("RASTER_NDVI_BATCH_READ")
    assert client.post(PATH, headers=HEADERS, json=BODY).status_code == 404
    assert not seen


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"X-Tenant-Id": TENANT}, 401),
        ({**HEADERS, "X-Agent-Token": "invalid"}, 401),
        ({"X-Agent-Token": HEADERS["X-Agent-Token"]}, 403),
        ({**HEADERS, "X-Tenant-Id": "invalid"}, 403),
    ],
)
def test_requires_service_auth_and_tenant_before_read(api, headers, expected):
    client, seen = api
    assert client.post(PATH, headers=headers, json=BODY).status_code == expected
    assert not seen


def test_no_server_token_denies_read(api, monkeypatch):
    client, seen = api
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "")
    assert client.post(PATH, headers=HEADERS, json=BODY).status_code == 503
    assert not seen


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"field_ids": []},
        {"field_ids": ["x", "x"]},
        {"field_ids": [str(i) for i in range(101)]},
        {"field_ids": ["x" * 51]},
        {"field_ids": [""]},
        {"field_ids": ["f/other"]},
        {"field_ids": [1]},
        {**BODY, "tenant_id": TENANT},
    ],
)
def test_rejects_bad_batch_before_lookup(api, payload):
    client, seen = api
    assert client.post(PATH, headers=HEADERS, json=payload).status_code == 422
    assert not seen


def test_upper_bound_order_and_empty_fields(api):
    client, seen = api
    ids = ["X" * 50] + [f"field_A-{i}" for i in range(99)]
    response = client.post(PATH, headers=HEADERS, json={"field_ids": ids})
    assert response.status_code == 200 and seen == [(ids, TENANT)]
    body = response.json()
    assert body["tenant_id"] == TENANT and body["index"] == "ndvi"
    assert body["observations"] == [{"field_id": fid, "point": None} for fid in ids]


@pytest.fixture
def layer(tmp_path):
    token = security.REQ_TENANT.set(TENANT)
    try:
        yield {
            "field_id": "one",
            "tenant_id": TENANT,
            "acquisition_date": DAY,
            "index": "ndvi",
            "cog_url": (tmp_path / "field.tif").as_uri(),
            "scene_id": "S2_scene",
            "valid_pixel_ratio": 0.75,
            "field_coverage": {"valid_pixel_ratio": 1.0},
            "cloud_pct": 0.0,
            "coverage_ratio": 1.0,
            "asset_status": "ready",
            "algorithm_version": "test-version",
            "geometry_revision": 2,
        }
    finally:
        security.REQ_TENANT.reset(token)


def _write(path, values, *, crs="EPSG:32638", count=1):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=2,
        height=2,
        count=count,
        crs=crs,
        transform=from_origin(417000, 1551000, 10, 10),
        nodata=-9999,
        dtype="float32",
    ) as src:
        for i in range(1, count + 1):
            src.write(np.array(values, dtype="float32").reshape(2, 2), i)


def _read(layer):
    return ndvi_batch.read_stats(layer, "ndvi", DAY, 16)


@pytest.mark.parametrize("kwargs", [{"crs": None}, {"count": 2}])
def test_unqualified_source_cannot_produce_a_mean(tmp_path, layer, kwargs):
    _write(tmp_path / "field.tif", [0.5] * 4, **kwargs)
    assert _read(layer) is None


def test_unsupported_uri_rejected_before_gdal(monkeypatch, layer):
    def forbidden(*args, **kwargs):
        pytest.fail("unrecognized URI reached GDAL")

    monkeypatch.setattr(rasterio, "open", forbidden)
    assert _read({**layer, "cog_url": "ftp://unknown.invalid/example.tif"}) is None


def test_nodata_does_not_turn_into_zero_or_trigger_signed_fallback(tmp_path, layer):
    _write(tmp_path / "field.tif", [-9999] * 4)
    assert _read({**layer, "_report_cog_io_failure": True}) is None


def test_mask_and_nodata_both_excluded_and_zero_stays_valid(tmp_path, layer):
    path = tmp_path / "field.tif"
    _write(path, [0.25, -0.25, 0.75, -9999])
    with rasterio.open(path, "r+") as src:
        src.write_mask(np.array([[255, 255], [0, 255]], dtype="uint8"))
    data = _read(layer)
    assert data["stats"] == {"min": -0.25, "max": 0.25, "mean": 0.0}
    assert field_series.validated_ndvi_point(data, "one", DAY)["mean"] == 0.0


def test_local_stats_cache_follows_overwrites_and_external_mask(tmp_path, layer, monkeypatch):
    path = tmp_path / "field.tif"
    _write(path, [0.25] * 4)
    original = path.stat()
    first = _read(layer)
    assert first["stats"]["mean"] == 0.25
    first["stats"]["mean"] = -1
    with monkeypatch.context() as scoped:
        scoped.setattr(rasterio, "open", lambda *a, **k: pytest.fail("identical source reopened"))
        assert _read(layer)["stats"]["mean"] == 0.25
    with rasterio.open(path, "r+") as src:
        src.write(np.full(src.shape, 0.75, dtype="float32"), 1)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert path.stat().st_size == original.st_size
    assert _read(layer)["stats"]["mean"] == 0.75
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False), rasterio.open(path, "r+") as src:
        src.write_mask(np.zeros(src.shape, dtype="uint8"))
    assert path.with_suffix(".tif.msk").is_file()
    assert _read(layer) is None


@pytest.mark.parametrize("shape", [(31, 33), (256, 256), (256, 257)])
def test_coalesced_read_preserves_source_mask_edges_and_block_budget(tmp_path, shape):
    import indicator_grid

    height, width = shape
    a = np.random.default_rng(16).uniform(-1, 1, shape).astype("float32")
    a[1::3, 0::4] = -9999
    a[3, 3] = np.nan
    mask = np.full(shape, 255, dtype="uint8")
    mask[0::5, 1::7] = 0
    p = tmp_path / "partial.tif"
    with rasterio.open(
        p,
        "w",
        driver="GTiff",
        width=width,
        height=height,
        count=1,
        dtype="float32",
        tiled=True,
        blockxsize=16,
        blockysize=16,
        crs="EPSG:32638",
        transform=from_origin(417000, 1551000, 10, 10),
        nodata=-9999,
    ) as ds:
        ds.write(a, 1)
        ds.write_mask(mask)
    values = a[(mask != 0) & (a != -9999) & np.isfinite(a)].astype("float64")
    expected = {key: round(float(getattr(values, key)()), 4) for key in ("min", "mean", "max")}
    with rasterio.open(p) as src:

        class Bounded:
            width, height, nodata = src.width, src.height, src.nodata
            block_windows = src.block_windows

            def read(self, *args, **kwargs):
                if self.width * self.height > 65536:
                    assert kwargs.get("window") is not None
                return src.read(*args, **kwargs)

        assert indicator_grid.source_pixel_stats(src) == expected
        assert indicator_grid.source_pixel_stats(Bounded(), coalesce_small=True) == expected


def test_summary_cache_is_bounded_and_ignores_a_file_changed_while_it_was_read(
    tmp_path, layer, monkeypatch
):
    import indicator_grid

    monkeypatch.setattr(ndvi_batch, "_summaries", type(ndvi_batch._summaries)())
    path = tmp_path / "field.tif"
    _write(path, [0.25] * 4)
    for n in range(260):
        assert _read({**layer, "scene_id": f"S2_{n}"}) is not None
    assert len(ndvi_batch._summaries) == 256

    ndvi_batch._summaries.clear()
    measure = indicator_grid.source_pixel_stats

    def replaced_meanwhile(src, **kw):
        stats = measure(src, **kw)
        _write(path, [0.75] * 4)
        return stats

    with monkeypatch.context() as scoped:
        scoped.setattr(indicator_grid, "source_pixel_stats", replaced_meanwhile)
        assert _read(layer) is None
        with pytest.raises(layer_lookup.CogReadFailure):  # Never a day without a measurement.
            _read({**layer, "_report_cog_io_failure": True})
    assert not ndvi_batch._summaries
    assert _read(layer)["stats"]["mean"] == 0.75


def test_a_file_replaced_once_is_read_again(tmp_path, layer, monkeypatch):
    import indicator_grid

    monkeypatch.setattr(ndvi_batch, "_summaries", type(ndvi_batch._summaries)())
    path = tmp_path / "field.tif"
    _write(path, [0.25] * 4)
    measure, seen = indicator_grid.source_pixel_stats, []

    def replaced_once(src, **kw):
        seen.append(measure(src, **kw))
        if len(seen) == 1:
            _write(path, [0.75] * 4)
        return seen[-1]

    monkeypatch.setattr(indicator_grid, "source_pixel_stats", replaced_once)
    assert _read(layer)["stats"]["mean"] == 0.75


def test_another_fields_new_file_does_not_hide_a_healthy_image(tmp_path, layer, monkeypatch):
    """All fields' images lie in one directory, and one is published at any moment."""
    import indicator_grid

    monkeypatch.setattr(ndvi_batch, "_summaries", type(ndvi_batch._summaries)())
    _write(tmp_path / "field.tif", [0.25] * 4)
    measure, seen = indicator_grid.source_pixel_stats, []

    def neighbour_arrives(src, **kw):
        seen.append(src)
        (tmp_path / f"neighbour{len(seen)}.tif").write_bytes(b"another field")
        return measure(src, **kw)

    monkeypatch.setattr(indicator_grid, "source_pixel_stats", neighbour_arrives)
    asked = {**layer, "_report_cog_io_failure": True}
    assert _read(asked)["stats"]["mean"] == 0.25
    assert len(seen) == 1 and len(ndvi_batch._summaries) == 1


def test_an_image_that_lost_its_georeferencing_is_unreadable(tmp_path, layer):
    _write(tmp_path / "field.tif", [0.5] * 4, crs=None)
    with pytest.raises(layer_lookup.CogReadFailure):
        _read({**layer, "_report_cog_io_failure": True})


def test_a_second_band_is_unreadable_not_a_day_without_a_measurement(tmp_path, layer):
    _write(tmp_path / "field.tif", [0.5] * 4, count=2)
    with pytest.raises(layer_lookup.CogReadFailure):
        _read({**layer, "_report_cog_io_failure": True})


@pytest.mark.parametrize("error", [ValueError, IndexError, OverflowError])
def test_a_decoding_error_is_an_unreadable_image(tmp_path, layer, monkeypatch, error):
    import indicator_grid

    def fails(src, **kw):
        raise error("damaged block")

    monkeypatch.setattr(ndvi_batch, "_summaries", type(ndvi_batch._summaries)())
    _write(tmp_path / "field.tif", [0.5] * 4)
    monkeypatch.setattr(indicator_grid, "source_pixel_stats", fails)
    assert _read(layer) is None
    with pytest.raises(layer_lookup.CogReadFailure):
        _read({**layer, "_report_cog_io_failure": True})


def test_the_route_takes_the_tenants_prepared_summaries_first(api, monkeypatch):
    import geo_summary_store

    client, seen = api
    warmed = []

    async def warm(tenant):
        warmed.append((tenant, list(seen)))
        return 0

    monkeypatch.setattr(geo_summary_store, "warm_tenant", warm)
    assert client.post(PATH, headers=HEADERS, json=BODY).status_code == 200
    assert warmed == [(TENANT, [])]
    assert client.post(PATH, headers={"X-Tenant-Id": TENANT}, json=BODY).status_code == 401
    assert len(warmed) == 1


def _key(layer):
    return layer_lookup._local_cache_key(layer, "ndvi", DAY, 16, TENANT)


@pytest.mark.parametrize("change", ["pipe", "link", "file", "written"])
def test_a_file_replaced_while_it_is_identified_has_no_identity(
    tmp_path, layer, monkeypatch, change
):
    """The figures of one file must not be kept under what was seen of another."""
    path, other = tmp_path / "field.tif", tmp_path / "other"
    path.write_bytes(b"first")
    other.write_bytes(b"other")
    look, lookups = os.lstat, []

    def replaced(name, *args, **kwargs):
        seen = look(name, *args, **kwargs)
        if os.fspath(name) == str(path) and not lookups:
            lookups.append(name)
            if change == "written":
                path.write_bytes(b"again")
                os.utime(path, ns=(1, 1))
                return seen
            path.unlink()
            if change == "pipe":
                os.mkfifo(path)
            elif change == "link":
                path.symlink_to(other)
            else:
                other.rename(path)
        return seen

    assert _key(layer)
    monkeypatch.setattr(os, "lstat", replaced)
    pool = ThreadPoolExecutor(1)
    try:
        assert pool.submit(_key, layer).result(timeout=5) is None
    finally:
        if change == "pipe":  # lets go of a reader that waits for somebody to write
            os.close(os.open(path, os.O_RDWR | os.O_NONBLOCK))
        pool.shutdown()
    assert lookups


@pytest.mark.parametrize("kind", ["pipe", "directory"])
def test_what_is_not_a_file_is_refused_before_gdal(tmp_path, layer, monkeypatch, kind):
    """GDAL would wait on a pipe for ever, and hold one of the few image threads."""
    path = tmp_path / "field.tif"
    os.mkfifo(path) if kind == "pipe" else path.mkdir()
    monkeypatch.setattr(rasterio, "open", lambda *a, **k: pytest.fail("reached GDAL"))
    with pytest.raises(layer_lookup.CogReadFailure):
        _read({**layer, "_report_cog_io_failure": True})
    with pytest.raises(layer_lookup.CogReadFailure):
        runtime._grid_from_cog({**layer, "_report_cog_io_failure": True}, "ndvi", DAY, 16)
    assert not object_store.exists_locally(str(path))


@pytest.fixture
def first_reading(layer, tmp_path, monkeypatch):
    """Four readers of one unread image; ``opens`` holds the first until ``go`` is set."""
    _write(tmp_path / "field.tif", [0.25] * 4)
    monkeypatch.setattr(ndvi_batch, "_summaries", OrderedDict())
    real, opens, go = rasterio.open, [], Event()

    def opening(*args, **kwargs):
        opens.append(args[0])
        if len(opens) == 1:
            go.wait(20)
        return real(*args, **kwargs)

    monkeypatch.setattr(rasterio, "open", opening)
    pool = ThreadPoolExecutor(4)

    def ask(n):
        return [pool.submit(copy_context().run, _read, layer) for _ in range(n)]

    try:
        yield ask, opens, go
    finally:
        go.set()
        pool.shutdown()
    assert not getattr(ndvi_batch, "_reading", None), "nobody reads, so nothing is held"


def _until(true):
    for _ in range(2000):
        if true():
            return
        Event().wait(0.005)
    pytest.fail("never happened")


def test_an_image_four_requests_need_at_once_is_opened_once(first_reading, monkeypatch):
    ask, opens, go = first_reading
    monkeypatch.setattr(ndvi_batch, "_WAIT_SECONDS", 15, raising=False)  # nobody may need it
    answers = ask(4)

    def all_arrived():
        waiting = sum(users for _, users in getattr(ndvi_batch, "_reading", {}).values())
        return waiting == 4 or len(opens) == 4

    _until(all_arrived)
    go.set()
    assert [a.result(10)["stats"]["mean"] for a in answers] == [0.25] * 4
    assert len(opens) == 1


def test_a_reader_that_hangs_keeps_the_others_only_for_the_set_time(first_reading, monkeypatch):
    ask, opens, _ = first_reading
    monkeypatch.setattr(ndvi_batch, "_WAIT_SECONDS", 0.05, raising=False)
    (stuck,) = ask(1)
    _until(lambda: opens)
    assert [a.result(10)["stats"]["mean"] for a in ask(3)] == [0.25] * 3
    assert not stuck.done()


def test_a_reading_that_fails_lets_the_next_one_try(first_reading, tmp_path, layer):
    ask, _, go = first_reading
    sound = (tmp_path / "field.tif").read_bytes()
    (tmp_path / "field.tif").write_bytes(b"no image")
    go.set()
    assert ask(1)[0].result(10) is None
    (tmp_path / "field.tif").write_bytes(sound)
    assert ask(1)[0].result(10)["stats"]["mean"] == 0.25


@pytest.mark.parametrize(
    "score,share,source,cloud,allowed",
    [
        (0.10, 1.0, "sentinel2_l2a", 0.0, False),
        (0.55, 0.60, "sentinel2_l2a", 0.0, True),
        (0.95, 0.59, "sentinel2_l2a", 0.0, False),
        (0.95, 0.80, "drone_orthomosaic", 0.0, False),
        (0.95, 0.80, "drone_orthomosaic", False, False),
        (0.95, 0.80, " DRONE-Orthomosaic ", 0.0, False),
        (0.95, 0.80, "sentinel2_l2a", False, False),
    ],
)
def test_same_image_same_quality_gate(layer, tmp_path, score, share, source, cloud, allowed):
    from raster_indices_evidence import assess_layer

    _write(tmp_path / "field.tif", [0.4] * 4)
    layer.update(
        quality_score=score,
        field_coverage={"valid_pixel_ratio": share},
        source_format=source,
        cloud_pct=cloud,
    )
    grid = _read(layer)
    assert grid["indicator_product"]["quality_score"] == score
    assert assess_layer(layer)["sufficient"] is allowed
    point = field_series.validated_ndvi_point(grid, "one", DAY)
    assert bool(point) is allowed
    if point:
        assert point["geometry_revision"] == layer["geometry_revision"]


def test_low_confidence_without_quality_is_withheld_by_all_readers(layer, tmp_path):
    from raster_indices_evidence import assess_layer

    _write(tmp_path / "field.tif", [0.4] * 4)
    layer.update(
        quality_score=None, confidence=0.1, field_coverage={"valid_pixel_ratio": 1.0}, cloud_pct=0.0
    )
    grid = _read(layer)
    assert grid["indicator_product"]["quality_score"] == 0.1
    assert assess_layer(layer)["reasons"] == ["quality_score_below_minimum"]
    assert field_series.validated_ndvi_point(grid, "one", DAY) is None


@pytest.mark.parametrize(
    "change",
    [
        {"quality_score": bad, "confidence": 0.9}
        for bad in (True, False, "0.1", float("nan"), float("inf"), 1.01, 10**400)
    ]
    + [{"confidence": bad} for bad in (True, "false", float("nan"), 1.01)]
    + [{"provenance": {"provider": "drone"}}, {"valid_pixel_ratio": 10**400}]
    + [{"quality_gate_passed": flag} for flag in (False, "false", 1, None)]
    + [{alias: " DRONE-Orthomosaic "} for alias in ("provider", "satellite", "source")],
)
def test_malformed_evidence_cannot_be_promoted(layer, change):
    from raster_indicator_product import eligible_observation_product, from_grid_response
    from raster_indices_evidence import assess_layer

    layer.update(change, real_data=True)
    assert not assess_layer(layer)["sufficient"]
    assert not from_grid_response(layer)["quality_gate_passed"]
    assert not ndvi_batch.measured(layer, "ndvi", DAY, {})["indicator_product"][
        "quality_gate_passed"
    ]
    legacy = {**layer, "indicator_product": {"quality_gate_passed": True}}
    assert eligible_observation_product(legacy) is None


@pytest.mark.parametrize("flag", ["false", 1, "true", False])
def test_non_boolean_or_false_reality_never_claims_real_pixels(layer, flag):
    from raster_indicator_product import from_grid_response
    from raster_indices_evidence import assess_layer

    layer.update(real_data=flag)
    assert not assess_layer(layer)["sufficient"]
    for product in (
        from_grid_response(layer),
        ndvi_batch.measured(layer, "ndvi", DAY, {})["indicator_product"],
    ):
        assert product["estimated"] and not product["real_data"]
        assert not product["quality_gate_passed"]


@pytest.mark.parametrize("confidence", ["NaN", "1e309", "false", "unknown", "1.01", "0.10", "0.75"])
def test_stored_confidence_text_is_validated_before_batch_use(layer, confidence):
    import asyncio
    import json
    from datetime import date
    from unittest.mock import AsyncMock

    conn = AsyncMock()
    conn.fetch.return_value = [
        dict(
            layer,
            fid="one",
            owned=True,
            acquisition_date=date.fromisoformat(DAY),
            cog_uri=layer["cog_url"],
            field_coverage=json.dumps(layer["field_coverage"]),
            confidence=confidence,
        )
    ]
    row = asyncio.run(ndvi_batch.candidates(conn, ["one"], TENANT))["one"][0]
    grid = ndvi_batch.measured(row, "ndvi", DAY, {})
    assert grid["indicator_product"]["quality_gate_passed"] is (confidence == "0.75")
    json.dumps(grid, allow_nan=False)
