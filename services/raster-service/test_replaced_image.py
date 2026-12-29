"""The newest signed image of a day cannot be read; the version it replaced can.

That version may be looked at. No answer that stands for a measurement, and none that leads to a
decision, may be made of it.
"""

import asyncio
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


async def grid(field):
    return await fields.field_indicator_grid(field, index="ndvi", date=DAY, grid=16)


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


async def unanswered(field):
    """The store is down: what this worker remembers of the field is shown, and decides nothing."""
    asks = [lambda: prescription(field, DAY), lambda: prescription(field, "latest")]
    asks += [lambda: change(field, OLDER, DAY), lambda: change(field, DAY, OLDER)]
    asks += [lambda: bundle(field), lambda: means(field)]
    asks += [lambda: series(field), lambda: series(field, dates=DAY)]
    asks += [lambda: series(field, latest=1, validated_ndvi=True)]
    for ask in asks:
        with pytest.raises(HTTPException) as exc:
            await ask()
        assert (exc.value.status_code, exc.value.detail) == (503, "raster_lookup_failed")
    shown = await grid(field)
    assert shown["image_unconfirmed"] is True and shown["real_data"] is True
    assert shown["indicator_product"]["quality_gate_passed"] is False
    assert (await pixel(field))["quality_reason"] in ("successor_unreadable", "image_unconfirmed")
    return shown


async def out_of_reach(field, monkeypatch):
    """No server listens where the store is asked; the owner is still known to this worker."""
    with monkeypatch.context() as cut:
        cut.setattr(fields, "_require_field_tenant", _known)
        cut.setattr(db_persist, "DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
        await unanswered(field)
    assert "image_unconfirmed" not in await grid(field)


async def _known(*args, **kw):
    pass


async def check(field, neighbour, how):
    """``field``: DAY spoiled beside its healthy predecessor, OLDER and OLDEST healthy."""
    with pytest.raises(HTTPException) as exc:
        await series(field, latest=1, validated_ndvi=True)
    assert (exc.value.status_code, exc.value.detail) == (503, UNREADABLE)
    asked = ndvi_batch.CurrentFields(field_ids=[field, neighbour])
    mine, other = (await observation_feed.current_ndvi_batch(asked, "service"))["observations"]
    assert mine == {"field_id": field, "point": None, "reason": UNREADABLE}
    assert "reason" not in other and other["point"]["mean"] == 0.25
    # A window that ends on that day is refused too; one before it has its healthy days.
    with pytest.raises(HTTPException) as exc:
        await series(field, before=YESTERDAY, validated_ndvi=True)
    assert (exc.value.status_code, exc.value.detail) == (503, UNREADABLE)
    past = await series(field, before=DAY, validated_ndvi=True)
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
    if how == "missing":  # a corrupt image has no pixel to show, as before
        point = await pixel(field)
        assert point["value"] == pytest.approx(0.4)
        assert point["quality_reason"] == "successor_unreadable"
    marks = {p["datetime"]: p.get("successor_unreadable") for p in (await series(field))["points"]}
    assert marks == {OLDEST: None, OLDER: None, DAY: True}


async def healthy(field, mean):
    """The same day once its newest image can be read again."""
    assert (await prescription(field, DAY))["real_data"] is True
    shown = await grid(field)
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
            cog_url=add.uri(path),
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
        return None

    async def dates(field, index, **kw):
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
    add.down, add.uri = down, lambda path: path.as_uri()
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
        assert (await unanswered("replaced-f"))["successor_unreadable"] is True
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
        assert (await grid(field))["successor_unreadable"] is True
        store.down.append(True)
        assert (await unanswered(field))["successor_unreadable"] is True
        # The newer version is withdrawn: the earlier one is the day's own again, in memory too. TEST_ONLY
        store.down.clear()
        store.withdraw(field, DAY)
        assert (await prescription(field, DAY))["real_data"] is True
        store.down.append(True)
        assert "successor_unreadable" not in await unanswered(field)
        store.down.clear()
        assert "image_unconfirmed" not in await grid(field), "the mark is of one answer"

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


def test_the_mark_alone_refuses_a_product():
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
    for mark in ("successor_unreadable", "image_unconfirmed"):
        marked = answer | {mark: True}
        assert raster_indicator_product.eligible_observation_product(marked) is None
