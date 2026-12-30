"""Public contract for missing evidence, lookup failures and measured observations."""

from datetime import UTC, datetime, timedelta

import db_persist
import field_series
import layer_lookup
import ndvi_batch
import pytest
import raster_field_runtime as runtime
import raster_read_pool
import raster_security_context as security
import raster_settings
import test_cache_qualification as files
from fastapi import HTTPException
from raster_indicator_product import from_grid_response
from raster_validated_product import ProvenanceRecord
from routers import fields, observation_feed

pytestmark = pytest.mark.unit
TENANT = "3b54dd2d-d4b2-45a9-ae38-11b58786b52b"
TODAY = datetime.now(UTC).date()


def observation(day):
    raw = dict(
        field_id="f",
        date=day,
        index="ndvi",
        real_data=True,
        valid_pixel_ratio=0.7,
        field_coverage={"valid_pixel_ratio": 1.0},
        cloud_pct=0.0,
        stats={"mean": 0.3},
        coverage_ratio=1.0,
    )
    raw["indicator_product"] = from_grid_response(raw, provenance=ProvenanceRecord(scene_id="S2"))
    return raw


@pytest.mark.parametrize("bad", ["future", "ratio", "degraded", "synthetic"])
def test_ndvi_point_requires_consistent_real_nonfuture_observation(bad):
    # Two days: TODAY is read when the file loads, and a run may pass midnight before this line.
    day = (TODAY + timedelta(days=2 * (bad == "future"))).isoformat()
    raw = observation(day)
    if bad == "ratio":
        raw["indicator_product"]["valid_pixel_ratio"] = 0.5
    elif bad != "future":
        raw[bad] = True
    assert field_series.validated_ndvi_point(raw, "f", day) is None


@pytest.fixture
def local(monkeypatch):
    async def allow(fid, **owner):
        assert fid == "f"

    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "service")
    monkeypatch.setenv("RASTER_NDVI_BATCH_READ", "1")
    scope = security.REQ_TENANT.set(TENANT)
    try:
        yield
    finally:
        security.REQ_TENANT.reset(scope)


def layer(**values):
    return (
        dict(
            field_id="f",
            tenant_id=TENANT,
            acquisition_date="2026-01-03",
            index="ndvi",
            scene_id="S2",
            cog_url="file:///f.tif",
            asset_status="ready",
            valid_pixel_ratio=0.75,
            field_coverage={"valid_pixel_ratio": 1.0},
            cloud_pct=0.0,
        )
        | values
    )


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [("2026-01-04T01:00:00+03:00", "2026-01-03"), ("2026-01-04T23:30:00-03:00", "2026-01-05")],
)
def test_timeseries_uses_the_same_utc_day_as_the_capture(timestamp, expected):
    grid = {"date": timestamp, "stats": {"mean": 0.0}}
    assert runtime._timeseries_point(grid, expected)["datetime"] == expected
    grid["date"] = "2026-01-04"
    grid["indicator_product"] = {"provenance": {"acquisition_datetime": timestamp}}
    assert runtime._timeseries_point(grid, expected)["datetime"] == expected
    grid["indicator_product"]["provenance"]["acquisition_datetime"] = "invalid"
    with pytest.raises(HTTPException) as exc:
        runtime._timeseries_point(grid, expected)
    assert exc.value.status_code == 424


@pytest.mark.asyncio
async def test_discovery_uses_utc_day_not_the_local_date(local, monkeypatch):
    async def render(field_id, index, day, size, **kwargs):
        return observation(day)

    monkeypatch.setitem(
        fields._layers, "shift", layer(acquisition_date="2026-01-04T01:00:00+03:00")
    )
    monkeypatch.setitem(fields._field_layers, "f", ["shift"])
    monkeypatch.setattr(fields, "_real_field_grid", render)
    resp = await fields.field_timeseries("f", index="ndvi", dates="", grid=16, validated_ndvi=True)
    assert [row["datetime"] for row in resp["points"]] == ["2026-01-03"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dates", ["", "2026-01-03"])
async def test_busy_pool_is_not_an_empty_archive(local, monkeypatch, dates):
    async def owner(fid):
        return TENANT

    async def busy(*args):
        return None

    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test")
    monkeypatch.setattr(db_persist, "field_owner_tenant", owner)
    monkeypatch.setattr(raster_read_pool, "connect", busy)
    with pytest.raises(HTTPException) as exc:
        await fields.field_timeseries("f", index="ndvi", dates=dates, grid=16, validated_ndvi=True)
    assert exc.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_corrupt_file_never_claims_no_imagery(local, monkeypatch, tmp_path, batch):
    bad = tmp_path / "corrupt.tif"
    bad.write_bytes(b"not a tiff")
    good = tmp_path / "older.tif"  # Readable, but older than the image nobody can read.
    files._write(good, 0.25)
    src = layer(cog_url=bad.as_uri(), acquisition_date=TODAY.isoformat())
    monkeypatch.setitem(fields._layers, "bad", src)
    monkeypatch.setitem(fields._field_layers, "f", ["bad"])

    async def lookup(ids, tenant):
        older = layer(cog_url=good.as_uri(), acquisition_date="2026-01-01")
        return {"f": [src, older], "g": [{**older, "field_id": "g"}], "h": []}

    monkeypatch.setattr(ndvi_batch, "select_candidates", lookup)
    if batch:  # One bad file is told of its own field; the others keep their answers.
        asked = ndvi_batch.CurrentFields(field_ids=["f", "g", "h"])
        answer = await observation_feed.current_ndvi_batch(asked, "service")
        f, g, h = answer["observations"]
        assert f == {"field_id": "f", "point": None, "reason": "raster_image_unreadable"}
        assert set(g) == {"field_id", "point"} and g["point"]["mean"] == 0.25
        assert h == {"field_id": "h", "point": None}
        return
    with pytest.raises(HTTPException) as ordinary:
        await fields.field_timeseries("f", index="ndvi", dates="", grid=16)
    assert (ordinary.value.status_code, ordinary.value.detail) == (503, "raster_image_unreadable")
    with pytest.raises(HTTPException) as exc:
        await fields.field_timeseries("f", index="ndvi", dates="", grid=16, validated_ndvi=True)
    assert (exc.value.status_code, exc.value.detail) == (503, "raster_image_unreadable")


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["none", "gone"])
async def test_unreadable_signed_image_and_predecessor_are_named(monkeypatch, tmp_path, prior):
    """Whoever must know is told; a map only gets nothing to draw."""
    signed = layer(cog_url=(tmp_path / "gone.tif").as_uri(), signed_ndvi_verified=True)

    async def earlier(*args, **kw):
        assert kw["unreadable_signed_uri"] == signed["cog_url"]
        return layer(cog_url=(tmp_path / "gone too.tif").as_uri()) if prior == "gone" else None

    monkeypatch.setattr(layer_lookup, "rehydrate_field_layer_from_db", earlier)
    ask = (signed, "f", "ndvi", "2026-01-03", 16, runtime._grid_from_cog)
    with pytest.raises(layer_lookup.CogReadFailure):
        await runtime.read_resolved_grid(*ask, required=True)
    assert (await runtime.read_resolved_grid(*ask))[1] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("prior", ["nodata", "no scene", "no ratio", "good"])
async def test_a_predecessor_does_not_hide_the_unreadable_successor(
    local, monkeypatch, tmp_path, prior, batch
):
    today = TODAY.isoformat()
    paths = {name: tmp_path / f"{name}.tif" for name in ("signed", "prior", "older")}
    paths["signed"].write_bytes(b"not a tiff")
    files._write(paths["prior"], float("nan") if prior == "nodata" else 0.4)
    files._write(paths["older"], 0.25)
    signed = layer(
        cog_url=paths["signed"].as_uri(), acquisition_date=today, signed_ndvi_verified=True
    )
    earlier = layer(cog_url=paths["prior"].as_uri(), acquisition_date=today)
    if prior.startswith("no "):
        earlier[{"no scene": "scene_id", "no ratio": "valid_pixel_ratio"}[prior]] = None
    older = layer(cog_url=paths["older"].as_uri(), acquisition_date="2026-01-01")

    async def predecessor(*args, unreadable_signed_uri=None, **kw):
        return earlier if unreadable_signed_uri else signed

    async def lookup(ids, tenant):
        return {"f": [signed, older]}

    monkeypatch.setattr(layer_lookup, "rehydrate_field_layer_from_db", predecessor)
    monkeypatch.setattr(ndvi_batch, "select_candidates", lookup)
    monkeypatch.setitem(fields._layers, "signed", signed)
    monkeypatch.setitem(fields._layers, "older", older)
    monkeypatch.setitem(fields._field_layers, "f", ["signed", "older"])
    if batch:
        asked = ndvi_batch.CurrentFields(field_ids=["f"])
        (row,) = (await observation_feed.current_ndvi_batch(asked, "service"))["observations"]
        assert row == {"field_id": "f", "point": None, "reason": "raster_image_unreadable"}
        return
    ask = dict(index="ndvi", dates="", grid=16, latest=1, validated_ndvi=True)
    with pytest.raises(HTTPException) as exc:
        await fields.field_timeseries("f", **ask)
    assert (exc.value.status_code, exc.value.detail) == (503, "raster_image_unreadable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trouble", [TimeoutError("slow"), RuntimeError("closed"), TypeError("row"), ConnectionError()]
)
async def test_whatever_stops_a_required_lookup_is_not_an_absent_image(monkeypatch, trouble):
    async def fails(*args, **kw):
        raise trouble

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fails)
    ask = dict(
        layers={},
        field_layers={},
        tenant_getter=lambda: TENANT,
        logger=None,
        object_store_module=runtime.object_store,
    )
    lookup = layer_lookup.rehydrate_field_layer_from_db
    with pytest.raises(ConnectionError):
        await lookup("f", "ndvi", "latest", required=True, **ask)
    assert await lookup("f", "ndvi", "latest", **ask) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("latest", [None, 2])
@pytest.mark.parametrize("dates", ["", "2026-01-03,2026-01-01,2026-01-02"])
async def test_an_old_unreadable_image_is_a_named_gap_in_the_series(
    local, monkeypatch, caplog, latest, dates
):
    broken, refused = {"2026-01-02"}, set()

    async def render(field_id, index, day, size, **kwargs):
        if day in broken:
            raise layer_lookup.CogReadFailure("corrupt")
        return observation(day) | ({"degraded": True} if day in refused else {})

    days = ["2026-01-01", "2026-01-02", "2026-01-03"]
    for day in days:
        monkeypatch.setitem(fields._layers, day, layer(acquisition_date=day))
    monkeypatch.setitem(fields._field_layers, "f", days)
    monkeypatch.setattr(fields, "_real_field_grid", render)
    ask = dict(index="ndvi", dates=dates, grid=16, latest=latest, validated_ndvi=True)
    series = await fields.field_timeseries("f", **ask)
    assert [p["datetime"] for p in series["points"]] == ["2026-01-01", "2026-01-03"]
    assert series["unreadable_dates"] == ["2026-01-02"]
    assert "image of f on 2026-01-02 cannot be read" in caplog.text
    if latest is None:
        broken.add("2026-01-01")
        series = await fields.field_timeseries("f", **ask)
        assert series["unreadable_dates"] == ["2026-01-01", "2026-01-02"]  # oldest first
        assert [p["datetime"] for p in series["points"]] == ["2026-01-03"]
    broken.clear()
    assert "unreadable_dates" not in await fields.field_timeseries("f", **ask)
    # A newer day that was read and refused is no point: it does not stand for the unreadable one.
    broken.add("2026-01-02")
    refused.add("2026-01-03")
    with pytest.raises(HTTPException) as exc:
        await fields.field_timeseries("f", **ask)
    assert (exc.value.status_code, exc.value.detail) == (503, "raster_image_unreadable")
    broken.clear()
    refused.clear()
    broken.add("2026-01-03")  # The newest one: nothing older may answer for it.
    with pytest.raises(HTTPException) as exc:
        await fields.field_timeseries("f", **ask)
    assert (exc.value.status_code, exc.value.detail) == (503, "raster_image_unreadable")


@pytest.mark.asyncio
async def test_archived_day_without_a_measurement_is_not_a_field_without_images(local, monkeypatch):
    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setitem(fields._layers, "blank", layer())
    monkeypatch.setitem(fields._field_layers, "f", ["blank"])
    monkeypatch.setattr(fields, "_real_field_grid", nothing)
    ask = dict(index="ndvi", grid=16, validated_ndvi=True)
    found = await fields.field_timeseries("f", dates="", **ask)
    assert found["reason"] == "NO_VALIDATED_NDVI_ASSET"
    # A day the caller named may never have been imaged.
    assert "reason" not in await fields.field_timeseries("f", dates="2026-01-03", **ask)


@pytest.mark.asyncio
async def test_a_validated_series_asks_the_store_for_the_owner_and_the_days(local, monkeypatch):
    asked = []

    async def allow(fid, *, owner_lookup=None):
        asked.append(owner_lookup)

    async def days(fid, index, *, tenant_id, required, since, before):
        asked.append((tenant_id, required))
        return ["2026-01-02"]

    async def render(field_id, index, day, size, **kwargs):
        return observation(day)

    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test")
    monkeypatch.setattr(db_persist, "list_asset_dates", days)
    monkeypatch.setattr(fields, "_real_field_grid", render)
    strangers = layer(acquisition_date="2026-01-05", tenant_id="other")
    monkeypatch.setitem(fields._layers, "mine", layer())
    monkeypatch.setitem(fields._layers, "strangers", strangers)
    monkeypatch.setitem(fields._field_layers, "f", ["mine", "strangers", "evicted"])
    ask = dict(index="ndvi", dates="", grid=16)
    proven = await fields.field_timeseries("f", validated_ndvi=True, **ask)
    archive = await fields.field_timeseries("f", **ask)
    assert [p["datetime"] for p in proven["points"]] == ["2026-01-02"]
    assert [p["datetime"][:10] for p in archive["points"]] == ["2026-01-02"]
    assert asked == [db_persist.field_owner_tenant, (TENANT, True), None, (TENANT, True)]


@pytest.mark.parametrize("bad", [-50, 180, True])
def test_bad_cloud_measurement_never_outranks_known_cover(bad):
    good = layer(cloud_pct=2)
    result = layer_lookup.find_field_layer(
        {"bad": layer(cloud_pct=bad), "good": good},
        {"f": ["bad", "good"]},
        "f",
        "ndvi",
        "latest",
        tenant_id=TENANT,
    )
    assert result is good
    assert layer_lookup._cloud_rank(bad) == layer_lookup._cloud_rank(None)
    assert (
        layer_lookup._cloud_rank(2) > layer_lookup._cloud_rank(100) > layer_lookup._cloud_rank(None)
    )


@pytest.mark.asyncio
async def test_a_real_refused_connection_is_said_by_both_series(local, monkeypatch):
    import socket

    async def allow(*args, **kwargs):
        return None

    monkeypatch.setattr(security, "require_field_tenant", allow)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        monkeypatch.setattr(
            db_persist, "DATABASE_URL", f"postgresql://nobody@127.0.0.1:{port}/none"
        )
        for proven in (True, False):
            with pytest.raises(HTTPException) as exc:
                await fields.field_timeseries(
                    "f", index="ndvi", dates="", grid=16, validated_ndvi=proven
                )
            assert (exc.value.status_code, exc.value.detail) == (503, "raster_lookup_failed")


@pytest.mark.parametrize("trouble", [ValueError("bad window"), IndexError("band"), OSError("read")])
def test_a_grid_that_cannot_be_decoded_is_told_to_who_asked(monkeypatch, tmp_path, trouble):
    path = tmp_path / "f.tif"
    files._write(path, 0.4)
    source = layer(cog_url=path.as_uri())

    def fails(*args, **kw):
        raise trouble

    monkeypatch.setattr("indicator_grid.source_pixel_stats", fails)
    read = layer_lookup.grid_from_cog
    assert read(source, "ndvi", "latest", 16, runtime.object_store) is None
    with pytest.raises(layer_lookup.CogReadFailure, match=type(trouble).__name__):
        read(source | {"_report_cog_io_failure": True}, "ndvi", "latest", 16, runtime.object_store)


@pytest.mark.asyncio
@pytest.mark.parametrize("common_mask", [False, True])
async def test_a_refused_image_is_shown_in_the_series_and_bends_no_trend(
    local, monkeypatch, tmp_path, common_mask
):
    """Three images: the newest has cloud that no mask took out."""
    values = {"2026-01-10": 0.4, "2026-02-10": 0.4, "2026-03-10": 0.05}
    for day, value in values.items():
        files._write(tmp_path / f"{day}.tif", value)
        seen = layer(
            acquisition_date=day,
            scene_id=day,
            cog_url=(tmp_path / f"{day}.tif").as_uri(),
            geometry_revision=1,
            cloud_pct=0.0 if value > 0.1 else 20.0,
        )
        monkeypatch.setitem(fields._layers, day, seen)
    monkeypatch.setitem(fields._field_layers, "f", list(values))
    series = await fields.field_timeseries(
        "f", index="ndvi", dates="", grid=16, common_mask=common_mask, min_common_coverage=0.5
    )
    assert [p["mean"] for p in series["points"]] == [pytest.approx(v) for v in values.values()]
    assert [p.get("quality_gate_passed") for p in series["points"]] == [None, None, False]
    assert series["points"][2]["quality_gate_reasons"] == ["cloud_not_accounted_for"]
    assert [row["mean"] for row in series["monthly_composite"]] == [pytest.approx(0.4)] * 2
    assert series["trend"]["direction"] == "stable"
    if common_mask:
        assert series["common_mask"]["scenes"][2]["reason"] == "quality_gate_refused"
