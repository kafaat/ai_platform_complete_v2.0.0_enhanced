from datetime import date
from types import SimpleNamespace

import db_persist
import ndvi_revision
import pytest
from layer_lookup import find_field_layer, resolve_field_layer


def asset(acquired, **metadata):
    return {
        "field_id": "F",
        "index": "ndvi",
        "cog_url": "test.tif",
        "acquisition_date": acquired,
        **metadata,
    }


def pick(rows, day="latest"):
    return find_field_layer(rows, {"F": list(rows)}, "F", "ndvi", day)


@pytest.mark.parametrize("day", ["latest", "2026-10-01"])
def test_rank_acquisitions_by_instant_before_creation(day):
    early = asset("2026-10-01T23:20:00+08:00", created_at="2026-10-05T23:00:00Z")
    late = asset("2026-10-01T18:10:00Z")
    assert pick({"early": early, "late": late}, day) is late


def test_latest_excludes_invalid_and_missing_dates():
    good = asset("2026-09-30")
    invalid = {"bad": asset("nonsense"), "missing": asset(None)}
    assert pick({**invalid, "good": good}) is good
    assert pick(invalid) is None


@pytest.mark.parametrize(
    "metadata_a,metadata_b",
    [
        ({"quality_score": 0.3, "cloud_pct": 1}, {"quality_score": 0.8, "cloud_pct": 50}),
        ({"quality_score": None}, {"quality_score": 0}),
        ({"cloud_pct": 35}, {"cloud_pct": 0}),
        ({"created_at": "2026-10-03T01:00:00+08:00"}, {"created_at": "2026-10-02T22:30:00Z"}),
    ],
)
def test_day_only_uses_database_quality_cloud_creation_order(metadata_a, metadata_b):
    first = asset("2026-10-01T23:00:00Z", **metadata_a)
    second = asset(date(2026, 10, 1), **metadata_b)
    for rows in [{"a": first, "b": second}, {"b": second, "a": first}]:
        assert pick(rows) is second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mem_date,db_date,expected",
    [
        ("2026-10-02T00:30:00+03:00", "2026-10-02", "db"),
        # The store answers with an older day: the newer one in memory was withdrawn there. TEST_ONLY
        ("2026-10-01T23:30:00-03:00", "2026-10-01", "db"),
        ("not-a-date", "2026-10-01", "db"),
        ("not-a-date", None, None),
        ("2026-10-01T12:00:00Z", "2026-10-01", "db"),
    ],
)
async def test_resolve_latest_across_cache_and_database(monkeypatch, mem_date, db_date, expected):
    row = asset(db_date, quality_score=0.9, cog_url="db")

    async def fetch(*args, **kwargs):
        return row

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    mem = asset(mem_date, quality_score=0.5, cog_url="mem")
    layers = {"mem": mem}
    by_field = {"F": ["mem"]}
    for _ in range(2):
        result = await resolve_field_layer(
            "F",
            "ndvi",
            "latest",
            layers=layers,
            field_layers=by_field,
            tenant_getter=lambda: None,
            object_store_module=SimpleNamespace(exists_locally=lambda _: True),
            logger=None,
        )
        assert (result["cog_url"] if result else None) == expected


@pytest.mark.asyncio
async def test_date_only_row_compares_against_entire_newest_day(monkeypatch):
    # Selecting a single memory winner first discards the morning asset, which
    # has the highest quality when one candidate has no recorded capture time.
    morning = asset("2026-10-01T08:00:00Z", quality_score=0.95, cog_url="morning")
    evening = asset("2026-10-01T18:00:00Z", quality_score=0.5, cog_url="evening")
    dated = asset("2026-10-01", quality_score=0.8, cog_url="dated")
    assert pick({"morning": morning, "evening": evening, "dated": dated}) is morning

    # The store ranks its rows itself: a better score in memory does not overrule its choice. TEST_ONLY
    async def fetch(*args, **kwargs):
        return dated

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    layers = {"morning": morning, "evening": evening}
    result = await resolve_field_layer(
        "F",
        "ndvi",
        "latest",
        layers=layers,
        field_layers={"F": list(layers)},
        tenant_getter=lambda: None,
        object_store_module=SimpleNamespace(exists_locally=lambda _: True),
        logger=None,
    )
    assert result["cog_url"] == "dated"


@pytest.mark.asyncio
@pytest.mark.parametrize("held_day", ["2026-10-02T09:00:00Z", "2026-09-30T09:00:00Z"])
async def test_the_day_of_a_file_is_the_one_the_store_holds(monkeypatch, held_day):
    """A scene processed again with a corrected capture day keeps its file and moves its row."""
    held = asset(held_day, index="evi", tenant_id="t", cog_url="same", capture_datetime=held_day)

    async def fetch(*args, **kwargs):
        return asset("2026-10-01", index="evi", cog_url="same")

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    result = await resolve_field_layer(
        "F",
        "evi",
        "latest",
        layers={"held": held},
        field_layers={"F": ["held"]},
        tenant_getter=lambda: "t",
        object_store_module=SimpleNamespace(exists_locally=lambda _: True),
        logger=None,
    )
    assert result["acquisition_date"] == "2026-10-01" and "capture_datetime" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("index", ["ndvi", "evi"])
@pytest.mark.parametrize("day", ["latest", "2026-10-01"])
async def test_a_store_outage_cannot_authorize_cached_imagery(monkeypatch, index, day):
    other = asset("2026-09-01", index="ndre" if index == "ndvi" else "ndvi", asset_status="ready")
    foreign = asset("2026-10-01", index=index, tenant_id="other", asset_status="ready")
    older = asset("2026-09-30", index=index, tenant_id="t", asset_status="ready", cog_url="older")
    mine = asset("2026-10-01", index=index, tenant_id="t", quality_score=99, cog_url="mine")
    answers, asked = [], []

    async def fetch(*args, **kwargs):
        assert kwargs["required"]
        asked.append(args[2])
        answer = answers.pop(0)
        if answer == "offline":
            raise ConnectionError("unavailable")
        if answer == "none" and kwargs.get("confirm_absence"):
            raise ndvi_revision.NoReadyNativeAsset
        return answer if isinstance(answer, dict) else None

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test")
    layers = {"mine": mine, "older": older, "other": other, "foreign": foreign}
    by_field = {"F": list(layers)}

    async def resolve():
        return await resolve_field_layer(
            "F",
            index,
            day,
            layers=layers,
            field_layers=by_field,
            tenant_getter=lambda: "t",
            object_store_module=SimpleNamespace(exists_locally=lambda uri: uri != "gone"),
            logger=None,
        )

    row = asset("2026-10-01", index=index, quality_score=1, asset_status="ready", cog_url="mine")
    row["geometry_revision"], mine["source_format"] = 3, "maker"
    answers[:] = [
        row,
        "offline",
        {**row, "cog_url": "new"},
        {**row, "cog_url": "gone"},
        "none",
        None,
    ]
    same = await resolve()  # the store names this very file
    assert (same["cog_url"], same["quality_score"], same["geometry_revision"]) == ("mine", 1, 3)
    assert "source_format" not in same, "the same answer on every worker"
    with pytest.raises(ConnectionError):
        await resolve()
    assert mine.get("asset_status") != "stale"
    assert (await resolve())["cog_url"] == "new"
    missing = await resolve()
    assert missing["cog_url"] == "gone" and missing["image_unreadable"]
    assert await resolve() is None, "none is an answer"
    left = await resolve()
    # Withdrawn copies stay withdrawn; a question about one day says nothing of the others.
    assert mine["asset_status"] == "stale" and left is None
    assert older["asset_status"] == ("stale" if day == "latest" else "ready")
    assert other["asset_status"] == foreign["asset_status"] == "ready"
    assert len(asked) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [True, False])
async def test_an_image_without_a_capture_day_is_no_image_not_an_outage(monkeypatch, stored):
    """Rows older than the capture day hold none. Asking again would never change that."""
    held = asset("2026-10-01", index="evi", tenant_id="t", cog_url="held")

    async def fetch(*args, **kwargs):
        return asset(None, index="evi", cog_url="undated", asset_status="ready")

    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test" if stored else "")
    assert await _asker(monkeypatch, fetch, {"held": held}, {"F": ["held"]})() is None


def _asker(monkeypatch, answer, layers, by_field, index="evi", day="latest"):
    monkeypatch.setattr(db_persist, "fetch_latest_asset", answer)
    return lambda: resolve_field_layer(
        "F",
        index,
        day,
        layers=layers,
        field_layers=by_field,
        tenant_getter=lambda: "t",
        object_store_module=SimpleNamespace(exists_locally=lambda _: True),
        logger=None,
    )


@pytest.mark.asyncio
async def test_the_worker_that_made_an_image_answers_as_every_other(monkeypatch):
    """Readers hash the answer, and compare the images of one scene by their day: a source or an
    hour that only the maker remembers would make another observation of the same image. What the
    store has cleared (here the mask) does not come back from memory either."""
    said = {"index": "evi", "cog_url": "same", "asset_status": "ready"}
    made = asset("2026-10-01T07:31:00Z", source_format="sentinel2_l2a", qa_mask_version="m", **said)

    async def fetch(*args, **kwargs):
        return asset("2026-10-01", quality_score=0.9, created_at="2026-10-02T00:00:00Z", **said)

    elsewhere = await _asker(monkeypatch, fetch, {}, {})()
    ask = _asker(monkeypatch, fetch, {"made": made}, {"F": ["made"]})
    for read in range(3):
        assert await ask() == elsewhere, read
    assert elsewhere["quality_score"] == 0.9 and elsewhere["qa_mask_version"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("day,answer", [("latest", "older"), ("2026-10-02", "none")])
async def test_an_image_published_while_the_store_is_asked_is_not_withdrawn(
    monkeypatch, day, answer
):
    held = asset("2026-10-01", index="evi", tenant_id="t", cog_url="held")
    held["acquisition_date"] = "2026-10-01" if day == "latest" else day
    fresh = asset("2026-10-02", index="evi", tenant_id="t", cog_url="fresh", asset_status="ready")
    layers, by_field = {"held": held}, {"F": ["held"]}

    async def fetch(*args, **kwargs):
        layers["fresh"] = fresh
        by_field["F"].append("fresh")
        if answer == "none":
            raise ndvi_revision.NoReadyNativeAsset
        return asset("2026-10-01", index="evi", cog_url="held")

    await _asker(monkeypatch, fetch, layers, by_field, day=day)()
    assert fresh["asset_status"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm,left", [("a/1", "stale"), ("a/2", "ready")])
async def test_only_the_same_product_is_replaced(monkeypatch, algorithm, left):
    same = {"index": "evi", "scene_id": "s", "geometry_revision": 3, "asset_status": "ready"}
    held = asset("2026-10-01", cog_url="before", algorithm_version=algorithm, **same)

    async def fetch(*args, **kwargs):
        return asset("2026-10-01", cog_url="after", algorithm_version="a/1", **same)

    found = await _asker(monkeypatch, fetch, {"held": held}, {"F": ["held"]})()
    assert (found["cog_url"], held["asset_status"]) == ("after", left)


@pytest.mark.parametrize(
    "metadata",
    [
        {"asset_status": "stale"},
        {"asset_status": "failed"},
        {"asset_status": "pending"},
        {"valid_pixel_ratio": 0.0},
        {"valid_pixel_ratio": -0.1},
        {"valid_pixel_ratio": "NaN"},
    ],
)
def test_unavailable_cache_asset_cannot_hide_prior_valid_day_or_fill_exact_date(metadata):
    prior = asset("2026-10-01", asset_status="ready", valid_pixel_ratio=0.25)
    rows = {"prior": prior, "bad": asset("2026-10-02", **metadata)}
    assert pick(rows) is prior
    assert pick(rows, "2026-10-02") is None


@pytest.mark.parametrize("metadata", [{}, {"asset_status": None, "valid_pixel_ratio": None}])
def test_legacy_unknown_status_and_validity_remain_readable(metadata):
    row = asset("2026-10-02", **metadata)
    assert pick({"legacy": row}, "2026-10-02") is row


@pytest.mark.asyncio
async def test_exact_date_skips_stale_memory_and_rehydrates_ready_asset(monkeypatch):
    stale = asset("2026-10-02T06:00:00Z", asset_status="stale", cog_url="stale")
    calls = []

    async def fetch(field, index, day, tenant_id):
        calls.append((field, index, day, tenant_id))
        return asset(day, asset_status="ready", valid_pixel_ratio=0.6, cog_url="ready")

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    selected = await resolve_field_layer(
        "F",
        "ndvi",
        "2026-10-02",
        layers={"stale": stale},
        field_layers={"F": ["stale"]},
        tenant_getter=lambda: "tenant",
        object_store_module=SimpleNamespace(exists_locally=lambda _: True),
        logger=None,
    )
    assert selected["cog_url"] == "ready"
    assert calls == [("F", "ndvi", "2026-10-02", "tenant")]
