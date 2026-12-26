"""The newest signed image of a day cannot be read; the version it replaced can.

That version may be looked at. No answer that stands for a measurement, and none that leads to a
decision, may be made of it.
"""

import asyncio
import functools
import sys
from datetime import UTC, datetime, timedelta

import db_persist
import ndvi_batch
import ndvi_revision
import pytest
import raster_field_runtime as runtime
import raster_indicator_product
import raster_security_context as security
import raster_settings
import test_cache_qualification as files
from fastapi import HTTPException
from raster_api_models import FieldChangeRequest, PrescriptionRequest
from routers import fields, observability, observation_feed

pytestmark = pytest.mark.unit
TENANT = "3b54dd2d-d4b2-45a9-ae38-11b58786b52b"
TODAY = datetime.now(UTC).date()
DAY, OLDER, OLDEST = ((TODAY - timedelta(days=n)).isoformat() for n in (3, 10, 20))
YESTERDAY = (TODAY - timedelta(days=1)).isoformat()
UNREADABLE = "raster_image_unreadable"


def spoil(path, how):
    path.write_bytes(b"II*\0 this was a GeoTIFF") if how == "corrupt" else path.unlink()


async def series(field, **ask):
    return await fields.field_timeseries(field, index="ndvi", grid=16, **{"dates": ""} | ask)


async def prescription(field, day):
    return await fields.field_prescription(field, PrescriptionRequest(date=day), "service")


async def change(field, day_a, day_b):
    request = FieldChangeRequest(date_a=day_a, date_b=day_b)
    return await fields.field_change(field, request, "service")


async def bundle(field):
    return await fields.field_indicator_observation_bundle(
        field, indices="ndvi", date="latest", grid=16, x_agent_token="service"
    )


async def means(field):
    return await observability.field_indices(
        field, date="latest", indices="ndvi", cloud_cover=None, x_agent_token="service"
    )


async def grid(field, day=DAY):
    return await fields.field_indicator_grid(field, index="ndvi", date=day, grid=16)


async def pixel(field):
    return await fields.field_pixel_value(field, lat=14.027, lon=44.234, index="ndvi", date=DAY)


async def refused_for_decisions(field):
    for day in (DAY, "latest"):
        with pytest.raises(HTTPException) as exc:
            await prescription(field, day)
        assert exc.value.status_code == 424
        assert exc.value.detail["code"] == "RASTER_PRODUCT_NOT_DECISION_ELIGIBLE"
    for pair in ((OLDER, DAY), (DAY, OLDER)):
        answer = await change(field, *pair)
        assert (answer["status"], answer["available"]) == ("not_assessable", False)
    answer = await bundle(field)
    assert (answer["observations"], answer["unavailable"]) == ({}, {"ndvi": UNREADABLE})
    assert (await means(field))["ndvi"] is None


async def check(field, neighbour, how):
    """``field``: DAY spoiled beside its healthy predecessor, OLDER and OLDEST healthy."""
    with pytest.raises(HTTPException) as exc:
        await series(field, latest=1, validated_ndvi=True)
    assert (exc.value.status_code, exc.value.detail) == (503, UNREADABLE)
    asked = ndvi_batch.CurrentFields(field_ids=[field, neighbour])
    mine, other = (await observation_feed.current_ndvi_batch(asked, "service"))["observations"]
    assert mine == {"field_id": field, "point": None, "reason": UNREADABLE}
    assert "reason" not in other and other["point"]["mean"] == 0.25
    past = await series(field, before=YESTERDAY, validated_ndvi=True)
    assert past["unreadable_dates"] == [DAY]
    assert [p["datetime"] for p in past["points"]] == [OLDEST, OLDER]
    await refused_for_decisions(field)
    # An older, healthy day still leads to decisions.
    assert (await prescription(field, OLDER))["real_data"] is True
    assert (await change(field, OLDEST, OLDER))["status"] == "assessed"
    # To look at, the earlier version is there as before, and says what it is.
    shown = await grid(field)
    assert shown["stats"]["mean"] == pytest.approx(0.4) and shown["real_data"] is True
    assert shown["successor_unreadable"] is True
    assert shown["indicator_product"]["quality_gate_passed"] is False
    assert shown["indicator_product"]["quality_gate_reasons"] == ["successor_unreadable"]
    if how == "missing":  # a corrupt image has no pixel to show, as before
        point = await pixel(field)
        assert point["value"] == pytest.approx(0.4)
        assert point["quality_reason"] == "successor_unreadable"
    marks = {p["datetime"]: p.get("successor_unreadable") for p in (await series(field))["points"]}
    assert marks == {OLDEST: None, OLDER: None, DAY: True}


def made_here(field, **changes):
    """This worker's own copy of the day's image, ranked above whatever the store says."""
    (row,) = [
        layer
        for key in runtime._field_layers[field]
        if (layer := runtime._layers[key]).get("asset_status") == "ready"
        and layer["acquisition_date"] == DAY
        and key.startswith("db_")
    ]
    runtime._layers["replaced-job"] = dict(row) | dict(quality_score=99.0) | changes
    if "replaced-job" not in runtime._field_layers[field]:
        runtime._field_layers[field].append("replaced-job")


async def refusal(asked, status, code):
    with pytest.raises(HTTPException) as exc:
        await asked
    assert exc.value.status_code == status
    detail = exc.value.detail
    assert (detail["code"] if isinstance(detail, dict) else detail) == code


async def named_unreadable(field, how="missing"):
    """The store names an image of DAY that this host cannot read, and nothing may stand in."""
    for day in (DAY, "latest"):
        await refusal(prescription(field, day), 424, "RASTER_GRID_READ_FAILED")
        await refusal(grid(field, day), 424, "RASTER_GRID_READ_FAILED")
    answer = await bundle(field)
    assert (answer["observations"], answer["unavailable"]) == ({}, {"ndvi": UNREADABLE})
    answer = await means(field)
    assert (answer["ndvi"], answer["unavailable"]) == (None, {"ndvi": UNREADABLE})
    assert UNREADABLE in answer["note"]
    answer = await change(field, OLDER, DAY)
    assert (answer["available"], answer["unreadable_dates"]) == (False, [DAY])
    if how == "missing":
        await refusal(pixel(field), 404, "مصدر COG غير موجود")
    answer = await series(field)
    assert [p["datetime"] for p in answer["points"]] == [OLDEST, OLDER]
    assert answer["unreadable_dates"] == [DAY]
    answer = await series(field, dates=DAY)
    assert (answer["available"], answer["unreadable_dates"]) == (False, [DAY])
    await refusal(series(field, latest=1, validated_ndvi=True), 503, UNREADABLE)


async def tile(field, v=None):
    return await fields.field_tile(field, 14, 10205, 7547, index="ndvi", date=DAY, v=v)


async def undecided(field):
    """The store cannot be asked: no decision is made of what this worker holds, or lacks."""
    asked = [(prescription, DAY), (prescription, "latest"), (bundle,), (means,)]
    asked += [(series,), (functools.partial(series, dates=DAY),)]  # what the platform reads
    for ask, *day in [*asked, (change, OLDER, DAY)]:
        await refusal(ask(field, *day), 503, "raster_lookup_failed")
    with pytest.raises(HTTPException) as exc:  # by the owner's lookup, or by the images'
        await series(field, latest=1, validated_ndvi=True)
    assert exc.value.status_code == 503


async def unconfirmed(field, mean, reasons):
    """The store cannot be asked, and this worker holds an image of DAY: it is for looking at."""
    await undecided(field)
    for day in (DAY, "latest"):
        shown = await grid(field, day)
        assert shown["stats"]["mean"] == pytest.approx(mean) and shown["real_data"] is True
        assert shown["image_unconfirmed"] is True
        assert shown["indicator_product"]["quality_gate_passed"] is False
        assert shown["indicator_product"]["quality_gate_reasons"] == reasons
    point = await pixel(field)
    assert (point["value"], point["quality_reason"]) == (pytest.approx(mean), "image_unconfirmed")
    described = await fields.field_tilejson(field, index="ndvi", date=DAY, v=None)
    assert described["image_unconfirmed"] is True
    answer = await tile(field, described["cache_version"])
    assert answer.headers["X-Sahool-Tile-Unconfirmed"] == "1"
    assert answer.headers["Cache-Control"] == "private, no-cache"


async def confirmed_again(field, mean):
    """The store answers: no mark is left on what it names."""
    await healthy(field, mean)
    for answer in (await grid(field), *(await series(field))["points"]):
        assert "image_unconfirmed" not in answer
    assert (await pixel(field))["quality_reason"] != "image_unconfirmed"
    described = await fields.field_tilejson(field, index="ndvi", date=DAY, v=None)
    assert "image_unconfirmed" not in described
    answer = await tile(field, described["cache_version"])
    assert "X-Sahool-Tile-Unconfirmed" not in answer.headers
    assert "no-cache" not in answer.headers["Cache-Control"]


async def withdrawn(field):
    """The store answers that DAY has no image: an older day is the latest, and DAY has none."""
    await refusal(prescription(field, DAY), 424, "RASTER_INDICATOR_PRODUCT_UNAVAILABLE")
    await refusal(grid(field), 424, "RASTER_INDICATOR_PRODUCT_UNAVAILABLE")
    assert (await grid(field, "latest"))["date"] == OLDER
    assert (await prescription(field, "latest"))["date"] == OLDER
    assert (await means(field))["ndvi"] == pytest.approx(0.3)
    answer = await series(field)
    assert [p["datetime"] for p in answer["points"]] == [OLDEST, OLDER]
    assert "unreadable_dates" not in answer
    (point,) = (await series(field, latest=1, validated_ndvi=True))["points"]
    assert point["datetime"] == OLDER


async def healthy(field, mean):
    """The same day once its newest image can be read again."""
    for day in (DAY, "latest"):
        assert (await prescription(field, day))["real_data"] is True
        shown = await grid(field, day)
        assert shown["stats"]["mean"] == pytest.approx(mean) and "successor_unreadable" not in shown
    (point,) = (await series(field, latest=1, validated_ndvi=True))["points"]
    assert (point["datetime"], point["mean"]) == (DAY, pytest.approx(mean))
    assert "successor_unreadable" not in point
    assert (await pixel(field))["quality_reason"] != "successor_unreadable"
    assert (await bundle(field))["complete"] and (await means(field))["ndvi"] is not None


@pytest.fixture
def service(monkeypatch):
    """The routes as a tenant's caller reaches them, with no layer in memory. TEST_ONLY"""
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "service")
    monkeypatch.setattr(observability, "AGENT_TOKEN", "service")
    if "main" in sys.modules:
        monkeypatch.setattr(sys.modules["main"], "AGENT_TOKEN", "service")
    monkeypatch.setenv("RASTER_NDVI_BATCH_READ", "1")
    scope = security.REQ_TENANT.set(TENANT)
    try:
        yield
    finally:
        security.REQ_TENANT.reset(scope)
        for field in [f for f in runtime._field_layers if f.startswith("replaced")]:
            for layer in runtime._field_layers.pop(field):
                runtime._layers.pop(layer, None)


@pytest.fixture
def store(service, monkeypatch, tmp_path):
    """The catalogue's answers; the lookups, the readers and the routes are the service's own."""
    rows, down = {}, []

    def add(field, day, value, name, signed=False, algorithm=None):
        path = tmp_path / f"{field}-{name}.tif"
        files._write(path, value)
        kind = ndvi_revision.SIGNED_NATIVE if signed else ndvi_revision.LEGACY_NATIVE
        row = dict(
            field_id=field,
            cog_url=path.as_uri(),
            acquisition_date=day,
            scene_id="cdse:sh:" + day.replace("-", ""),
            algorithm_version=algorithm or kind,
            qa_mask_version="cdse-native-scl-datamask/2",
            cloud_mask_applied=True,
            geometry_revision=1,
            field_geometry_hash="g",
            asset_status="ready",
            valid_pixel_ratio=0.9,
            field_coverage={"valid_pixel_ratio": 1.0},
            coverage_ratio=1.0,
        )
        rows.setdefault((field, day), []).insert(0, row)  # newest version first
        return path

    async def fetch(field, index, date=None, *, unreadable_signed_uri=None, **kw):
        if down:
            if kw.get("required"):
                raise ConnectionError("store down")
            raise OSError("store down")
        if index != "ndvi":
            return None
        days = [date] if date not in (None, "", "latest") else sorted((d for _, d in rows))[::-1]
        for day in days:
            for row in rows.get((field, day), ()):
                if row["cog_url"] != unreadable_signed_uri:
                    return dict(row)
        if kw.get("confirm_absence"):
            raise ndvi_revision.NoReadyNativeAsset
        return None

    async def dates(field, index, **kw):
        if down:
            raise ConnectionError("store down")
        return sorted({day for f, day in rows if f == field})

    async def owner(field, **kw):
        return TENANT

    async def candidates(ids, tenant):
        return {
            fid: [
                rows[fid, day][0]
                | dict(
                    tenant_id=tenant,
                    index="ndvi",
                    signed_ndvi_verified=rows[fid, day][0]["algorithm_version"]
                    == ndvi_revision.SIGNED_NATIVE,
                )
                for f, day in sorted(rows, key=lambda k: k[1], reverse=True)
                if f == fid
            ]
            for fid in ids
        }

    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test")
    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    monkeypatch.setattr(db_persist, "list_asset_dates", dates)
    monkeypatch.setattr(db_persist, "field_owner_tenant", owner)
    monkeypatch.setattr(fields, "_require_field_tenant", owner)
    monkeypatch.setattr(ndvi_batch, "select_candidates", candidates)
    add.down = down
    add.withdraw = lambda field, day: rows[field, day].pop(0)
    add.publish = lambda field, day, row: rows[field, day].insert(0, row)
    return add


def fill(add, field, neighbour, earlier="legacy"):
    add(field, OLDEST, 0.2, "oldest")
    add(field, OLDER, 0.3, "older")
    other = "another-producer/1" if earlier == "another" else None
    add(field, DAY, 0.4, "replaced", signed=earlier == "signed", algorithm=other)
    add(neighbour, DAY, 0.25, "own")
    return add(field, DAY, 0.6, "newest", signed=True)


@pytest.mark.parametrize("earlier", ["legacy", "signed", "another"])
@pytest.mark.parametrize("how", ["corrupt", "missing"])
def test_the_replaced_version_is_shown_and_never_decided_on(store, how, earlier):
    async def run():
        newest = fill(store, "replaced-f", "replaced-g", earlier)
        await healthy("replaced-f", 0.6)
        spoil(newest, how)
        await check("replaced-f", "replaced-g", how)
        # The layer stays in memory for the time the store is down; what it is stays with it. TEST_ONLY
        store.down.append(True)
        await undecided("replaced-f")
        assert (await grid("replaced-f"))["successor_unreadable"] is True
        store.down.clear()
        files._write(newest, 0.7)
        await healthy("replaced-f", 0.7)

    asyncio.run(run())


def test_the_worker_that_made_both_versions_knows_it_too(store):
    """Its own copies lie in memory beside the catalogue's, and answer while the store is down. TEST_ONLY"""

    async def run():
        field = "replaced-made"
        newest = fill(store, field, "replaced-g")
        for name, signed in (("replaced", False), ("newest", True)):
            row = await db_persist.fetch_latest_asset(
                field, "ndvi", DAY, unreadable_signed_uri=None if signed else newest.as_uri()
            )
            made = row | dict(tenant_id=TENANT, index="ndvi", signed_ndvi_verified=signed)
            runtime._layers[f"replaced-job-{name}"] = made
            runtime._field_layers.setdefault(field, []).append(f"replaced-job-{name}")
        spoil(newest, "missing")
        await refused_for_decisions(field)
        store.down.append(True)
        await undecided(field)
        assert (await grid(field))["successor_unreadable"] is True
        # The newer version is withdrawn: the earlier one is the day's own again, in memory too. TEST_ONLY
        store.down.clear()
        store.withdraw(field, DAY)
        assert (await prescription(field, DAY))["real_data"] is True
        store.down.append(True)
        await undecided(field)
        assert "successor_unreadable" not in await grid(field)

    asyncio.run(run())


@pytest.mark.parametrize("earlier", ["legacy", "signed", "another"])
def test_a_version_published_by_another_worker_is_asked_for(store, earlier):
    """This worker holds the earlier version alone when the signed one appears, and vanishes."""

    async def run():
        field = "replaced-elsewhere"
        newest = fill(store, field, "replaced-g", earlier)
        signed = store.withdraw(field, DAY)
        await healthy(field, 0.4)
        # Its own record of the earlier one carries a score the store does not give it.
        made = await db_persist.fetch_latest_asset(field, "ndvi", DAY)
        made |= dict(tenant_id=TENANT, index="ndvi", signed_ndvi_verified=earlier == "signed")
        runtime._layers["replaced-job"] = made | dict(quality_score=0.99)
        runtime._field_layers[field].append("replaced-job")
        store.publish(field, DAY, signed)
        await healthy(field, 0.6)
        spoil(newest, "missing")
        await refused_for_decisions(field)
        assert (await grid(field))["successor_unreadable"] is True
        store.withdraw(field, DAY)  # the earlier version is the day's own again
        await healthy(field, 0.4)

    asyncio.run(run())


@pytest.mark.parametrize("producer", ["legacy", "signed", "another"])
@pytest.mark.parametrize("how", ["corrupt", "missing"])
def test_a_copy_in_memory_answers_only_while_the_store_names_its_file(store, how, producer):
    """A reprocess points the day at a new file; the copy this worker made of the old one stays."""
    kind = dict(
        signed=producer == "signed", algorithm="another/1" if producer == "another" else None
    )

    async def run():
        field = "replaced-again"
        store(field, OLDEST, 0.2, "oldest")
        store(field, OLDER, 0.3, "older")
        store(field, DAY, 0.4, "first", **kind)
        await healthy(field, 0.4)
        made_here(field)
        store.withdraw(field, DAY)
        path = store(field, DAY, 0.6, "second", **kind)
        await healthy(field, 0.6)
        spoil(path, how)
        await named_unreadable(field, how)
        # Nor does the old value come back while the store is down. TEST_ONLY
        store.down.append(True)
        await undecided(field)
        for day in (DAY, "latest"):
            await refusal(grid(field, day), 424, "RASTER_GRID_READ_FAILED")
        # Once the file is there again it is simply read, still without the store. TEST_ONLY
        files._write(path, 0.7)
        assert (await grid(field))["stats"]["mean"] == pytest.approx(0.7)
        assert (await pixel(field))["value"] == pytest.approx(0.7)
        store.down.clear()
        await healthy(field, 0.7)
        made_here(field)
        store.withdraw(field, DAY)
        assert (await grid(field, "latest"))["date"] == OLDER
        store.down.append(
            True
        )  # what "latest" has taught this worker outlasts the store. TEST_ONLY
        assert (await grid(field, "latest"))["date"] == OLDER
        store.down.clear()
        await withdrawn(field)
        store.down.append(True)
        await undecided(field)
        await refusal(grid(field), 424, "RASTER_INDICATOR_PRODUCT_UNAVAILABLE")

    asyncio.run(run())


@pytest.mark.parametrize("earlier", ["legacy", "signed", "another"])
@pytest.mark.parametrize("how", ["corrupt", "missing"])
def test_with_no_version_left_to_read_the_day_is_named_unreadable(store, how, earlier):
    async def run():
        field = "replaced-both"
        newest = fill(store, field, "replaced-g", earlier)
        await healthy(field, 0.6)
        spoil(newest, how)
        spoil(newest.with_name(f"{field}-replaced.tif"), how)
        await named_unreadable(field, how)

    asyncio.run(run())


@pytest.mark.parametrize("producer", ["legacy", "signed", "another"])
@pytest.mark.parametrize(
    ("score", "reasons"),
    [(0.99, ["image_unconfirmed"]), (99.0, ["quality_score_invalid", "image_unconfirmed"])],
)
def test_an_image_the_store_cannot_confirm_is_shown_and_never_decided_on(
    store, producer, score, reasons
):
    """It may have been withdrawn since: this worker has not heard, and cannot ask."""

    async def run():
        field = "replaced-outage"
        store.down.append(True)
        await undecided(field)  # with nothing in memory either, "no image" is not known. TEST_ONLY
        store.down.clear()
        store(field, OLDEST, 0.2, "oldest")
        store(field, OLDER, 0.3, "older")
        kind = "another/1" if producer == "another" else None
        store(field, DAY, 0.4, "first", signed=producer == "signed", algorithm=kind)
        await healthy(field, 0.4)
        made_here(field, quality_score=score)
        for _ in (1, 2):
            store.down.append(True)
            await unconfirmed(field, 0.4, reasons)
            store.down.clear()
            if producer == "another" and score > 1:
                # The non-native path keeps the maker's metadata for the same file.
                # Reconfirming identity cannot repair an invalid quality score.
                for day in (DAY, "latest"):
                    shown = await grid(field, day)
                    assert "image_unconfirmed" not in shown
                    assert shown["indicator_product"]["quality_gate_reasons"] == [
                        "quality_score_invalid"
                    ]
                    await refusal(
                        prescription(field, day), 424, "RASTER_PRODUCT_NOT_DECISION_ELIGIBLE"
                    )
            else:
                await confirmed_again(field, 0.4)
        # Withdrawn elsewhere, then the outage: the case the refusal is for.
        store.withdraw(field, DAY)
        store.down.append(True)
        await unconfirmed(field, 0.4, reasons)
        store.down.clear()
        await withdrawn(field)

    asyncio.run(run())


@pytest.mark.parametrize("production", [False, True])
def test_without_a_configured_store_memory_is_the_source_outside_production(
    service, monkeypatch, tmp_path, production
):
    """TEST_ONLY: a service with no database, as in development; in production it is an outage."""
    path, field = tmp_path / "local.tif", "replaced-local"
    files._write(path, 0.4)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    if production:
        monkeypatch.setenv("SAHOOL_ENV", "production")

    async def allowed(field, **kw):
        return None

    monkeypatch.setattr(fields, "_require_field_tenant", allowed)
    runtime._field_layers[field] = ["replaced-local-1"]
    runtime._layers["replaced-local-1"] = dict(
        field_id=field,
        tenant_id=TENANT,
        index="ndvi",
        cog_url=path.as_uri(),
        acquisition_date=DAY,
        algorithm_version="another/1",
        scene_id="s",
        valid_pixel_ratio=0.9,
        field_coverage={"valid_pixel_ratio": 1.0},
        cloud_pct=0.0,
    )

    async def run():
        if production:
            await refusal(prescription(field, DAY), 503, "raster_lookup_failed")
            await refusal(means(field), 503, "raster_lookup_failed")
            assert (await grid(field))["image_unconfirmed"] is True
        else:
            assert (await prescription(field, DAY))["real_data"] is True
            assert (await means(field))["ndvi"] == pytest.approx(0.4)
            assert "image_unconfirmed" not in await grid(field)

    asyncio.run(run())


def test_without_a_tenant_to_ask_for_no_decision_rests_on_memory(store):
    """A copy without an owner, for a caller without a tenant: the store holds no such row. TEST_ONLY"""

    async def run():
        field = "replaced-nobody"
        store(field, DAY, 0.4, "own", algorithm="another/1")
        await prescription(field, DAY)
        made_here(field, tenant_id=None)
        store.withdraw(field, DAY)
        scope = security.REQ_TENANT.set(None)
        try:
            assert (await means(field))["ndvi"] is None
            assert (await grid(field))["image_unconfirmed"] is True
        finally:
            security.REQ_TENANT.reset(scope)

    asyncio.run(run())


def test_only_what_the_store_replaced_is_withdrawn(store):
    """The legacy file it names says nothing of another producer's image of the same observation."""

    async def run():
        field = "replaced-beside"
        store(field, DAY, 0.4, "own")
        await healthy_day(field)
        made_here(field, algorithm_version="another/1", cog_url="file:///another.tif")
        await healthy_day(field)
        assert runtime._layers["replaced-job"]["asset_status"] == "ready"
        # Its own producer's older file is replaced by the one named.
        made_here(field, cog_url="file:///first.tif")
        await healthy_day(field)
        assert runtime._layers["replaced-job"]["asset_status"] == "stale"

    async def healthy_day(field):
        assert (await prescription(field, DAY))["field_mean"] == pytest.approx(0.4)

    asyncio.run(run())


@pytest.mark.parametrize("producer", ["legacy", "signed", "another"])
def test_a_native_image_is_described_by_the_store_and_another_by_its_maker(store, producer):
    """The same file is named by both: a native one is proved by its row, not by a copy."""
    kind = "another/1" if producer == "another" else None

    async def run():
        field = "replaced-same"
        store(field, DAY, 0.4, "own", signed=producer == "signed", algorithm=kind)
        await prescription(field, DAY)
        made_here(field, cloud_pct=7.0)
        layer = await runtime._resolve_field_layer(field, "ndvi", DAY)
        copy = runtime._layers["replaced-job"]
        assert (layer is copy) == (producer == "another")
        assert layer["cloud_pct"] == (7.0 if producer == "another" else None)

    asyncio.run(run())


@pytest.mark.parametrize("mark", ["successor_unreadable", "image_unconfirmed"])
def test_the_mark_alone_refuses_a_product(mark):
    """Whatever the product claims of itself."""
    product = {"quality_gate_passed": True}
    answer = {
        "index": "ndvi",
        "real_data": True,
        "cloud_pct": 0.0,
        "valid_pixel_ratio": 0.9,
        "field_coverage": {"valid_pixel_ratio": 1.0},
        "indicator_product": product,
    }
    assert raster_indicator_product.eligible_observation_product(answer) == product
    answer[mark] = True
    assert raster_indicator_product.eligible_observation_product(answer) is None
