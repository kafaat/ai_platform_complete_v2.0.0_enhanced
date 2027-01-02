"""Trust boundaries specific to the cross-consumer projection."""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from api import field_readiness as sources  # noqa: E402
from api.field_readiness import (  # noqa: E402
    apply_field_facts,  # noqa: E402
    comparison_indicators,
    select_measurements,
)
from core.canonical_field_state import DecisionScope, DecisionScopeMismatch  # noqa: E402
from core.internal_orchestrator import (  # noqa: E402
    _evidence_from_inputs,
    _field_state_snapshot_from_inputs,
)

pytestmark = pytest.mark.unit
NOW = datetime(2026, 6, 30, 12, tzinfo=UTC)
SCOPE = DecisionScope("t", "farm", "field", "season", "material", "policy")


def test_client_features_are_not_satellite_proof_and_conflicting_or_disabled_aliases_cannot_win():
    indicators = {"C2": 65, "Humidity_pct": 65, "wind_speed_ms": 9, "ndvi": 0.52, "FK1": 1}
    facts = {
        "observed": {"C2": {"values": {"value": 0}}},
        "missing": ["C3"],
        "context_only": ["FK1"],
    }
    compared = comparison_indicators(indicators, facts)
    assert compared == {"C2": 0, "Humidity_pct": 0, "ndvi": 0.52}
    args = dict(validation={}, irrigation=None, current_indicators=compared)
    assert not _evidence_from_inputs(**args).has_satellite
    assert _field_state_snapshot_from_inputs(**args).satellite_state is None


@pytest.mark.parametrize("mode", ["manual", "disabled"])
def test_humidity_policy_blocks_implicit_live_override_but_preserves_independent_weather(mode):
    ctx = SimpleNamespace(humidity_pct=70, temp_c=20, rain_mm_3d=12, soil_moisture_pct=None)
    facts = {
        "observed": {
            "C1": {"values": {"min": 10, "max": 32}},
            "C5": {"values": {"value": 0}},
            "S1": {"values": {"value": 30}},
        }
    }
    apply_field_facts(ctx, {"field_facts": facts, "humidity_mode": mode, "candidates": []})
    assert (ctx.humidity_pct, ctx.temp_c, ctx.rain_mm_3d, ctx.soil_moisture_pct) == (
        None,
        20,
        12,
        None,
    )


@pytest.mark.parametrize("key", ["tenant_id", "field_id", "farm_id", "season_id"])
def test_scoped_journal_fails_on_wrong_identity_even_for_an_optional_source(key):
    item = {"tenant_id": "t", "field_id": "field", "farm_id": "farm", "season_id": "season"}
    item[key] = "other"
    with pytest.raises(DecisionScopeMismatch):
        select_measurements(SCOPE, {"C1": {"approved": item}}, {}, NOW)


@pytest.mark.parametrize(
    "bad",
    [
        {"unit": "available_pct"},
        {"unit": "%"},
        {"value_json": "true"},
        {"observed_at": NOW + timedelta(seconds=1)},
        {"calibration_id": " "},
        {"timing": "server_receipt"},
        {"quality_status": "uncalibrated"},
        {"clean": False},
        {"ingest_path": "platform.devices.telemetry"},
    ],
)
async def test_bad_moisture_cannot_hide_temperature_or_become_available_water(bad):
    sample = {
        # _soil ranks rows within each property and only uses declared depth bands.
        "place": 1,
        "depth_declared": False,
        "depth_from_cm": None,
        "depth_to_cm": None,
        "property": "soil_moisture",
        "observed_at": NOW,
        "quality_status": "accepted",
        "clean": True,
        "observation_id": "o",
        "source_id": "s",
        "calibration_id": "c",
        "value_json": "10",
        "unit": "vwc_pct",
        "timing": "device",
        "ingest_path": "owner",
    }
    db = AsyncMock()
    db.fetch.return_value = [
        {**sample, **bad},
        {**sample, "property": "soil_temperature", "unit": "degC", "observation_id": "temp"},
    ]
    values = await sources._soil(db, SimpleNamespace(scope=SCOPE), NOW)
    assert values["S1"]["status"] == "invalid"
    assert values["S2"]["values"] == {"value": 10}


async def test_partial_station_record_does_not_manufacture_radiation_or_temperature():
    db = AsyncMock()
    db.fetch.return_value = [
        {
            "code": "C5",
            "id": 5,
            "obs_date": NOW.date() - timedelta(days=1),
            "tmin_c": 10,
            "tmax_c": None,
            "solar_rad_mj": None,
            "rainfall_mm": 0,
        }
    ]
    values = await sources._daily_station(db, SimpleNamespace(scope=SCOPE), NOW)
    assert "C1" not in values
    assert "C4" not in values
    assert values["C5"]["values"] == {"value": 0}


async def test_missing_table_is_local_but_permissions_propagate():
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def transaction():
        yield

    class MissingTable(Exception):
        sqlstate = "42P01"

    db = SimpleNamespace(transaction=transaction)
    limits = []
    assert (
        await sources.optional_source(db, "probe", limits, AsyncMock(side_effect=MissingTable))
        is None
    )
    assert limits == ["probe_unavailable"]
    with pytest.raises(PermissionError):
        await sources.optional_source(db, "probe", limits, AsyncMock(side_effect=PermissionError))


def test_moisture_depth_is_bound_to_the_field_facts_identity():
    inputs = SimpleNamespace(scope=SCOPE)
    observed = SimpleNamespace(evidence=[("S1", "soil:probe")], context_only=[])

    def project(bottom):
        band = dict(depth_from_cm=0, depth_to_cm=bottom, value=22, root_overlap_cm=min(bottom, 25))
        sample = dict(
            status="available",
            values={"value": 22},
            source="auto",
            observed_at=NOW.isoformat(),
            depth_profile={"root_depth_cm": 25, "bands": [band]},
        )
        return sources.field_facts(
            inputs, observed, {"S1": sample}, soil={}, water={}, sprays=[], stage=None
        )

    shallow, deep = project(10), project(40)
    assert shallow["observed"]["S1"]["values"] == deep["observed"]["S1"]["values"]
    assert deep["observed"]["S1"]["depth_profile"]["bands"][0]["root_overlap_cm"] == 25
    assert shallow["facts_id"] == project(10)["facts_id"] != deep["facts_id"]
