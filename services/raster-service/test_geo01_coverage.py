"""Regression cases for day selection and the bounded native QA retry."""

import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import cdse_client
import cdse_native_product
import httpx
import numpy as np
import pytest
import raster_cdse_processing as processing
import scene_policy as sp
import stac_search
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds
from shapely.geometry import box, mapping

FIELD = [44, 15, 45, 16]
GEOM = mapping(box(*FIELD))
LATEST = sp.SceneSelectionPolicy.LATEST_ACCEPTABLE


def scene(day, bounds=None, **extra):
    return dict(
        id=str(day), datetime=f"2026-10-{day}T08:00:00Z", bbox=bounds, aoi_cloud_pct=1, **extra
    )


@pytest.mark.parametrize("policy", list(sp.SceneSelectionPolicy))
def test_corner_loses_to_whole_field_even_when_newer(policy):
    items = [scene(26, [44.99, 15, 46, 16]), scene(24, FIELD)]
    assert sp.select_scene(items, policy=policy, geometry=GEOM).scene_id == "24"
    assert sp.select_scene(items, policy=policy, bbox=FIELD).scene_id == "24"


def test_unknown_does_not_claim_coverage_but_can_be_probed():
    unknown = scene(26)
    judged = sp.scene_quality_score(unknown)
    assert (judged["coverage_known"], judged["coverage_score"]) == (False, 0)
    assert sp.select_scene([unknown], policy=LATEST).scene_id == "26"
    assert sp.select_scene([unknown, scene(24, coverage_pct=60)], policy=LATEST).scene_id == "24"
    assert sp.select_scene([scene(26, coverage_pct=59.99)], policy=LATEST) is None
    assert sp.select_scene([scene(26, FIELD, coverage_pct=1)], policy=LATEST, bbox=FIELD) is None


def test_union_same_day_only_once_and_only_eligible():
    left = scene(26, [44, 15, 44.5, 16])
    right = dict(scene(26, [44.5, 15, 45, 16]), id="right")

    def choose(pair):
        return sp.select_scene(pair, policy=LATEST, bbox=FIELD)

    assert choose([left, left]) is None
    assert choose([left, right]) is not None
    assert choose([left, dict(right, aoi_cloud_pct=90)]) is None
    assert choose([left, scene(25, right["bbox"])]) is None
    assert sp.coverage_candidates([left, right], bbox=FIELD) == []


def test_ground_seen_twice_is_counted_once_and_a_quality_choice_joins_nothing():
    left, right = scene(26, [44, 15, 44.5, 16]), scene(26, [44.5, 15, 45, 16])
    again, right = dict(left, id="again"), dict(right, id="right")
    assert sp.select_scene([left, again], policy=LATEST, bbox=FIELD) is None
    best = sp.SceneSelectionPolicy.BEST_QUALITY  # names one image: half a field each
    assert sp.select_scene([left, right], policy=best, bbox=FIELD) is None


def test_a_part_that_cannot_be_read_leaves_the_whole_outline_unknown():
    parts = [{"type": "Feature", "geometry": g} for g in (GEOM, None)]
    assert sp._footprint({"type": "FeatureCollection", "features": parts[:1]}, None) is not None
    for unread in (parts, parts[::-1], []):
        assert sp._footprint({"type": "FeatureCollection", "features": unread}, None) is None


def test_an_outline_of_two_plots_is_both():
    plots = [box(44, 15, 44.5, 16), box(44.5, 15, 45, 16)]
    features = [{"type": "Feature", "geometry": mapping(p)} for p in plots]
    outline = {"type": "FeatureCollection", "features": features}
    assert sp._footprint(outline, None).equals(box(*FIELD))


@pytest.mark.parametrize("other,coverage", [("26", 35), ("other", 1)])
def test_duplicates_cannot_override_reported_coverage(other, coverage):
    small = scene(26, FIELD, coverage_pct=coverage)
    full = scene(24, FIELD, coverage_pct=100)
    for target in [None, FIELD]:
        pair = [small, dict(small, id=other), full]
        assert sp.select_scene(pair, policy=LATEST, bbox=target).scene_id == "24"


def test_polygon_beats_scene_bbox():
    sliver = scene(26, FIELD, geometry=mapping(box(44, 15, 44.1, 16)))
    assert sp.select_scene([sliver], policy=LATEST, geometry=GEOM) is None


def product(rows):
    with MemoryFile() as mem:
        with mem.open(
            driver="GTiff",
            width=10,
            height=10,
            count=4,
            crs="EPSG:4326",
            transform=from_bounds(*FIELD, 10, 10),
            dtype="float32",
        ) as src:
            bands = np.ones((4, 10, 10), dtype=np.float32)
            bands[1] = 4
            bands[1, rows:] = 9
            src.write(bands)
        data = mem.read()
    return cdse_native_product.NativeProduct(
        data, sha256(data).hexdigest(), "script", (("tile", "2026-10-26T08:00:00Z"),)
    )


@pytest.mark.parametrize("rows,weak", [(0, True), (5, True), (6, False), (10, False)])
def test_cloud_mask_is_measured_before_commit(rows, weak):
    assert processing._weak_native_coverage(product(rows), GEOM) == weak


def run_job(tmp_path, monkeypatch, client, indicators, *, durable=True, **request):
    """The real download task; only the provider and the raster processing are doubles.

    A job is read back as it was last saved, as the shared store does."""
    monkeypatch.setattr(cdse_client, "get_client", lambda: client)
    job = {"job_id": "j"} | ({"_durable_anchor": "2026-10-27T00:00:00+00:00"} if durable else {})
    jobs, published = {"j": json.dumps(job)}, []

    def save(jid, value):
        jobs[jid] = json.dumps(value)

    def run(jid, processed):
        published.append(processed.capture_datetime[:10])
        save(jid, json.loads(jobs[jid]) | {"status": "completed", "result": {"persisted": True}})

    ctx = SimpleNamespace(
        _jobs=SimpleNamespace(get=lambda jid: json.loads(jobs[jid]), set=save),
        UPLOAD_DIR=str(tmp_path),
        JobStatus=SimpleNamespace(
            processing="processing", completed="completed", pending="pending", failed="failed"
        ),
        IndicatorKind=str,
        BandMapping=dict,
        SourceFormat=SimpleNamespace(sentinel2_l2a="s2"),
        ProcessRequest=SimpleNamespace,
        logger=Mock(),
        _run_processing=run,
    )
    values = dict(
        indicators=indicators,
        bbox=FIELD,
        geometry=GEOM,
        geometry_revision=1,
        lookback_days=10,
        date_from=None,
        date_to=None,
        max_cloud_pct=37,
        tenant_id="t",
    )
    processing.run_cdse_processing(ctx, "j", "f", SimpleNamespace(**(values | request)))
    asked, field = [], ((values | request)["bbox"], (values | request)["geometry"])
    for call in client.process_index.mock_calls:
        sent = call.kwargs
        # One day, over this field, and the newest pass of that day: these choose the pixels.
        assert sent["time_from"][:10] == sent["time_to"][:10]
        assert (sent["bbox"], sent["geometry"]) == field
        assert sent["mosaicking_order"] == cdse_client.MOSAIC_MOST_RECENT
        # The mask that judges the field's cover comes with every index and with no picture, the
        # user's cloud limit goes with each request, and a queued job leaves the waiting to its queue.
        assert sent["with_native_qa"] == (sent["index"] != "truecolor")
        assert sent["max_cloud_pct"] == (values | request)["max_cloud_pct"]
        assert sent.get("externally_scheduled", False) == durable
        asked.append((sent["index"], sent["time_from"][8:10]))
    searched = client.search_scenes.call_args.kwargs
    assert (searched["bbox"], searched["geometry"]) == field
    assert searched["max_cloud_pct"] == (values | request)["max_cloud_pct"]
    return json.loads(jobs["j"]), published, asked


def provider(*products, scenes=None):
    client = Mock()
    client.search_scenes.return_value = scenes or [scene(day, FIELD) for day in [26, 24, 22]]
    client.process_index.side_effect = products
    return client


@pytest.mark.parametrize("durable", [True, False])
@pytest.mark.parametrize("second", ["ndmi", "truecolor"])
def test_only_one_retry_and_same_day_for_all_indices(tmp_path, monkeypatch, second, durable):
    indicators = [second, "ndvi"] if second == "truecolor" else ["ndvi", second]
    client = provider(product(5), product(6), product(7))
    job, published, asked = run_job(tmp_path, monkeypatch, client, indicators, durable=durable)
    assert asked == [("ndvi", "26"), ("ndvi", "24"), (second, "24")]
    assert published == ["2026-10-24", "2026-10-24"]
    assert job["coverage_fallback_from"] == "26"
    if durable:
        assert job["_durable_window"][3] == "24"


def test_only_the_first_index_can_change_the_day(tmp_path, monkeypatch):
    """Another day for the second index would mix two images in one reading of the field."""
    client = provider(product(7), product(5), product(7))
    _, published, asked = run_job(tmp_path, monkeypatch, client, ["ndvi", "ndmi"])
    assert asked == [("ndvi", "26"), ("ndmi", "26")]
    assert published == ["2026-10-26"] * 2


@pytest.mark.parametrize("told", [{"geometry": None}, {"bbox": None}, {}], ids=str)
def test_the_download_knows_the_field_it_chooses_for(tmp_path, monkeypatch, told):
    corner = scene(26, geometry=mapping(box(44.99, 15, 46, 16)))
    client = provider(product(9), scenes=[corner, scene(24, geometry=GEOM)])
    _, published, asked = run_job(tmp_path, monkeypatch, client, ["ndvi"], **told)
    assert (asked, published) == ([("ndvi", "24")], ["2026-10-24"])


def test_a_stop_before_the_other_day_leaves_all_for_later(tmp_path, monkeypatch):
    answers = iter([False, False, True])
    monkeypatch.setattr(processing, "stop_requested", lambda: next(answers))
    client = provider(product(5), product(9))
    job, published, asked = run_job(tmp_path, monkeypatch, client, ["ndvi", "ndmi"])
    assert (asked, published) == ([("ndvi", "26")], [])
    assert job["_cdse_deferred"] == ["ndvi", "ndmi"]


def test_a_stop_between_two_indices_leaves_the_one_not_done(tmp_path, monkeypatch):
    """The native index goes first: by the request's order, it was done again and the picture lost."""
    answers = iter([False, False, True])
    monkeypatch.setattr(processing, "stop_requested", lambda: next(answers))
    client = provider(product(9))
    job, published, asked = run_job(tmp_path, monkeypatch, client, ["truecolor", "ndvi"])
    assert (asked, published) == ([("ndvi", "26")], ["2026-10-26"])
    assert job["_cdse_deferred"] == ["truecolor"]


def test_what_is_left_to_retry_follows_the_order_of_the_work(tmp_path, monkeypatch):
    """The native index goes first: by the request's order, the picture was never retried."""
    client = provider(product(9), httpx.ReadTimeout("slow"))
    job, published, _ = run_job(tmp_path, monkeypatch, client, ["truecolor", "ndvi"])
    assert published == ["2026-10-26"]
    assert list(job["_cdse_retry"]) == ["truecolor"]


@pytest.mark.parametrize("durable", [True, False])
def test_a_job_that_downloads_nothing_says_why_for_each_index(tmp_path, monkeypatch, durable):
    asked_for = ["ndvi", "ndmi"]
    clouded = provider(scenes=[dict(scene(26, FIELD), aoi_cloud_pct=90)])
    job, *_ = run_job(tmp_path, monkeypatch, clouded, asked_for, durable=durable)
    assert job["status"] == "failed"
    assert job["cdse_failed"] == dict.fromkeys(asked_for, "cdse_no_eligible_scene")
    assert not job.get("_cdse_retry"), "there was an answer: asking again is another day's work"
    for reason, again in (("timeout", dict.fromkeys(asked_for, 0.0)), ("bad_response", {})):
        down = provider()
        down.search_scenes.side_effect = cdse_client.CdseCatalogError(reason)
        job, *_ = run_job(tmp_path, monkeypatch, down, asked_for, durable=durable)
        assert (job["status"], job["cdse_failed"]) == (
            "failed",
            dict.fromkeys(asked_for, "CdseCatalogError"),
        )
        if durable:  # only a durable job is taken up again
            assert job["_cdse_retry"] == again


@pytest.mark.asyncio
async def test_providers_preserve_footprint_for_single_scene_selection(monkeypatch):
    features = [
        {
            "id": str(day),
            "geometry": geometry,
            "bbox": FIELD,
            "properties": {"datetime": f"2026-10-{day}T08:00:00Z", "eo:cloud_cover": 1},
        }
        for day, geometry in [(26, mapping(box(44, 15, 44.01, 16))), (24, GEOM)]
    ]
    client = Mock()
    client.search_scenes.return_value = features
    monkeypatch.setattr(cdse_client, "get_client", lambda: client)
    monkeypatch.setattr(stac_search, "stac_query", AsyncMock(return_value={"features": features}))
    for search in [stac_search.stac_search_cdse, stac_search.stac_search_element84]:
        result = await search(FIELD, "2026-10-24", "2026-10-26", 30, 10)
        candidates = sp.coverage_candidates(result["items"], bbox=FIELD)
        assert [x["item_id"] for x in candidates] == ["24"]


def test_history_gives_no_slot_to_a_corner():
    corner = scene("12", geometry=mapping(box(43, 14, 44.02, 17)))
    whole = dict(scene("10", geometry=mapping(box(43, 14, 46, 17))), aoi_cloud_pct=30)
    other = dict(scene("25", [43, 14, 46, 17]), aoi_cloud_pct=40)

    def month(items, limit=2, **field):
        picked = sp.select_backfill_scenes_by_policy(items, max_cloud_pct=50, limit=limit, **field)
        return [item["id"] for item in picked]

    # Judged by its cloud alone, the clear corner wins and keeps out the whole image beside it.
    assert month([corner, whole, other]) == ["12", "25"]
    for field in ({"geometry": GEOM}, {"bbox": FIELD}):
        assert month([corner, whole, other], **field) == ["10", "25"]
        assert month([corner], **field) == []
    # Two halves of a day are two scenes, and one stored image comes from one of them.
    halves = [scene("12", [44, 15, 44.5, 16]), dict(scene("12", [44.5, 15, 45, 16]), id="right")]
    assert month(halves, bbox=FIELD) == []
    # A scene that does not say where it is can still be tried, also beside a clouded one.
    clouded = dict(whole, aoi_cloud_pct=90)
    assert month([scene("12"), clouded], bbox=FIELD) == ["12"]


def test_landsat_history_is_judged_by_the_outline_not_its_bounding_box():
    """A Landsat path is tilted: two scenes of one bounding box need not both show the field."""
    from stac_search import landsat_unique_payload

    def thermal(day, outline, cloud):
        band = {"data_type": "uint16", "scale": 0.00341802, "offset": 149, "nodata": 0}
        band |= {"unit": "kelvin", "spatial_resolution": 30}
        checksum = "1220" + "0" * 64
        assets = {
            "lwir11": {"href": "https://x/st.tif", "raster:bands": [band]},
            "qa_pixel": {"href": "https://x/qa.tif", "raster:bands": [{"data_type": "uint16"}]},
        }
        for asset in assets.values():
            asset["file:checksum"] = checksum
        properties = {"datetime": f"2026-10-{day}T07:00:00Z", "eo:cloud_cover": cloud}
        found = {"id": day, "collection": "landsat-c2-l2", "bbox": [43, 14, 46, 17]}
        return landsat_unique_payload(
            found | {"geometry": mapping(outline), "properties": properties, "assets": assets}
        )

    corner = thermal("12", box(43, 14, 44.02, 17), 1)
    whole = thermal("10", box(43, 14, 46, 17), 20)
    assert corner["bbox"] == whole["bbox"]
    judged = [
        [item["item_id"] for item in sp.coverage_candidates(items, geometry=GEOM)]
        for items in ([corner, whole], [corner])
    ]
    assert judged == [["10"], []]


def test_a_follow_up_waits_for_an_image_of_the_field():
    from datetime import UTC, datetime

    from follow_up_runtime import select_scene

    def item(day, west, east, cloud):
        found = dict(item_id=day, provider="cdse", cloud_cover_pct=cloud, cloud_cover_known=True)
        return dict(scene(day, geometry=mapping(box(west, 14, east, 17))), **found)

    window = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 31, tzinfo=UTC)
    corner, whole = item("26", 43, 44.02, 0), item("24", 43, 46, 20)
    earlier, clearer = item("20", 43, 46, 10), item("28", 43, 46, 5)
    newest = item("30", 43, 46, 12)
    assert select_scene([earlier, whole, clearer, newest], *window, GEOM)["item_id"] == "28"
    assert select_scene([corner, whole], *window, GEOM)["item_id"] == "24"
    assert select_scene([corner, "not a scene"], *window, GEOM) is None
    # A whole scene refused for its cloud does not hide one whose outline is not told.
    silent = {**item("22", 43, 46, 5), "geometry": None, "bbox": None}
    assert select_scene([item("24", 43, 46, 90), silent], *window, GEOM)["item_id"] == "22"
