"""Offline cross-checks, synthetic capacity telemetry and concurrent season replay."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from statistics import quantiles

import pytest
from api.farmland_review import Observation, compare
from test_farmland_review import AT, fixture
from test_w3_boq import design, model


@pytest.mark.parametrize("rate", ["0", "0.05", "0.125"])
@pytest.mark.parametrize("years", [1, 2, 5, 6, 11])
def test_discounted_cost_vs_fixed_cash_flow_reference(rate, years):
    """Fixed YER cash flows. Equipment lasts 10 years, common earthworks 5."""
    cash = design(50)
    cash["shared_unit_rates"][0].update(unit_price=10, service_life_years=5)
    cash.update(horizon_years=years, discount_rate=float(rate))
    results = model(cash).evaluate()
    q = 1 / (1 + Decimal(rate))
    annuity = Decimal(years) if rate == "0" else (1 - q**years) / Decimal(rate)
    # Independent closed form with explicitly enumerated renewal boundaries through year 11.
    reference = {}
    for source, equipment, annual in [("grid", 100, 210), ("diesel", 200, 310), ("solar", 400, 10)]:
        total = 500 + equipment + annual * annuity
        if years > 5:
            total += 500 * q**5
        if years > 10:
            total += (500 + equipment) * q**10
        reference[source] = total
    assert {row["source"] for row in results["options"]} == set(reference)
    for row in results["options"]:
        assert abs(Decimal(str(row["discounted_cost"])) - reference[row["source"]]) <= Decimal(
            "0.000001"
        )


@pytest.mark.parametrize("flow", ["9.999999", "10", "10.000001"])
@pytest.mark.parametrize("uncertainty", ["0", "0.000001"])
def test_meter_trace(flow, uncertainty):
    """Synthetic flow (m³/h) sampled twice over a fixed 100-hour annual duty."""
    args = fixture()
    obs = args["observation"]
    total = Decimal(0)
    for hours in (30, 70):
        total += Decimal(flow) * hours
    reading = Observation.model_validate(
        obs.model_dump()
        | dict(capacity_m3_per_year=total, uncertainty_m3_per_year=uncertainty)
    )
    for moment, value, expected in [
        (AT - timedelta(seconds=1), reading, "refer"),
        (AT, reading, "compare_only" if total - Decimal(uncertainty) >= 1000 else "refer"),
        (AT + timedelta(minutes=1), None, "refer"),
        (reading.expires, reading, "refer"),
    ]:
        result = compare(**(args | dict(observation=value, at=moment)))
        assert result["status"] == expected
        assert not result["production_accepted"] and not result["direct_execution_permitted"]
        if value is not None:
            assert result["synthetic"] is True


def _review(key):
    start = time.perf_counter()
    tenant, season = key
    args = fixture(tenant, season)
    obs = args["observation"]
    reading = Observation.model_validate(
        obs.model_dump() | dict(capacity_m3_per_year=1009 if season == "2024" else 1010)
    )
    result = compare(**(args | dict(observation=reading)))
    assert result["status"] == ("compare_only" if season == "2025" else "refer")
    assert result["scope"] == args["current"].model_dump()
    assert not result["direct_execution_permitted"]
    return result["review_digest"], 1000 * (time.perf_counter() - start)


def test_same_seasons_replayed_by_four_workers():
    keys = [(tenant, season) for tenant in range(200) for season in ("2024", "2025")]
    jobs = keys + keys[::-1]
    with ThreadPoolExecutor(max_workers=4) as pool:
        samples = list(pool.map(_review, jobs))
    receipts = [digest for digest, _ in samples]
    assert len(set(receipts)) == len(keys)
    assert receipts == receipts[::-1]
    metrics = os.environ.get("W6_REVIEW_METRICS")
    if metrics:
        p95 = quantiles([t for _, t in samples], n=100, method="inclusive")[94]
        Path(metrics).write_text(
            json.dumps(
                dict(
                    samples=len(samples),
                    p95_ms=p95,
                    threads=4,
                    synthetic=True,
                    unique=len(set(receipts)),
                    errors=0,
                ),
                indent=2,
            )
        )
