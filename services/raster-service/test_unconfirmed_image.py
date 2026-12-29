"""An image the store could not be asked about is shown as unconfirmed, and one that cannot be read
is named: neither leads to a decision, and neither passes for a day without an image."""

import asyncio

import db_persist
import ndvi_batch
import pytest
import raster_field_runtime as runtime
import test_cache_qualification as files
import test_replaced_image as images
from fastapi import HTTPException
from routers import fields, observability, observation_feed
from test_object_store import store as objects  # noqa: F401 - fixture
from test_replaced_image import (  # noqa: F401 - fixtures
    DAY,
    OLDER,
    UNREADABLE,
    service,
    spoil,
    store,
)

pytestmark = pytest.mark.unit
FIELD = "replaced-unconfirmed"  # the prefix that the ``service`` fixture clears after the test
LOST = (503, "raster_lookup_failed")


async def refusal(answer):
    with pytest.raises(HTTPException) as exc:
        await answer
    return exc.value.status_code, exc.value.detail


async def tile(version=None):
    box = {"z": 14, "x": 10205, "y": 7547}
    return await fields.field_tile(FIELD, **box, index="ndvi", date=DAY, v=version)


async def tilejson():
    return await fields.field_tilejson(FIELD, index="ndvi", date=DAY, v=None)


def test_a_map_of_an_unconfirmed_image_says_so_and_is_not_kept(store):  # noqa: F811
    async def run():
        store(FIELD, DAY, 0.4, "own")
        version = (await tilejson())["cache_version"]
        sure = await tile(version)
        assert "X-Sahool-Tile-Unconfirmed" not in sure.headers
        assert sure.headers["Cache-Control"] != "private, no-cache", "a browser may keep this one"
        assert "image_unconfirmed" not in await tilejson()
        store.down.append(True)
        shown = await tile(version)
        assert shown.headers["X-Sahool-Tile-Date"] == DAY
        assert shown.headers["X-Sahool-Tile-Unconfirmed"] == "1"
        assert shown.headers["Cache-Control"] == "private, no-cache"
        assert shown.body == sure.body, "the same picture as before"
        assert (await tilejson())["image_unconfirmed"] is True
        store.down.clear()
        assert "X-Sahool-Tile-Unconfirmed" not in (await tile(version)).headers

    asyncio.run(run())


def test_a_worker_that_never_saw_the_image_does_not_deny_it(store):  # noqa: F811
    """Nothing in memory: "no image" would send the caller to order one that is there. TEST_ONLY"""

    async def run():
        store(FIELD, DAY, 0.4, "own")
        store.down.append(True)
        await_all = [images.prescription(FIELD, DAY), images.change(FIELD, OLDER, DAY)]
        await_all += [images.bundle(FIELD), images.means(FIELD), images.series(FIELD)]
        assert [await refusal(answer) for answer in await_all] == [LOST] * 5

    asyncio.run(run())


@pytest.mark.parametrize("how", ["corrupt", "missing"])
def test_an_image_without_a_predecessor_that_cannot_be_read_is_named(store, how):  # noqa: F811
    async def run():
        store(FIELD, OLDER, 0.3, "older")
        spoil(store(FIELD, DAY, 0.4, "own"), how)
        code, detail = await refusal(images.prescription(FIELD, DAY))
        assert (code, detail["code"]) == (424, "RASTER_GRID_READ_FAILED")
        answer = await images.change(FIELD, OLDER, DAY)
        assert (answer["status"], answer["available"]) == ("not_assessable", False)
        assert UNREADABLE in answer["reason_codes"] and DAY in answer["note"]
        assert (await images.bundle(FIELD))["unavailable"] == {"ndvi": UNREADABLE}
        answer = await images.means(FIELD)
        assert (answer["ndvi"], answer["real_data"]) == (None, False)
        assert UNREADABLE in answer["evidence_insufficient_reasons"]
        assert "withheld_values" not in answer
        # The chart keeps its other days and names this one; a current reading is refused.
        shown = await images.series(FIELD)
        assert [p["datetime"] for p in shown["points"]] == [OLDER]
        assert shown["unreadable_dates"] == [DAY]
        alone = await images.series(FIELD, dates=DAY)
        assert (alone["available"], alone["unreadable_dates"]) == (False, [DAY])
        assert alone["absence_confirmed"] is False and "تعذّرت قراءتها" in alone["note"]
        current = images.series(FIELD, latest=1, validated_ndvi=True)
        assert await refusal(current) == (503, UNREADABLE)

    asyncio.run(run())


@pytest.mark.parametrize("asked", ["prescription", "change", "bundle", "means"])
@pytest.mark.parametrize("earlier", ["older day", "legacy", "processed again", "signed again"])
def test_a_refused_decision_leaves_the_map_as_it_was(store, asked, earlier):  # noqa: F811
    """The newest file is not on this host. Whoever asked for a decision is refused, and what the
    worker could show before is still what it shows, with the store and without it."""

    async def run():
        store(FIELD, OLDER, 0.3, "older")
        if earlier != "older day":
            store(FIELD, DAY, 0.4, "replaced", signed=earlier == "signed again")
        await images.fields.field_indicator_grid(FIELD, index="ndvi", date="latest", grid=16)
        spoil(
            store(FIELD, DAY, 0.6, "newest", signed=earlier in ("legacy", "signed again")),
            "missing",
        )

        async def look():
            shown = await fields.field_indicator_grid(FIELD, index="ndvi", date="latest", grid=16)
            point = await fields.field_pixel_value(
                FIELD, lat=14.027, lon=44.234, index="ndvi", date="latest"
            )
            return shown["date"], shown["stats"]["mean"], point["value"]

        def decide():
            return {
                "prescription": lambda: images.prescription(FIELD, "latest"),
                "change": lambda: images.change(FIELD, OLDER, DAY),
                "bundle": lambda: images.bundle(FIELD),
                "means": lambda: images.means(FIELD),
            }[asked]()

        before = await look()
        if asked == "prescription":
            assert (await refusal(decide()))[0] == 424
        else:
            await decide()
        assert await look() == before
        store.down.append(True)
        assert await refusal(decide()) == LOST
        assert await look() == before

    asyncio.run(run())


@pytest.mark.parametrize("signed", [True, False])
def test_what_gdal_remembers_of_an_image_decides_nothing(store, objects, signed):  # noqa: F811
    """The catalogue answers and names the image; its file lies in the object store. This worker
    has read it, so GDAL would answer without asking anybody. TEST_ONLY"""
    store.uri = lambda path: f"s3://{objects.bucket}/f/{path.name}"
    other = "replaced-neighbour"

    async def batch():
        asked = ndvi_batch.CurrentFields(field_ids=[FIELD, other])
        answer = await observation_feed.current_ndvi_batch(asked, "service")
        return [row["point"] and row["point"]["mean"] for row in answer["observations"]]

    async def run():
        store(FIELD, OLDER, 0.3, "older")
        store(other, DAY, 0.25, "neighbour")
        newest = store(FIELD, DAY, 0.6, "newest", signed=signed)
        await images.healthy(FIELD, 0.6)
        assert await batch() == [0.6, 0.25]

        objects.status = 503
        asks = [images.prescription(FIELD, DAY), images.prescription(FIELD, OLDER)]
        asks += [images.change(FIELD, OLDER, DAY), images.bundle(FIELD), images.means(FIELD)]
        asks += [images.series(FIELD), images.series(FIELD, latest=1, validated_ndvi=True)]
        assert [await refusal(answer) for answer in [*asks, batch()]] == [LOST] * 8
        # The map's own answer is read by services that decide: it stays to be looked at.
        shown = await images.grid(FIELD)
        assert shown["stats"]["mean"] == pytest.approx(0.6)
        assert shown["image_unconfirmed"] is True
        assert shown["indicator_product"]["quality_gate_passed"] is False
        reasons = shown["indicator_product"]["quality_gate_reasons"]
        assert reasons.count("image_unconfirmed") == 1

        objects.status = 200
        files._write(newest, 0.5)
        shown = await images.grid(FIELD)
        assert shown["stats"]["mean"] == pytest.approx(0.5) and "image_unconfirmed" not in shown
        assert shown["indicator_product"]["quality_gate_passed"] is True
        assert await batch() == [0.5, 0.25]
        assert (await images.means(FIELD))["ndvi"] == pytest.approx(0.5)

        newest.unlink()
        assert (await refusal(images.grid(FIELD)))[0] == 424
        assert await batch() == [None, 0.25]
        assert (await refusal(images.prescription(FIELD, DAY)))[0] == 424
        assert (await images.bundle(FIELD))["unavailable"] == {"ndvi": UNREADABLE}

    asyncio.run(run())


def test_the_version_before_a_signed_one_is_remembered_too(store, objects):  # noqa: F811
    store.uri = lambda path: f"s3://{objects.bucket}/f/{path.name}"
    store(FIELD, DAY, 0.4, "legacy")
    asyncio.run(images.healthy(FIELD, 0.4))
    store(FIELD, DAY, 0.6, "never-read", signed=True)
    objects.status = 503
    shown = asyncio.run(images.grid(FIELD))
    assert shown["stats"]["mean"] == pytest.approx(0.4)
    assert shown["successor_unreadable"] is shown["image_unconfirmed"] is True
    assert shown["indicator_product"]["quality_gate_passed"] is False


def test_the_version_before_a_signed_one_is_read_from_the_store(store, objects):  # noqa: F811
    store.uri = lambda path: f"s3://{objects.bucket}/f/{path.name}"
    earlier = store(FIELD, DAY, 0.4, "legacy")
    asyncio.run(images.healthy(FIELD, 0.4))
    store(FIELD, DAY, 0.6, "gone", signed=True).unlink()
    files._write(earlier, 0.5)
    shown = asyncio.run(images.grid(FIELD))
    assert shown["stats"]["mean"] == pytest.approx(0.5) and "image_unconfirmed" not in shown
    assert shown["successor_unreadable"] is True


def test_a_map_waits_for_an_image_for_a_shorter_time(store, objects, monkeypatch):  # noqa: F811
    """Its browser gives up after 15 seconds; a decision waits for a large image."""
    import layer_lookup

    store.uri = lambda path: f"s3://{objects.bucket}/f/{path.name}"
    waits, real = [], layer_lookup.open_to_decide

    def opened(path, *, within):
        waits.append(within)
        return real(path, within=within)

    monkeypatch.setattr(layer_lookup, "open_to_decide", opened)
    store(FIELD, DAY, 0.4, "legacy")
    store(FIELD, DAY, 0.6, "gone", signed=True).unlink()
    asyncio.run(images.grid(FIELD))
    assert waits == [10, 10]  # the image and the version before it
    waits.clear()
    asyncio.run(refusal(images.prescription(FIELD, DAY)))
    assert waits and set(waits) == {60}


def test_a_map_nothing_is_remembered_of_is_not_denied(store, objects):  # noqa: F811
    store.uri = lambda path: f"s3://{objects.bucket}/f/{path.name}"
    store(FIELD, DAY, 0.6, "never-read")
    objects.status = 503
    assert asyncio.run(refusal(images.grid(FIELD))) == LOST


def test_a_trend_over_common_pixels_is_read_from_the_store(store, objects):  # noqa: F811
    store.uri = lambda path: f"s3://{objects.bucket}/f/{path.name}"

    async def trend():
        answer = await images.series(FIELD, common_mask=True, min_common_coverage=0.5)
        return [point["common_mask_mean"] for point in answer["points"]]

    async def run():
        store(FIELD, OLDER, 0.3, "older")
        newest = store(FIELD, DAY, 0.6, "newest")
        assert await trend() == pytest.approx([0.3, 0.6])
        files._write(newest, 0.1)
        assert await trend() == pytest.approx([0.3, 0.1])
        objects.asked = 0
        await images.series(FIELD)
        objects.asked, objects.fails_after = 0, objects.asked  # lost before the common pixels
        assert await refusal(trend()) == LOST

    asyncio.run(run())


def test_a_change_whose_second_reading_the_store_does_not_answer(store, objects):  # noqa: F811
    """The map is drawn from a second reading of both files."""
    store.uri = lambda path: f"s3://{objects.bucket}/f/{path.name}"

    async def run():
        store(FIELD, OLDER, 0.3, "older")
        store(FIELD, DAY, 0.4, "own")
        for _ in range(2):  # GDAL would ask the first time only
            objects.asked = 0
            assert (await images.change(FIELD, OLDER, DAY))["status"] == "assessed"
            assert objects.asked == 4
        objects.asked, objects.fails_after = 0, 2
        assert await refusal(images.change(FIELD, OLDER, DAY)) == LOST

    asyncio.run(run())


def test_a_radar_mean_is_not_taken_from_what_gdal_remembers(objects):  # noqa: F811
    import layer_lookup

    layer_lookup._rvi_mean(FIELD, objects.uri, runtime.logger)
    objects.status = 503
    with pytest.raises(ConnectionError):
        layer_lookup._rvi_mean(FIELD, objects.uri, runtime.logger)


def test_a_series_that_is_only_shown_confirms_no_absence(store):  # noqa: F811
    """Nobody may withdraw a value on it: it does not ask whether an image is on its way."""
    answer = asyncio.run(images.series(FIELD))
    assert (answer["points"], answer["absence_confirmed"]) == ([], False)


def test_without_a_database_memory_is_the_source(service, monkeypatch, tmp_path):  # noqa: F811
    """A development host: its images are its own, and nothing about them is in doubt."""

    async def allow(*args, **kw):
        pass

    async def run():
        files._write(tmp_path / "own.tif", 0.4)
        runtime._layers["replaced-own"] = dict(
            field_id=FIELD,
            tenant_id=images.TENANT,
            index="ndvi",
            cog_url=(tmp_path / "own.tif").as_uri(),
            acquisition_date=DAY,
            scene_id="S2A_x",
            asset_status="ready",
            valid_pixel_ratio=0.9,
            field_coverage={"valid_pixel_ratio": 1.0},
            cloud_pct=0.0,
        )
        runtime._field_layers[FIELD] = ["replaced-own"]
        assert "image_unconfirmed" not in await images.grid(FIELD)
        assert (await images.prescription(FIELD, DAY))["real_data"] is True
        assert (await images.means(FIELD))["ndvi"] is not None
        assert (await images.bundle(FIELD))["complete"] is True

    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    asyncio.run(run())


@pytest.mark.parametrize("seen", [True, False])
def test_a_radar_image_the_store_cannot_confirm_gives_no_figure(store, monkeypatch, seen):  # noqa: F811
    async def ask():
        return await observability.field_indices(
            FIELD, date="latest", indices="rvi", cloud_cover=None, x_agent_token="service"
        )

    async def run():
        if seen:  # this worker read it before, and it may have been withdrawn since
            image = dict(field_id=FIELD, index="sar", cog_url="file:///sar.tif")
            image |= dict(acquisition_date=DAY, tenant_id=images.TENANT, asset_status="ready")
            runtime._layers["replaced-sar"] = image
            runtime._field_layers[FIELD] = ["replaced-sar"]
        assert (await ask())["rvi"] is None
        store.down.append(True)
        assert await refusal(ask()) == LOST

    asyncio.run(run())
