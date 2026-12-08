"""The water KPI must retain modeled rain provenance when the owner vocabulary grows."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))
from api import water_efficiency  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "source, rain, archived",
    [
        ("model_archive", 2, True),
        ("model_archive", 0, True),
        ("reanalysis", 2, True),
        ("observed", 2, True),
        ("station_observed", 2, False),
        ("field_measured", 2, False),
    ],
)
def test_recorded_rain_keeps_measurement_boundary(monkeypatch, source, rain, archived):
    # The source branch predates v304; exercise the current main's additive owner vocabulary
    # until the coordinated carrier is updated. Do not admit a source in production here.
    monkeypatch.setattr(
        water_efficiency,
        "RAIN_SOURCES_RECORDED",
        water_efficiency.RAIN_SOURCES_RECORDED | {"model_archive"},
    )
    day = {"etc_mm": 5, "irrigation_mm": 5, "decision": "auto:daily_balance"}
    result = water_efficiency.compute_water_efficiency(
        [
            {**day, "ledger_date": "2026-11-01", "rain_source": "station_observed", "rain_mm": 0},
            {**day, "ledger_date": "2026-11-02", "rain_source": source, "rain_mm": rain},
        ],
        date_from="2026-11-01",
        date_to="2026-11-02",
    )
    assert result["status"] == "ok"
    assert result["calibrated"] is False
    assert result["supplied_mm_total"] == 10 + rain
    assert ("لا قياساً حقلياً" in result["note_ar"]) is archived


@pytest.mark.parametrize("source", ["forecast", "unregistered_source"])
def test_unrecorded_source_still_withholds_kpi(source):
    result = water_efficiency.compute_water_efficiency(
        [{"etc_mm": 5, "irrigation_mm": 5, "rain_mm": 2, "rain_source": source}]
    )
    assert result["status"] == "needs_data"
    assert result["water_use_efficiency"] is None
    assert result["supplied_mm_total"] is None
