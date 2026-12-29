"""Contract from the raster facade, through the auth-scoped context pack, to the zoning tool."""

from datetime import date, timedelta

import pytest
from api.routers import field_ai_context as ctx

from services.ai_agronomist.runtime_evidence import zoning_evidence_context

DAY = date.today().isoformat()
GRID = [[0.2, None], [0.6, 0.7]]
IDENTITY = {
    "rows": 2,
    "cols": 2,
    "crs": "EPSG:4326",
    "transform": [0.01, 0, 44.0, 0, -0.01, 16.0],
    "geometry_revision": 8,
}
BBOX = [44.0, 15.98, 44.02, 16.0]


def install(monkeypatch, *, change=None, absent=()):
    calls = []

    async def dates(field_id, *, tenant_id, index, limit):
        assert (field_id, tenant_id) == ("wheat", "tenant")
        return {"dates": [{"date": DAY, "has_cog": index not in absent}]}

    async def grid(field_id, *, tenant_id, index, date, grid, timeout_s):
        calls.append((index, date))
        assert field_id == "wheat" and tenant_id == "tenant" and grid == 16
        payload = {
            "field_id": field_id,
            "real_data": True,
            "index": index,
            "date": DAY,
            "bbox": BBOX,
            "grid": GRID,
            "grid_identity": IDENTITY,
            "valid_pixel_ratio": 0.8,
            "indicator_product": {
                "quality_gate_passed": True,
                "estimated": False,
                "field_id": field_id,
                "index": index,
                "source": "raster-service",
                "real_data": True,
                "provenance": {"scene_id": "S2-scene", "acquisition_datetime": DAY},
            },
        }
        if change:
            change(index, payload)
        return payload

    monkeypatch.setattr(ctx, "get_available_dates", dates)
    monkeypatch.setattr(ctx, "get_indicator_grid", grid)
    return calls


@pytest.mark.asyncio
async def test_observed_zoning_grids_reach_runtime_with_per_product_identity(monkeypatch):
    calls = install(monkeypatch)
    timeline, warning = await ctx._optional_imagery_timeline("wheat", "tenant", 30)
    assert warning is None
    assert sorted(calls) == sorted(
        [("ndvi", "latest"), ("ndmi", DAY), ("reci", DAY), ("msavi", DAY)]
    )
    pack = zoning_evidence_context({"imagery_timeline": timeline})
    assert set(pack["grid_metadata"]) == {"ndmi", "reci", "msavi", "ndvi"}
    for index, meta in pack["grid_metadata"].items():
        assert pack[f"{index}_grid"] == GRID
        assert meta == {
            "grid_identity": IDENTITY,
            "bbox": BBOX,
            "scene_id": "S2-scene",
            "acquisition_date": DAY,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken", ["field", "index", "scene", "day", "affine", "quality", "identity", "offline"]
)
async def test_unusable_layer_is_omitted_without_losing_master_or_other_grid(monkeypatch, broken):
    def change(index, payload):
        if index != "ndmi":
            return
        if broken == "field":
            payload["field_id"] = "other-field"
        elif broken == "index":
            payload["index"] = "ndre"
        elif broken == "scene":
            payload["indicator_product"]["provenance"]["scene_id"] = "S2-other"
        elif broken == "day":
            # Use the module's scene anchor: CI may cross midnight before this case runs.
            payload["indicator_product"]["provenance"]["acquisition_datetime"] = (
                date.fromisoformat(DAY) - timedelta(days=1)
            ).isoformat()
        elif broken == "affine":
            payload["grid_identity"] = {**IDENTITY, "transform": [0.01, 0, 44.1, 0, -0.01, 16]}
        elif broken == "quality":
            payload["indicator_product"]["quality_gate_passed"] = False
        elif broken == "identity":
            del payload["grid_identity"]
        else:
            raise TimeoutError()

    calls = install(monkeypatch, change=change, absent={"reci"})
    timeline, warn = await ctx._optional_imagery_timeline("wheat", "tenant", 30)
    assert "ndmi_grid" in warn
    assert all(index != "reci" for index, day in calls)
    pack = zoning_evidence_context(
        {"imagery_timeline": timeline, "ndmi_grid": [["other"]], "grid_metadata": {"ndmi": {}}}
    )
    assert set(pack["grid_metadata"]) == {"ndvi", "msavi"}
    assert "ndmi_grid" not in pack and "reci_grid" not in pack


@pytest.mark.asyncio
async def test_missing_ndvi_quality_gate_prevents_auxiliary_reads(monkeypatch):
    calls = install(monkeypatch, change=lambda i, p: p.pop("indicator_product"))
    timeline, warn = await ctx._optional_imagery_timeline("wheat", "tenant", 30)
    assert "ndvi_grid" in warn
    assert calls == [("ndvi", "latest")]
    assert "grid_metadata" not in timeline and "ndvi_grid" not in timeline


@pytest.mark.asyncio
async def test_raster_reader_to_zoning_pack_keeps_real_affine_and_distinct_values(
    monkeypatch, tmp_path
):
    from pathlib import Path
    from types import SimpleNamespace

    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "services/raster-service"))
    import layer_lookup

    names = ["ndvi", "ndmi", "msavi", "reci"]
    for i, name in enumerate(names):
        # Small test GeoTIFF, read through the same COG reader as indicator-grid.
        with rasterio.open(
            tmp_path / f"{name}.tif",
            "w",
            driver="GTiff",
            width=4,
            height=3,
            count=1,
            crs="EPSG:4326",
            dtype="float32",
            transform=from_origin(44, 16, 0.01, 0.01),
        ) as dst:
            dst.write(np.full((3, 4), 0.1 * (i + 1), dtype="float32"), 1)

    async def grid(field_id, *, tenant_id, index, date, grid, timeout_s):
        assert field_id == "wheat" and tenant_id == "tenant"
        layer = {
            "field_id": field_id,
            "cog_url": str(tmp_path / f"{index}.tif"),
            "scene_id": "observed-scene",
            "acquisition_date": DAY,
            "geometry_revision": 2,
            "valid_pixel_ratio": 1.0,
            "field_coverage": {"valid_pixel_ratio": 1.0},
            "cloud_pct": 0.0,
        }
        return layer_lookup.grid_from_cog(
            layer, index, DAY, grid, SimpleNamespace(to_gdal_path=str)
        )

    install(monkeypatch)
    monkeypatch.setattr(ctx, "get_indicator_grid", grid)
    timeline, warn = await ctx._optional_imagery_timeline("wheat", "tenant", 30)
    assert warn is None
    observed = zoning_evidence_context({"imagery_timeline": timeline})
    for i, name in enumerate(names):
        assert observed[f"{name}_grid"][1][2] == pytest.approx(0.1 * (i + 1))
        meta = observed["grid_metadata"][name]
        assert meta["scene_id"] == "observed-scene"
        assert meta["bbox"] == [44, 15.97, 44.04, 16]
        assert meta["grid_identity"] == {
            "rows": 3,
            "cols": 4,
            "crs": "EPSG:4326",
            "geometry_revision": 2,
            "transform": [0.01, 0, 44, 0, -0.01, 16],
        }


@pytest.mark.asyncio
async def test_no_zones_are_drawn_from_an_image_raster_refused(monkeypatch):
    def refuse(index, payload):
        payload["indicator_product"]["quality_gate_passed"] = index != "ndmi"

    install(monkeypatch, change=refuse)
    timeline, _ = await ctx._optional_imagery_timeline("wheat", "tenant", 30)
    pack = zoning_evidence_context({"imagery_timeline": timeline})
    assert "ndvi_grid" in pack and "ndmi_grid" not in pack
    # And at the source, for every reader of the grid.
    from api.raster_service_client import indicator_grid_from_payload

    seen = {"real_data": True, "grid": GRID, "indicator_product": {"quality_gate_passed": True}}
    assert indicator_grid_from_payload(seen)[0] == GRID
    seen["indicator_product"]["quality_gate_passed"] = False
    assert indicator_grid_from_payload(seen) == (None, None)


@pytest.mark.asyncio
async def test_the_spectral_state_takes_nothing_from_an_image_raster_refused(monkeypatch):
    from api import canonical_spectral_state, raster_service_client

    refused = set()

    async def grid(field_id, *, tenant_id, index, date, timeout_s):
        return {
            "real_data": True,
            "field_id": field_id,
            "stats": {"mean": 0.4},
            "date": DAY,
            "indicator_product": {
                "quality_gate_passed": index not in refused,
                "provenance": {"scene_id": "S2-scene"},
            },
        }

    monkeypatch.setattr(raster_service_client, "get_indicator_grid", grid)
    state = await canonical_spectral_state._resolve_server_spectral("wheat", "tenant")
    assert (state["ndvi"], state["ndmi"]) == (0.4, 0.4)
    refused.add("ndmi")
    state = await canonical_spectral_state._resolve_server_spectral("wheat", "tenant")
    assert (state["ndvi"], state["ndmi"]) == (0.4, None)
    refused.add("ndvi")
    assert await canonical_spectral_state._resolve_server_spectral("wheat", "tenant") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "taken"),
    [
        ({"date": "2026-12-29"}, True),
        ("2026-11-29", True),
        ({"date": "2026-12-28T08:01:02Z"}, True),
        ({"date": "2026-12-28T08:01:02.123+03:00"}, True),
        # Tomorrow is not an image, nor is a day that does not exist or a value that is no day.
        ({"date": "2026-12-30"}, False),
        ("2026-12-30T00:00:00Z", False),
        ({"date": "2026-12-32"}, False),
        ({"date": "2026-12-28T99:00:00Z"}, False),
        ({"date": "20261228"}, False),
        ({"date": 20261228}, False),
        ({"date": None}, False),
        ({}, False),
        (None, False),
    ],
)
async def test_the_timeline_takes_days_that_have_been(monkeypatch, row, taken):
    """A row that is none is left out and said, and costs the good rows beside it nothing."""

    class Today(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 29)

    async def dates(field_id, *, tenant_id, index, limit):
        return {"dates": [row, {"date": "2026-12-20"}, {"date": "2026-11-28"}]}

    async def no_grid(*args):
        return None, None, None

    monkeypatch.setattr(ctx, "date", Today)
    monkeypatch.setattr(ctx, "get_available_dates", dates)
    monkeypatch.setattr(ctx, "_optional_ndvi_grid", no_grid)
    timeline, warning = await ctx._optional_imagery_timeline("f-1", "t-1", 30)
    ndvi = timeline["per_indicator"]["ndvi"]
    assert ndvi["available"] and timeline["available"]
    assert ndvi["dates"] == ([row] if taken else []) + [{"date": "2026-12-20"}]
    assert timeline["unique_scene_dates"] == 1 + taken
    # The day before the window is old, not wrong: it is left out without a word.
    assert ("ndvi: rows_without_a_past_acquisition_day:1" in (warning or "")) is not taken


@pytest.mark.asyncio
async def test_the_timeline_says_how_many_rows_it_left_out(monkeypatch):
    async def dates(field_id, *, tenant_id, index, limit):
        return {"dates": [None, {"date": "soon"}, {"date": date.today().isoformat()}]}

    async def no_grid(*args):
        return None, None, None

    monkeypatch.setattr(ctx, "get_available_dates", dates)
    monkeypatch.setattr(ctx, "_optional_ndvi_grid", no_grid)
    timeline, warning = await ctx._optional_imagery_timeline("f-1", "t-1", 30)
    assert timeline["per_indicator"]["ndvi"]["total"] == 1
    assert "ndvi: rows_without_a_past_acquisition_day:2" in warning


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("anchor", "kept"),
    [
        ("2026-12-29", True),
        ("2026-11-29", True),
        ("2026-11-28", False),
        ("2026-12-30", False),
        (None, False),
    ],
)
async def test_the_newest_grid_is_of_a_day_of_the_window(monkeypatch, anchor, kept):
    """Both ends belong to it, and it stays the same though midnight passes while it is read."""

    class Midnight(date):
        read = 0

        @classmethod
        def today(cls):
            cls.read += 1
            return cls(2026, 12, 29 if cls.read == 1 else 30)

    monkeypatch.setattr(ctx, "date", Midnight)

    async def dates(field_id, *, tenant_id, index, limit):
        return {"dates": []}

    async def grid(field_id, tenant_id):
        return GRID, {"acquisition_date": anchor}, None

    async def no_grid(*args):
        return None, None, None

    monkeypatch.setattr(ctx, "get_available_dates", dates)
    monkeypatch.setattr(ctx, "_optional_ndvi_grid", grid)
    monkeypatch.setattr(ctx, "_optional_index_grid", no_grid)
    timeline, warning = await ctx._optional_imagery_timeline("wheat", "tenant", 30)
    assert (timeline["since"], timeline["until"]) == ("2026-11-29", "2026-12-29")
    assert (timeline.get("ndvi_grid") == GRID) is kept
    assert ("ndvi_grid_quality" in timeline) is kept  # it tells of that grid alone
    assert ("acquisition_outside_requested_window_or_unknown" in (warning or "")) is not kept


@pytest.mark.asyncio
async def test_timeline_admits_only_valid_past_or_current_calendar_days(monkeypatch):
    class FrozenDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 29)

    monkeypatch.setattr(ctx, "date", FrozenDate)

    async def dates(field_id, *, tenant_id, index, limit):
        assert (field_id, tenant_id, limit) == ("wheat", "tenant", 240)
        return {
            "dates": [
                {"date": 123},
                {"date": "2026-12-32"},
                {"date": "2026-12-30"},
                {"date": "2026-11-28"},
                {"date": "2026-12-29", "provider_scene": "private"},
                "2026-11-29",
                {"date": "2026-12-28T12:00:00Z"},
                {"date": "2026-12-28garbage"},
                {"date": "2026-12-28X12:00:00Z"},
                {"date": "2026-12-28t12:00:00Z"},
                {"date": "2026-12-28_12:00:00+00:00"},
                {"date": "2026-12-28 12:00:00"},
                {"date": "2026-12-28\u260312:00:00"},
            ]
            if index == "ndvi"
            else []
        }

    async def no_grid(*args):
        return None, None, None

    monkeypatch.setattr(ctx, "get_available_dates", dates)
    monkeypatch.setattr(ctx, "_optional_ndvi_grid", no_grid)
    timeline, warning = await ctx._optional_imagery_timeline("wheat", "tenant", 30)
    assert timeline["per_indicator"]["ndvi"]["available"] is True
    assert timeline["per_indicator"]["ndvi"]["dates"] == [
        {"date": "2026-12-29"},
        "2026-11-29",
        {"date": "2026-12-28T12:00:00Z"},
    ]
    assert timeline["total_dates"] == timeline["unique_scene_dates"] == 3
    assert timeline["available"] is True
    assert timeline["until"] == "2026-12-29"
    assert "ndvi: rows_without_a_past_acquisition_day:9" in warning
