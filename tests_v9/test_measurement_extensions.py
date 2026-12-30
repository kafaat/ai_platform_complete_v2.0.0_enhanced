"""Additional field calculations share the approved facts and tolerate missing station channels."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from api import measurement_science as science
from core.canonical_field_state import DecisionScopeMismatch

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def sources(unit, *values):
    return {"source": "owner", "unit": unit, "values": {"sources": [{"value": v} for v in values]}}


async def run(observed, enabled=None):
    scope = SimpleNamespace(field_id="f", season_id="s")
    inputs = SimpleNamespace(scope=scope, enabled_ids=enabled, sowing_date=None)
    facts = {**vars(scope), "facts_id": "abc", "observed": observed}
    assessment = await science.scientific_assessment(None, inputs, facts, {}, datetime.now(UTC), [])
    assert assessment["decision_authority"] == "none" and not assessment["calibrated"]
    assert assessment["facts_id"] == "abc"
    return {a["engine"]: a for a in assessment["analyses"]}


def output(result, key):
    return {o["key"]: o["value"] for o in result[key]["outputs"]}


@pytest.mark.parametrize(
    ("ec", "expected"),
    [
        (0, "منخفضة"),
        (0.69, "منخفضة"),
        (0.7, "طفيفة إلى متوسطة"),
        (3, "طفيفة إلى متوسطة"),
        (3.01, "شديدة"),
    ],
)
async def test_fao29_highest_ec_without_mixing(ec, expected):
    rows = await run({"I3": sources("dS/m", 0, ec), "I4": sources("-", 6.5, 8.4)})
    assert rows["station_et0"]["status"] == "missing"
    assert output(rows, "water_ec") == dict(sources=2, minimum=0, maximum=ec, screening=expected)
    assert output(rows, "water_ph")["screening"] == "ضمن المجال المعتاد"


@pytest.mark.parametrize("invalid", [True, None, -1, float("inf"), float("nan"), "3", {}])
async def test_invalid_source_does_not_hide_other_analyses(invalid):
    rows = await run(
        {
            "I3": sources("dS/m", 0.2, invalid),
            "I4": sources("-", 8.41),
            "I2": {"unit": "bar", "source": "auto", "values": {"value": 1}},
        }
    )
    assert rows["water_ec"]["status"] == "invalid"
    assert output(rows, "water_ph")["screening"] == "مراجعة مصدر خارج المجال"
    assert output(rows, "pressure_head") == {"pressure_head_m": 10.197}


async def test_no_mixed_sample_yield_or_fake_calibration():
    sample = {"unit": "kg", "source": "manual", "values": {"wet_kg": 4, "dry_kg": 3}}
    observed = {
        "G2": sample,
        "G3": {"unit": "m2", "source": "manual", "values": {"value": 6}},
        "I2": {"unit": "bar", "source": "auto", "values": {"value": 1}},
        "I3": sources("dS/m", 0.7),
    }
    rows = await run(observed, {"yield"})
    assert output(rows, "sample_balance") == dict(lost_kg=1, water_pct=25, dry_pct=75)
    assert rows["sample_balance"]["inputs"] == ["G2"]
    assert rows["water_ec"]["status"] == rows["pressure_head"]["status"] == "disabled"
    sample["values"]["moisture_pct"] = 35
    rows = await run(observed)
    assert rows["sample_balance"]["status"] == "invalid"
    assert rows["pressure_head"]["status"] == "available"


async def test_scope_errors_propagate_and_bad_math_is_local(monkeypatch):
    def fail(observed):
        raise ArithmeticError()

    monkeypatch.setattr(science, "_soil", fail)
    rows = await run({"I3": sources("dS/m", 1.1)})
    assert rows["soil_water_capacity"]["status"] == "invalid"
    assert rows["water_ec"]["status"] == "available"

    def reject(observed):
        raise DecisionScopeMismatch("wrong_scope")

    monkeypatch.setattr(science, "_soil", reject)
    with pytest.raises(DecisionScopeMismatch):
        await run({})
