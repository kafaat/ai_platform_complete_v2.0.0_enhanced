"""Verify QA is applied before selection and aggregation, not after latest=1."""

import pytest
from fastapi import HTTPException
from raster_indicator_product import from_grid_response
from raster_validated_product import ProvenanceRecord
from routers import fields


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["gate", "missing_pixels", "scene", "mean", "coverage", "identity", "cloud"])
async def test_validation_can_continue_to_older_observation(monkeypatch, failure):
    seen = []

    async def allow(field):
        assert field == "f"

    async def grid(field, index, day, size):
        seen.append(day)
        row = dict(field_id=field, index=index, date=day, real_data=True,
                   stats={"mean": 0.0}, valid_pixel_ratio=0.8, coverage_ratio=1.0)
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
        row["indicator_product"] = from_grid_response(row, provenance=ProvenanceRecord(scene_id=scene))
        return row

    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(fields, "_real_field_grid", grid)

    async def get(dates, **kw):
        return await fields.field_timeseries("f", index="ndvi", dates=dates, grid=16,
                                             validated_ndvi=True, **kw)

    days = "2026-01-01,2026-01-02,2026-01-03"
    latest = await get(days, latest=1)
    assert seen == ["2026-01-03", "2026-01-02"]
    point, = latest["points"]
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
        await fields.field_timeseries("f", index="ndmi", dates="2026-01-03", grid=16,
                                      validated_ndvi=True)
    assert e.value.status_code == 422
