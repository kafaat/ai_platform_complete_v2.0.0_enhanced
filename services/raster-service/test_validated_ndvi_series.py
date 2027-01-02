"""Verify QA is applied before selection and aggregation, not after latest=1."""

from datetime import UTC, datetime, timedelta

import field_series
import numpy as np
import pytest
import raster_field_runtime
import rasterio
from fastapi import HTTPException
from raster_indicator_product import from_grid_response
from raster_validated_product import ProvenanceRecord
from rasterio.transform import from_origin
from routers import fields

TENANT = "00000000-0000-0000-0000-000000000001"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "gate",
        "missing_pixels",
        "scene",
        "mean",
        "coverage",
        "identity",
        "cloud",
        "degraded",
        "synthetic",
        "other_ratio",
    ],
)
async def test_validation_can_continue_to_older_observation(monkeypatch, failure):
    seen = []

    async def allow(field):
        assert field == "f"

    async def grid(field, index, day, size, *, required):
        assert required
        seen.append(day)
        row = dict(
            field_id=field,
            index=index,
            date=day,
            real_data=True,
            stats={"mean": 0.0},
            valid_pixel_ratio=0.8,
            coverage_ratio=1.0,
            field_coverage={"valid_pixel_ratio": 1.0},
            cloud_pct=0.0,
        )
        scene = "S2_" + day
        if day == "2026-01-03":
            if failure == "gate":
                row["quality_gate_passed"] = False
            elif failure == "missing_pixels":
                del row["valid_pixel_ratio"]
            elif failure == "scene":
                scene = None
            elif failure == "mean":
                row["stats"]["mean"] = 17
            elif failure == "coverage":
                row["coverage_ratio"] = 0
            elif failure == "cloud":
                row["cloud_pct"] = 101
            else:
                row["field_id"] = "other"
        if day == "2026-01-02":
            row["date"] = "2026-01-03T01:00:00+03:00"
        row["indicator_product"] = from_grid_response(
            row, provenance=ProvenanceRecord(scene_id=scene)
        )
        if day == "2026-01-03" and failure == "other_ratio":
            row["valid_pixel_ratio"] = 0.9  # not the share the product was measured on
        elif day == "2026-01-03" and failure in ("degraded", "synthetic"):
            row[failure] = True
        return row

    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(fields, "_real_field_grid", grid)

    async def get(dates, **kw):
        return await fields.field_timeseries(
            "f", index="ndvi", dates=dates, grid=16, validated_ndvi=True, **kw
        )

    days = "2026-01-01,2026-01-02,2026-01-03"
    latest = await get(days, latest=1)
    assert seen == ["2026-01-03", "2026-01-02"]
    (point,) = latest["points"]
    assert point["datetime"] == "2026-01-02" and point["mean"] == 0
    assert point["quality_gate_passed"] is True
    series = await get(days)
    assert [p["datetime"] for p in series["points"]] == ["2026-01-01", "2026-01-02"]
    failed = await get("2026-01-03")
    assert failed["points"] == [] and failed["available"] is False
    assert failed["reason"] == "NO_VALIDATED_NDVI_ASSET"


@pytest.mark.asyncio
async def test_validation_only_for_ndvi(monkeypatch):
    async def allow(field):
        pass

    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    with pytest.raises(HTTPException) as e:
        await fields.field_timeseries(
            "f", index="ndmi", dates="2026-01-03", grid=16, validated_ndvi=True
        )
    assert e.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [None, "valid_pixel_ratio", "scene_id"])
async def test_a_stored_image_without_its_measurements_is_not_validated(
    monkeypatch, tmp_path, missing
):
    """A real file through the real reader. The archive still shows it; the validated series, which
    a decision may use, needs the share of valid pixels and the scene it was measured on."""
    path = tmp_path / "ndvi.tif"
    values = np.full((16, 16), 0.4, dtype="float32")
    values[:4] = np.nan
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=1,
        dtype="float32",
        crs="EPSG:32638",
        transform=from_origin(500000, 1660000, 10, 10),
        nodata=np.nan,
    ) as target:
        target.write(values, 1)
    layer = {
        "cog_url": f"file://{path}",
        "acquisition_date": "2026-12-01",
        "index": "ndvi",
        "field_id": "f",
        "tenant_id": TENANT,
        "asset_status": "ready",
        "geometry_revision": 1,
        "scene_id": "S2A_x",
        "valid_pixel_ratio": 0.75,
        "cloud_pct": 0.0,
        "field_coverage": {"valid_pixel_ratio": 1.0},
    }
    if missing:
        layer[missing] = None

    async def allow(field):
        pass

    async def resolve(*args, **kwargs):
        return dict(layer)

    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(raster_field_runtime, "_resolve_field_layer", resolve)

    async def points(validated):
        answer = await fields.field_timeseries(
            "f", index="ndvi", dates="2026-12-01", grid=16, validated_ndvi=validated
        )
        return [(p["mean"], p["valid_pixel_ratio"], p["scene_id"]) for p in answer["points"]]

    stored = (0.4, layer["valid_pixel_ratio"], layer["scene_id"])
    assert await points(False) == [stored]
    assert await points(True) == ([] if missing else [stored])
    # The same file under a clouded scene: a mask that was asked for is not a mask that was applied.
    layer.update(cloud_pct=100.0, qa_mask_version="sentinel2_scl/1", cloud_mask_applied=False)
    assert await points(False) == [stored]
    assert await points(True) == []
    layer["cloud_mask_applied"] = True
    assert await points(True) == ([] if missing else [stored])
    # Shown, and not approved: under 60 % of the field's own pixels.
    layer["field_coverage"] = {"valid_pixel_ratio": 0.59}
    assert await points(False) == [stored]
    assert await points(True) == []


@pytest.mark.parametrize(
    "cloud, mask, stands",
    [
        (100.0, None, False),
        (0.1, None, False),
        (40, "noop_unavailable/1", False),
        (40, "provider_precomputed_expected/1", False),
        # Its share leaves out cirrus, so neither 0 nor "not reported" is a clear sky.
        (40, "landsat_qa_pixel/1", False),
        (0.0, "landsat_qa_pixel/1", False),
        (None, "landsat_qa_pixel/1", False),
        (40, "landsat_qa_pixel/2", True),
        (40, "landsat_qa_pixel/3", True),
        (40, "", False),
        # The share may be that of the whole scene: a masked field can be clear under it.
        (100.0, "sentinel2_scl/1", True),
        (100, "cdse-native-scl-datamask/3", True),
        (100, "cdse-native-scl-datamask/2", True),  # made before this service's present revision
        (100, "sentinel2_scl/2", True),
        # Reported as clear. An unreported share is not, unless a mask was applied.
        (0.0, None, True),
        (None, None, False),
        (None, "sentinel2_scl/2", True),
    ],
)
def test_reported_cloud_needs_a_mask_that_says_where_it_is(cloud, mask, stands):
    row = dict(
        field_id="f",
        index="ndvi",
        date="2026-01-03",
        real_data=True,
        stats={"mean": 0.4},
        valid_pixel_ratio=0.8,
        cloud_pct=cloud,
        field_coverage={"valid_pixel_ratio": 1.0},
    )
    row["indicator_product"] = from_grid_response(
        row, provenance=ProvenanceRecord(scene_id="S2", qa_mask_version=mask)
    )
    assert row["indicator_product"]["quality_gate_passed"] is stands
    point = field_series.validated_ndvi_point(row, "f", "2026-01-03")
    assert (point is not None) is stands
    # An envelope written before the flag knew of cloud still says "passed".
    old = {**row, "indicator_product": {**row["indicator_product"], "quality_gate_passed": True}}
    assert (field_series.validated_ndvi_point(old, "f", "2026-01-03") is not None) is stands
    if point:
        assert (point["cloud_pct"], point["qa_mask_version"]) == (cloud, mask)


def test_every_mask_this_service_applies_is_a_known_one():
    """A new revision that is left out of the list would refuse every masked image."""
    import cdse_native_product
    import landsat_st
    import raster_cloud_mask_strategies as masks

    made = {
        masks.qa_mask_version("sentinel2_scl", sources=["SCL"]),
        masks.qa_mask_version("sentinel2_scl", sources=["SCL", "CLP"]),
        masks.qa_mask_version("landsat_qa_pixel"),
        cdse_native_product.MASK_VERSION,
        landsat_st.QA_VERSION,
    }
    assert made <= masks.CLOUD_MASKS


@pytest.mark.asyncio
async def test_a_store_that_does_not_answer_is_not_a_field_without_imagery(monkeypatch):
    """A real refused connection: the caller must retry, not order a backfill."""
    import db_persist
    import raster_security_context

    async def allow(*args, **kw):
        pass

    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    monkeypatch.setattr(raster_security_context, "require_field_tenant", allow)
    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    for proven in (True, False):
        with pytest.raises(HTTPException) as e:
            await fields.field_timeseries(
                "f", index="ndvi", dates="", grid=16, validated_ndvi=proven
            )
        assert (e.value.status_code, e.value.detail) == (503, "raster_lookup_failed")
    # Nor may a day whose own lookup failed be skipped: the one before it would pass for current.
    with pytest.raises(HTTPException) as e:
        await fields.field_timeseries(
            "f", index="ndvi", dates="2026-12-01,2026-12-20", grid=16, latest=1, validated_ndvi=True
        )
    assert (e.value.status_code, e.value.detail) == (503, "raster_lookup_failed")
    with pytest.raises(HTTPException) as e:
        await fields.field_timeseries("f", index="ndvi", dates="2026-12-01", grid=16)
    assert (e.value.status_code, e.value.detail) == (503, "raster_lookup_failed")


@pytest.mark.asyncio
async def test_a_batch_whose_predecessor_lookup_fails_is_not_an_older_day(monkeypatch, tmp_path):
    """The newest signed image is gone and the store no longer answers what preceded it."""
    import db_persist
    import field_series
    import ndvi_batch
    import ndvi_revision

    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    layer = {
        "tenant_id": "t",
        "field_id": "f",
        "index": "ndvi",
        "algorithm_version": ndvi_revision.SIGNED_NATIVE,
        "signed_ndvi_verified": True,
        "acquisition_date": "2026-12-20",
        "cog_url": (tmp_path / "gone.tif").as_uri(),
    }

    async def candidates(ids, tenant):
        return {"f": [layer]}

    monkeypatch.setattr(ndvi_batch, "select_candidates", candidates)
    with pytest.raises(HTTPException) as e:
        await ndvi_batch.observe(
            ["f"], "t", raster_field_runtime.read_resolved_grid, field_series.validated_ndvi_point
        )
    assert (e.value.status_code, e.value.detail) == (503, "raster_lookup_failed")


@pytest.mark.asyncio
async def test_a_failed_lookup_is_told_only_to_who_asked(monkeypatch):
    """Maps and archives go on without the store; whoever must know is told at every lookup."""
    import db_persist
    import layer_lookup
    import ndvi_revision

    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")

    async def restore(date="2026-12-20", **asked):
        return await layer_lookup.rehydrate_field_layer_from_db(
            "f",
            "ndvi",
            date,
            layers={},
            field_layers={},
            tenant_getter=lambda: "t",
            logger=raster_field_runtime.logger,
            object_store_module=raster_field_runtime.object_store,
            **asked,
        )

    assert await db_persist.fetch_latest_asset("f", "ndvi", tenant_id="t") is None
    assert await restore() is None
    with pytest.raises(ConnectionError):
        await restore(required=True)

    # The store names an image whose file is gone, then stops answering what preceded it.
    fetch, asked = db_persist.fetch_latest_asset, []

    async def once(*args, **kw):
        asked.append(kw)
        if len(asked) % 2 == 0:
            return await fetch(*args, **kw)
        return {
            "cog_url": "file:///nowhere/gone.tif",
            "acquisition_date": "2026-12-20",
            "algorithm_version": ndvi_revision.SIGNED_NATIVE,
        }

    monkeypatch.setattr(db_persist, "fetch_latest_asset", once)
    unread = await restore()
    assert (unread["cog_url"], unread["image_unreadable"]) == ("file:///nowhere/gone.tif", True)
    assert [bool(kw.get("unreadable_signed_uri")) for kw in asked] == [False, True]
    # Whoever must know gets the image named, for the reader to say that it is gone.
    assert (await restore(required=True))["cog_url"] == "file:///nowhere/gone.tif"

    async def refuses(*args, **kw):
        raise ConnectionError("the object store")

    monkeypatch.setattr(db_persist, "fetch_latest_asset", refuses)
    assert await restore() is None


@pytest.mark.asyncio
async def test_a_single_series_whose_predecessor_lookup_fails_is_not_an_older_day(
    monkeypatch, tmp_path
):
    """The newest signed image cannot be read, and the store no longer answers what preceded it."""
    import db_persist
    import layer_lookup
    import ndvi_revision

    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    restore = layer_lookup.rehydrate_field_layer_from_db
    layer = {
        "field_id": "f",
        "index": "ndvi",
        "algorithm_version": ndvi_revision.SIGNED_NATIVE,
        "signed_ndvi_verified": True,
        "acquisition_date": "2026-12-20",
        "cog_url": (tmp_path / "gone.tif").as_uri(),
    }

    async def newest(*args, **kw):
        return await restore(*args, **kw) if kw.get("unreadable_signed_uri") else layer

    monkeypatch.setattr(layer_lookup, "rehydrate_field_layer_from_db", newest)
    with pytest.raises(HTTPException) as failed:
        await raster_field_runtime._real_field_grid("f", "ndvi", "2026-12-20", 16, required=True)
    assert (failed.value.status_code, failed.value.detail) == (503, "raster_lookup_failed")


@pytest.mark.asyncio
async def test_a_fault_of_the_program_is_not_told_as_a_failed_lookup(monkeypatch):
    import field_series
    import ndvi_batch

    async def candidates(ids, tenant):
        return {"f": [{"acquisition_date": "2026-12-20"}]}

    async def broken(*args, **kw):
        raise TypeError("a fault of the program")

    monkeypatch.setattr(ndvi_batch, "select_candidates", candidates)
    with pytest.raises(ExceptionGroup) as e:
        await ndvi_batch.observe(["f"], "t", broken, field_series.validated_ndvi_point)
    assert e.value.subgroup(TypeError)


async def test_days_left_out_or_a_store_that_fails_prove_no_absence(monkeypatch):
    import db_persist
    import field_series
    from raster_http_policy import discovered_window

    async def none(*_args, **_window):
        return False

    async def fails(*_args, **_window):
        raise ConnectionError("raster_lookup_failed")

    async def proved(window, unpublished=none):
        monkeypatch.setattr(db_persist, "has_unpublished_asset", unpublished)
        return await field_series.is_absent("f1", "ndvi", window, "", "")

    _, whole = discovered_window(["2026-12-20"])
    assert await proved(whole) is True
    assert await proved({**whole, "truncated": True}) is False
    assert await proved(None) is False  # days the caller named, not the store
    with pytest.raises(HTTPException) as refused:
        await proved(whole, fails)
    assert (refused.value.status_code, refused.value.detail) == (503, "raster_lookup_failed")


@pytest.mark.asyncio
async def test_a_past_slice_refuses_its_newest_unreadable_day(monkeypatch):
    """A historical query must not silently return the prior observation as the latest."""
    import db_persist
    import layer_lookup
    import raster_security_context

    broken = {"2026-10-03"}

    async def allow(_, **kw):
        return None

    async def dates(*a, **kw):
        return ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-20"]

    async def grid(field_id, index, day, size, **kw):
        if day in broken:
            raise layer_lookup.CogReadFailure("RasterioIOError")
        row = {
            "field_id": field_id,
            "index": "ndvi",
            "date": day,
            "real_data": True,
            "stats": {"min": 0.4, "mean": 0.5, "max": 0.6},
            "valid_pixel_ratio": 1.0,
            "field_coverage": {"valid_pixel_ratio": 1.0},
            "cloud_pct": 0.0,
        }
        row["indicator_product"] = from_grid_response(
            row, provenance=ProvenanceRecord(scene_id="S2")
        )
        return row

    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(fields, "_real_field_grid", grid)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(db_persist, "list_asset_dates", dates)
    monkeypatch.setattr(raster_security_context, "current_tenant", lambda: TENANT, raising=False)

    async def get(**kw):
        ask = {"dates": "", "index": "ndvi", "grid": 16, "validated_ndvi": True} | kw
        return await fields.field_timeseries("f", **ask)

    slices = (
        {"before": "2026-10-10"},
        {"before": "2026-10-10", "latest": 1},
    )
    for asked in slices:
        with pytest.raises(HTTPException) as failed:
            await get(**asked)
        assert (failed.value.status_code, failed.value.detail) == (503, "raster_image_unreadable")
    # Nothing readable at all is an unreadable answer, never "no imagery".
    for asked in ({"dates": "2026-10-03"}, {"before": "2026-10-04", "since": "2026-10-03"}):
        with pytest.raises(HTTPException) as failed:
            await get(**asked)
        assert (failed.value.status_code, failed.value.detail) == (503, "raster_image_unreadable")
    # What stands for the present is still refused, with a window or without one.
    broken.add("2026-10-20")
    tomorrow = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
    # The last recorded value is asked for as "before tomorrow, latest one".
    current = ({}, {"latest": 1}, {"since": "2026-10-02"}, {"before": tomorrow, "latest": 1})
    for asked in current:
        with pytest.raises(HTTPException) as failed:
            await get(**asked)
        assert failed.value.status_code == 503


@pytest.fixture
def series(tmp_path, monkeypatch):
    """The route itself, its own query parser and real files: one image a day, "bad" ones damaged.

    Yesterday's is the newest; the days are counted back from today.
    """
    import db_persist
    import raster_security_context
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    async def owned(_, **kw):
        return None

    app = FastAPI()
    app.include_router(fields.router)
    monkeypatch.setattr(fields, "_require_field_tenant", owned)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    monkeypatch.setattr(raster_field_runtime, "_layers", layers := {})
    monkeypatch.setattr(fields, "_layers", layers)
    monkeypatch.setattr(raster_field_runtime, "_field_layers", held := {"f": []})
    monkeypatch.setattr(fields, "_field_layers", held)

    today = datetime.now(UTC).date()

    def day(back):
        return (today - timedelta(days=back)).isoformat()

    def image(back, value):
        path = tmp_path / f"{back}.tif"
        if value == "bad":
            path.write_bytes(b"II*\0 not an image")
        else:
            with rasterio.open(
                path,
                "w",
                driver="GTiff",
                width=4,
                height=4,
                count=1,
                dtype="float32",
                nodata=-9999,
                crs="EPSG:32638",
                transform=from_origin(417000, 1551000, 10, 10),
            ) as out:
                out.write(np.full((1, 4, 4), value, "float32"))
        layers[path.name] = {
            "field_id": "f",
            "tenant_id": TENANT,
            "index": "ndvi",
            "scene_id": f"S2-{back}",
            "acquisition_date": day(back),
            "asset_status": "ready",
            "algorithm_version": "v",
            "cog_url": path.as_uri(),
            "valid_pixel_ratio": 1.0,
            "field_coverage": {"valid_pixel_ratio": 1.0},
            "cloud_pct": 0.0,
        }
        held["f"].append(path.name)

    def get(**query):
        token = raster_security_context.REQ_TENANT.set(TENANT)
        try:
            with TestClient(app) as client:
                return client.get(
                    "/v1/fields/f/timeseries", params={"validated_ndvi": True, **query}
                )
        finally:
            raster_security_context.REQ_TENANT.reset(token)

    return image, get, day


@pytest.mark.parametrize("latest", [None, 1])
def test_a_bound_of_the_discovery_changes_nothing_for_named_dates(series, latest):
    """``before`` once turned a refusal into an older day presented as the current one."""
    image, get, day = series
    image(5, 0.5)
    image(1, "bad")
    named = {"dates": f"{day(5)},{day(1)}"} | ({"latest": latest} if latest else {})
    plain = get(**named)
    assert plain.status_code == 503 and "unreadable" in plain.text
    for before in (day(3), day(0), "0"):
        answer = get(**named, before=before)
        assert (answer.status_code, answer.json()) == (503, plain.json()), before


def test_past_and_present_both_refuse_the_newest_unreadable_image(series):
    image, get, day = series
    image(9, 0.5)
    image(5, "bad")
    image(1, 0.7)
    for dates in ("", ",", " , "):
        past = get(dates=dates, before=day(3))
        assert past.status_code == 503 and "unreadable" in past.text
        assert get(dates=dates, before=day(5)).json()["points"][0]["mean"] == 0.5
        assert get(dates=dates, before="not a day").status_code == 422
    image(0, "bad")
    for dates in ("", ",", " , "):
        assert get(dates=dates).status_code == 503, "the present"


def test_neither_today_nor_tomorrow_as_a_bound_hides_a_failed_read(series):
    image, get, day = series
    image(5, 0.5)
    image(1, "bad")
    yesterday = get(before=day(0))
    assert yesterday.status_code == 503 and "unreadable" in yesterday.text
    assert get(before=day(-1)).status_code == 503, "today is still open"


def test_dates_that_name_no_day_are_a_discovery_throughout(series):
    image, get, day = series
    image(1, -9999)
    whole = get().json()
    assert whole["reason"] == "NO_VALIDATED_NDVI_ASSET"
    assert get(dates=",").json() == whole
    assert "reason" not in get(dates=day(1)).json(), "a named day may simply have no image"


@pytest.mark.asyncio
async def test_confirmed_empty_echoes_the_store_lookup_without_archived_days(monkeypatch):
    import db_persist

    looked_up = []

    async def allow(*args, **kwargs):
        return None

    async def archived(*args, **kwargs):
        looked_up.append((kwargs["since"], kwargs["before"]))
        return set()

    async def unpublished(*args, **kwargs):
        looked_up.append((kwargs["since"], kwargs["before"]))
        return False

    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(field_series, "archived_days", archived)
    monkeypatch.setattr(db_persist, "has_unpublished_asset", unpublished)
    for start, end in [("2025-02-01", "2025-02-02"), ("2025-02-02", "2025-02-03")]:
        result = await fields.field_timeseries(
            "f",
            dates="",
            index="ndvi",
            grid=32,
            validated_ndvi=True,
            latest=1,
            since=start,
            before=end,
        )
        assert result["points"] == [] and result["absence_confirmed"] is True
        assert result["window"]["from"] is result["window"]["to"] is None
        assert result["query_window"] == {"since": start, "before": end}
        assert looked_up == [(start, end), (start, end)]
        looked_up.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conflict", ["grid", "product", "acquisition_datetime", "capture_datetime", "invalid"]
)
async def test_foreign_grid_cannot_prove_absence_of_a_discovered_day(conflict):
    day = "2025-02-02"
    wrong = "2025-02-02T01:00:00+03:00"  # previous UTC day
    provenance = {}
    product = {"date": day, "provenance": provenance, "quality_gate_passed": False}
    row = {"date": day, "indicator_product": product}

    async def grid(*args, **kwargs):
        return row

    async def read():
        return await field_series.read_points("f", "ndvi", [day], 32, 1, grid, True, True)

    # Rejection on the right day is still a legitimate quality decision.
    row["date"] = "2025-02-03T01:00:00+03:00"
    assert await read() == ([], 1, {})
    if conflict == "grid":
        row["date"] = wrong
    elif conflict == "product":
        product["date"] = wrong
    elif conflict == "invalid":
        row["date"] = "2025-02-30"
    else:
        provenance[conflict] = wrong
    with pytest.raises(HTTPException) as failed:
        await read()
    assert (failed.value.status_code, failed.value.detail) == (503, "raster_image_unreadable")
