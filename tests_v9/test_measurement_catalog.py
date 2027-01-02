"""The same typed measurement contract is used on entry, audit replay and fact projection."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
_PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

from core import sensor_intake as m  # noqa: E402

from shared.contracts.soil.moisture_policy import DYNAMIC_PROPERTY_TTL_S  # noqa: E402

NOW = datetime(2026, 9, 12, 11, 30, tzinfo=UTC)
REF = "محطة-01/2026:09:12"
OWNED = {"O1", "O2", "O5", "P1", "S3", "S4", "S7", "S8", "I3", "I4", "L3"}
SAMPLES = {
    "C1": {"min": -1, "max": 21},
    "C2": {"value": 100},
    "C3": {"value": 2},
    "C4": {"value": 15.4},
    "C5": {"value": 0},
    "C6": {"value": 95},
    "C8": {"value": 0},
    "S1": {"value": 23.4},
    "S2": {"value": 26},
    "S5": {"value": 1.74},
    "S6": {"n": 90, "p": 40, "k": 0},
    "S9": {"value": 70},
    "S10": {"value": 12},
    "R1": {"value": -0.9},
    "R2": {"value": 0.95},
    "R3": {"value": 0},
    "R4": {"variant": "MSAVI", "value": 0.81},
    "R5": {"value": 0.1},
    "R6": {"vv": -12, "vh": -20, "terrain_correction": "applied"},
    "R7": {"value": -0.11},
    "R8a": {"value": 0.7},
    "R8b": {"value": 0.3},
    "R9": {"value": 31.6},
    "R10": {"value": 4.8},
    "P2": {"value": 14},
    "P3": {"value": 45.2},
    "P4": {"value": 2.77},
    "P5": {"height_cm": 10, "density_m2": 2.5},
    "I1": {"value": 5.71},
    "I2": {"value": 2},
    "I5": {"value": 43},
    "I6": {"value": "solar"},
    "I7": {"value": 32},
    "I8": {"value": 17.8},
    "O3": {"operation": "planting", "kg": 8.2, "litres": 0},
    "O4": {"value": "rotation"},
    "G1": {"value": 0},
    "G2": {"wet_kg": 20, "dry_kg": 15},
    "G3": {"value": 150},
    "M1": {"value": 100, "currency": "YER", "basis": "kg"},
    "M2": {"value": 200, "currency": "USD", "basis": "t"},
    "E1": {"value": 16.52},
    "E2": {"value": 7},
    "E3": {"value": 12},
    "E4": {"value": 80},
    "E5": {"value": 24},
    "L1": {"value": "blocked"},
    "L2": {"workers": 3, "machines": 0},
    "FK1": {"lat": 15.27, "lon": 44.26, "observation": "dry"},
}


def test_catalog_is_a_detached_projection_of_the_matrix_and_preserves_scope():
    matrix = {r["id"]: r for r in m.load_matrix()}
    rows = {r["code"]: r for r in json.loads(json.dumps(m.measurement_catalog(), allow_nan=False))}
    assert len(rows) == 51
    assert (
        matrix.keys() - OWNED == rows.keys() == m.MEASUREMENT_CODES == SAMPLES.keys() | {"C7", "M3"}
    )
    for code, spec in rows.items():
        assert matrix[code].items() <= spec.items()
        assert spec["max_age_seconds"] > 0
        assert all(part["label_ar"] and part["unit"] for part in spec["components"])
    assert rows["R8b"]["usage"] == "district_context"
    assert rows["R8a"]["usage"] == "field"
    assert rows["FK1"]["usage"] == "spatial_prior"
    assert rows["S1"]["max_age_seconds"] == rows["S2"]["max_age_seconds"] == DYNAMIC_PROPERTY_TTL_S
    assert rows["C7"]["derived_from"] == "C1"
    assert rows["M3"]["derived_from"] == "M1"
    m.load_matrix()[0]["name_ar"] = "mutated"
    m.measurement_catalog()[0]["components"][0]["key"] = "bad"
    assert m.load_matrix()[0]["name_ar"] != "mutated"
    assert m.measurement_catalog()[0]["components"][0]["key"] == "min"


@pytest.mark.parametrize("code", sorted(SAMPLES))
def test_direct_reading_round_trip_age_and_exact_typed_components(code):
    spec = next(row for row in m.measurement_catalog() if row["code"] == code)
    payload = SAMPLES[code]
    assert payload.keys() == {part["key"] for part in spec["components"]}
    oldest = NOW - timedelta(seconds=spec["max_age_seconds"])
    normalized = m.validate_reading(code, payload, oldest, NOW, REF)
    assert payload.items() <= normalized.items()
    assert (
        m.validate_reading(code, json.loads(json.dumps(normalized)), oldest, NOW, REF) == normalized
    )
    with pytest.raises(ValueError, match="stale_reading"):
        m.validate_reading(code, payload, oldest - timedelta(microseconds=1), NOW, REF)
    with pytest.raises(ValueError, match="invalid_components"):
        m.normalize_values(code, {**payload, "reviewed": True})
    for key in payload:
        with pytest.raises(ValueError, match="invalid_components"):
            m.normalize_values(code, {k: v for k, v in payload.items() if k != key})
        for invalid in (None, "", "1", True, False, float("nan"), float("inf"), 10**500, {}):
            with pytest.raises(ValueError):
                m.normalize_values(code, {**payload, key: invalid})


@pytest.mark.parametrize("code", sorted(OWNED | {"fake"}))
def test_no_manual_override_of_dedicated_owners(code):
    with pytest.raises(ValueError, match="unsupported_measurement"):
        m.normalize_values(code, {"value": 1}, allow_derived=True)


@pytest.mark.parametrize(
    "code,changes",
    [
        ("C1", {"min": 33, "max": 12}),
        ("C2", {"value": 100.1}),
        ("C3", {"value": -1}),
        ("C4", {"value": 500}),
        ("S1", {"value": -0.001}),
        ("S6", {"k": -2}),
        ("R1", {"value": 1.01}),
        ("R6", {"terrain_correction": "missing"}),
        ("R8a", {"value": -0.2}),
        ("I6", {"value": "unknown"}),
        ("G2", {"wet_kg": 0}),
        ("G2", {"dry_kg": 21}),
        ("G2", {"moisture_pct": 15}),
        ("G3", {"value": 0}),
        ("M1", {"value": 0}),
        ("E5", {"value": 24.1}),
        ("L2", {"workers": 1.2}),
        ("L2", {"workers": -1}),
        ("FK1", {"lat": 91}),
        ("FK1", {"lon": -181}),
    ],
)
def test_invalid_aggregates_physical_ranges_and_unqualified_modes(code, changes):
    with pytest.raises(ValueError):
        m.normalize_values(code, {**SAMPLES[code], **changes})


def test_calculations_are_server_owned_and_handle_true_zeros():
    assert m.normalize_values("G2", SAMPLES["G2"])["moisture_pct"] == 25
    assert m.derive_c7(SAMPLES["C1"]) == {"value": 22}
    assert m.derive_c7({"min": -2, "max": -2}) == {"value": 0}
    price = SAMPLES["M1"]
    assert m.derive_m3([price, price]) == {"value": 0}
    assert m.derive_m3([price, {**price, "value": 300}]) == {"value": 0.5}
    for code in ("C7", "M3"):
        with pytest.raises(ValueError, match="derived_read_only"):
            m.validate_reading(code, {"value": 1}, NOW, NOW, REF)
        assert m.validate_reading(code, {"value": 1}, NOW, NOW, REF, allow_derived=True) == {
            "value": 1
        }
    with pytest.raises(ValueError, match="insufficient_daily_prices"):
        m.derive_m3([price])
    for change in ({"basis": "t"}, {"currency": "USD"}):
        with pytest.raises(ValueError, match="incompatible_prices"):
            m.derive_m3([price, {**price, **change}])


def test_provenance_and_utc_clock_are_checked_at_read_time():
    pair = SAMPLES["C1"]
    for invalid in (None, "  ", "...", "abc\n", "a" * 161, " a", "#/??", "abc\u202e", "<b>"):
        with pytest.raises(ValueError, match="invalid_evidence_ref"):
            m.validate_reading("C1", pair, NOW, NOW, invalid)
    with pytest.raises(ValueError, match="future_reading"):
        m.validate_reading("C1", pair, NOW + timedelta(microseconds=1), NOW, REF)
    with pytest.raises(ValueError, match="aware_time_required"):
        m.validate_reading("C1", pair, NOW.replace(tzinfo=None), NOW, REF)
    local = NOW.astimezone(timezone(timedelta(hours=3)))
    assert m.validate_reading("C1", pair, local, NOW, REF) == pair


@pytest.mark.parametrize(
    ("code", "sensor", "unit"),
    [
        ("C9", "pm1", "µg/m³"),
        ("C10", "pm2.5", "µg/m³"),
        ("C11", "pm10", "µg/m³"),
        ("I9", "dissolved_oxygen", "mg/L"),
    ],
)
def test_reviewed_transcriptions_share_intake_units_without_decision_authority(code, sensor, unit):
    from api import field_readiness as owner
    from core.canonical_field_state import DecisionScope

    spec = next(s for s in m.measurement_catalog(workspace=True) if s["code"] == code)
    assert spec["usage"] == "workspace_only" and code not in m.MEASUREMENT_CODES
    assert code in m.WORKSPACE_CODES and code not in owner.AUTOMATIC_CODES
    assert owner.effective_mode(code, "auto") == "manual"
    if code == "I9":
        assert owner._specialty(code) == "water_quality"
    obs = m.ingest_reading(
        tenant_id="t", field_id="f", sensor_type=sensor, unit=unit, value=0
    ).observation
    assert obs["unit"] == spec["unit"] == spec["components"][0]["unit"] == unit
    scope = DecisionScope("t", "farm", "f", "s", "m", "p")
    row = dict(
        tenant_id="t",
        field_id="f",
        farm_id="farm",
        season_id="s",
        id="e",
        values={"value": obs["value"]},
        observed_at=NOW,
        evidence_ref=REF,
        status="approved",
        submitted_by="operator",
        reviewed_by="reviewer",
    )

    def project(**changes):
        return owner.select_measurements(scope, {code: {"approved": {**row, **changes}}}, {}, NOW)[
            code
        ]

    assert project()["values"] == {"value": 0}
    assert project(reviewed_by="operator")["status"] == "invalid"
    assert project(observed_at=NOW - timedelta(days=2))["status"] == "stale"
    for invalid in (-1, True, None, float("inf"), 2**53):
        assert project(values={"value": invalid})["status"] == "invalid"


def test_moisture_depth_is_a_point_preserved_in_batches_and_review_replay():
    spec = next(s for s in m.measurement_catalog() if s["code"] == "S1")
    assert [(p["key"], p["unit"]) for p in spec["optional_components"]] == [("depth_cm", "cm")]
    row = dict(tenant_id="t", field_id="f", device_id="d", type="soil_moisture", value=23)
    rows = [{**row, "depth_cm": depth} for depth in (10, 20, 40)]
    result = m.ingest_batch([*rows, row])
    assert [obs.get("depth_cm") for obs in result["observations"]] == [10, 20, 40, None]
    assert "depth_cm" not in result["observations"][-1]
    for obs in result["observations"]:
        payload = {k: obs[k] for k in ("value", "depth_cm") if k in obs}
        assert m.validate_reading("S1", payload, NOW, NOW, REF) == payload
    with pytest.raises(ValueError, match="invalid_components"):
        m.normalize_values("S9", {"value": 45, "depth_cm": 10})
    with pytest.raises(ValueError):
        m.normalize_values("S1", {"value": 45, "depth_cm": None})
    for depth in [True, "20", -10, 0, 1_000_000, float("nan"), float("inf"), 10**500]:
        with pytest.raises(ValueError):
            m.normalize_values("S1", {"value": 45, "depth_cm": depth})
        assert m.ingest_batch([{**row, "depth_cm": depth}, row])["rejected_count"] == 1
