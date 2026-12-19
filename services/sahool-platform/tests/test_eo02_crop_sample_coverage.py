"""EO-02. Exercise the same inventory and raster callback contract as the market route."""

import asyncio
from datetime import date

import pytest
from core.engines.crop_classification_readiness import measure_coverage, qualified_days


def _point(day=1):
    return {
        "datetime": f"2025-01-{day:02d}",
        "mean": 0.6,
        "geometry_revision": 5,
        "valid_pixel_ratio": 0.7,
        "coverage_ratio": 0.7,
        "cloud_pct": 30,
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"mean": float("nan")},
        {"mean": True},
        {"coverage_ratio": 0.69},
        {"valid_pixel_ratio": None},
        {"cloud_pct": 31},
        {"geometry_revision": 4},
        {"datetime": "bad"},
        {"datetime": "2025-01-08"},
        {"datetime": "2024-12-31"},
    ],
)
def test_reject_bad_days_and_duplicates(bad):
    points = [_point(), _point(), {**_point(2), **bad}]
    assert qualified_days(points, 5, date(2025, 1, 1), date(2025, 1, 7)) == 1


def _run(counts):
    rows = [
        dict(
            field_id=f"{crop}-{i}",
            crop=crop,
            sowing_date=date(2025, 1, 1),
            season_end=date(2025, 1, 20),
            revision=5,
        )
        for crop in ("wheat", "barley", "rice")
        for i in range(len(counts))
    ]

    async def read(field, *, tenant_id, index, timeout_s):
        assert tenant_id == "tenant-a" and index == "ndvi" and timeout_s > 0
        n = counts[int(field.split("-")[1])]
        return None if n is None else [_point(i + 1) for i in range(n)]

    return asyncio.run(measure_coverage("zone", "tenant-a", rows, read, str.lower))


def test_average_cannot_mask_missing_fields():
    result = _run([12, 0] * 15)
    assert result["avg_temporal_scenes"] == 6
    assert result["qualified_fields_by_crop"]["wheat"] == 15
    assert not result["data_ready"]


def test_sufficient_subset_does_not_authorise_operational_model():
    result = _run([6] * 30 + [0] * 10)
    assert result["data_ready"] and result["scan_complete"]
    assert not result["can_classify"] and not result["model_ready"]


def test_partial_outage_blocks_ready_even_if_enough_rows():
    result = _run([6] * 30 + [None])
    assert not result["scan_complete"] and not result["data_ready"]
    assert result["fields_scanned"] == 90
    assert result["blockers"]
