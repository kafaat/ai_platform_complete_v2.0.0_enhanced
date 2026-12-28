"""Farm controls use server evidence. Nothing entered on a recommendation chooses its limits."""

from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

PLATFORM = str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
if PLATFORM not in sys.path:
    sys.path.insert(0, PLATFORM)

from api import farm_recommendation_checks as checks  # noqa: E402
from api.farm_settings import DEFINITIONS  # noqa: E402
from core.canonical_schemas import UserRole, UserSchema  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

TENANT = "aa2728f1-307b-4b6a-9acd-39ae5aa9a211"
FIELD = "field-1"
FARM = "farm-1"


def _probe(device, when, value, unit="vwc_pct", **position):
    point = dict(
        tenant_id=TENANT,
        field_id=FIELD,
        device_id=device,
        verified=True,
        crs="EPSG:4326",
        lat=15,
        lon=45,
        height_m=1,
    )
    return dict(
        device_id=device,
        field_id=FIELD,
        observation_id=f"obs-{device}",
        installation=json.dumps(point | position),
        recorded_at=when,
        value=value,
        unit=unit,
        quality_status="accepted",
        calibration_id=f"cal-{device}",
        depth_declared="true",
        depth_from_cm=10,
        depth_to_cm=30,
    )


def _scene(day, value):
    # The producer only emits quality_gate_passed for rejected scenes.
    return dict(
        datetime=day.isoformat(),
        geometry_revision=4,
        mean=0.9,
        common_mask_mean=value,
        common_mask={"status": "ok", "common_coverage_ratio": 0.6, "min_common_coverage": 0.4},
    )


@pytest.fixture
def env(monkeypatch):
    now = datetime.now(UTC) - timedelta(minutes=5)
    field = dict(farm_id=FARM, irrigation_type="drip", season_method=None, efficiency=75)
    probes = [_probe("low", now, 0.21, "m3/m3"), _probe("high", now, 31)]
    scenes = [_scene(now.date(), 0.4), _scene(now.date() - timedelta(days=3), 0.6)]
    settings = {
        key: dict(version=2, definition=DEFINITIONS[key], value=value)
        for key, value in {
            "sensor_difference": {"soil_moisture": 9},
            "advice_max_age_hours": {"irrigation": 12},
            "irrigation_min_efficiency_pct": {"flood": 30, "drip": 76},
            "ndvi_change": {"absolute": 0.2},
        }.items()
    }
    boundary = {
        "type": "Polygon",
        "coordinates": [[[44, 14], [46, 14], [46, 16], [44, 16], [44, 14]]],
    }
    conn = SimpleNamespace(
        fetchrow=AsyncMock(return_value=field),
        fetch=AsyncMock(
            side_effect=[probes, [{"field_id": FIELD, "geometry": json.dumps(boundary)}]]
        ),
        transaction=nullcontext,
        fetchval=AsyncMock(return_value=4),
    )

    @asynccontextmanager
    async def connection(user):
        yield conn

    read = AsyncMock(return_value=settings)
    raster = AsyncMock(return_value=scenes)
    monkeypatch.setattr(checks, "tenant_connection", connection)
    monkeypatch.setattr(checks, "read_farm_settings", read)
    monkeypatch.setattr(checks, "latest_index_points", raster)
    user = UserSchema("owner", TENANT, UserRole.OWNER, "مالك")
    return SimpleNamespace(
        user=user,
        conn=conn,
        field=field,
        settings=settings,
        scenes=scenes,
        probes=probes,
        read=read,
        raster=raster,
        now=now,
    )


async def test_real_route_persists_exact_checks_without_changing_indicators_or_identity(
    env, monkeypatch
):
    from api.routers import recommendations as routes

    req = routes.RecommendationRequest(
        tenant_id=TENANT,
        farm_id=FARM,
        field_id=FIELD,
        crop="wheat",
        validation={},
        current_indicators={"soil_moisture": 12.0, "ndvi": 0.1},
    )
    resp = SimpleNamespace(
        body={"recommendation": {"amount": 12}},
        status_code=200,
        enriched={
            "rec_id": "issued",
            "provenance": {"input_snapshot": dict(req.current_indicators)},
        },
    )
    monkeypatch.setattr(routes, "on_the_fields_farm", AsyncMock(return_value=req))
    monkeypatch.setattr(routes, "_run_guarded_runtime_pipeline", AsyncMock(return_value=None))
    monkeypatch.setattr(routes, "handle_recommendation_request", lambda _request: resp)
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(routes, "_persist_recommendation", persist)

    body = json.loads((await routes.recommendations(req, env.user)).body)
    stored = persist.await_args.args[2]
    assert stored["rec_id"] == "issued"
    assert stored["provenance"]["input_snapshot"] == req.current_indicators
    assert stored["provenance"]["farm_checks"] == body["farm_checks"]
    assert body["requires_review"] and body["recommendation"] == {"amount": 12}
    rows = body["farm_checks"]["checks"]
    assert {k: r["status"] for k, r in rows.items()} == {
        "sensor_difference": "alert",
        "ndvi_change": "alert",
        "advice_max_age_hours": "configured",
        "irrigation_min_efficiency_pct": "alert",
    }
    for key, row in rows.items():
        assert row["value"] == env.settings[key]["value"]
        assert row["unit"] == DEFINITIONS[key]["unit"] and row["version"] == 2
    assert rows["sensor_difference"]["difference"] == 10
    assert rows["sensor_difference"]["observation_ids"] == ["obs-low", "obs-high"]
    assert rows["ndvi_change"]["delta"] == -0.2
    assert rows["irrigation_min_efficiency_pct"]["threshold"] == 76
    env.read.assert_awaited_once_with(env.conn, FARM)
    assert env.conn.fetchrow.await_args.args[1:] == (TENANT, FIELD)
    assert env.conn.fetch.await_args_list[0].args[1:3] == (TENANT, FIELD)
    assert (
        env.raster.await_args.kwargs["tenant_id"] == TENANT
        and env.raster.await_args.kwargs["common_mask"]
    )


async def test_limits_are_used_and_do_not_clear_existing_review(env):
    env.settings["sensor_difference"]["value"] = {"soil_moisture": 10}
    env.settings["ndvi_change"]["value"] = {"absolute": 0.21}
    env.settings["irrigation_min_efficiency_pct"]["value"] = {"drip": 75}
    req = SimpleNamespace(field_id=FIELD, farm_id="")
    resp = SimpleNamespace(
        status_code=200,
        enriched={"rec_id": "kept", "provenance": {}},
        body={"requires_review": True},
    )
    await checks.attach_farm_checks(env.user, req, resp)
    snapshot = resp.body["farm_checks"]
    assert not snapshot["requires_review"] and resp.body["requires_review"]
    for key in ("sensor_difference", "ndvi_change", "irrigation_min_efficiency_pct"):
        assert snapshot["checks"][key]["status"] == "within_limit"


@pytest.mark.parametrize(
    "bad",
    [
        {"unit": "available_pct"},
        {"unit": "%"},
        {"quality_status": "suspect"},
        {"depth_from_cm": 0},
        {"depth_to_cm": None},
        {"depth_declared": None},
        {"depth_declared": "false"},
        {"calibration_id": None},
        {"calibration_id": " "},
        {"installation": "null"},
        {"device_id": "low"},
        {"value": True},
        {"quality_status": "uncalibrated"},
        {"quality_status": "rejected"},
    ],
)
async def test_incomparable_probes_never_give_a_difference(env, bad):
    env.probes[1].update(bad)
    result = await checks._sensor_check(env.conn, TENANT, FIELD, 0)
    assert result == {"status": "unavailable", "reason": "no_synchronous_verified_sensor_pair"}


@pytest.mark.parametrize("second_device", [False, True])
async def test_two_channels_keep_their_extremes_but_are_not_two_devices(env, second_device):
    env.probes[0]["channel_id"] = "a"
    other_channel = _probe("low", env.now, 58) | {"channel_id": "b", "observation_id": "obs-b"}
    if not second_device:
        env.probes.pop()
    env.probes.append(other_channel)
    result = await checks._sensor_check(env.conn, TENANT, FIELD, 0)
    if second_device:
        assert result["difference"] == 27 and result["observation_ids"] == ["obs-high", "obs-b"]
    else:
        assert result["status"] == "unavailable"


@pytest.mark.parametrize(
    "change", ["moved", "unverified", "outside", "wrong_field", "asynchronous", "stale", "future"]
)
async def test_position_and_time_must_be_proven_for_the_pair(env, change):
    patches = {
        "moved": {"lat": 15.001},
        "unverified": {"verified": False},
        "outside": {"lat": 17},
        "wrong_field": {"field_id": "elsewhere"},
    }
    env.probes[1] = _probe("high", env.now, 45, **patches.get(change, {}))
    if change == "asynchronous":
        env.probes[1]["recorded_at"] += timedelta(seconds=1)
    if change in {"stale", "future"}:
        for probe in env.probes:
            probe["recorded_at"] += timedelta(hours=1 if change == "future" else -5)
    assert (await checks._sensor_check(env.conn, TENANT, FIELD, 0))["status"] == "unavailable"


@pytest.mark.parametrize(
    "bad",
    [
        {"quality_gate_passed": False},
        {"common_mask_mean": None},
        {"common_mask_mean": True},
        {"geometry_revision": 3},
        {"geometry_revision": None},
        {"field_id": "other"},
        {"tenant_id": "other"},
        {"successor_unreadable": True},
        {"drone_image": True},
        {"datetime": "2021-01-01"},
        {"datetime": "bad"},
        {"common_mask": None},
    ],
)
async def test_only_qualified_and_comparable_scenes(env, bad):
    env.scenes[1].update(bad)
    result = await checks._ndvi_check(TENANT, FIELD, 4, 0)
    assert result["status"] == "unavailable" and "delta" not in result


async def test_absolute_change_and_coverage_floor_are_independent(env):
    env.scenes[0]["common_mask_mean"] = 0.8
    for p in env.scenes:
        p["common_mask"]["common_coverage_ratio"] = 0.59
    assert (await checks._ndvi_check(TENANT, FIELD, 4, 0.2))["status"] == "unavailable"
    for p in env.scenes:
        p["common_mask"]["common_coverage_ratio"] = 0.6
    assert (await checks._ndvi_check(TENANT, FIELD, 4, 0.2))["status"] == "alert"
    env.scenes[0]["common_mask_mean"] = 0.6
    assert (await checks._ndvi_check(TENANT, FIELD, 4, 0))["status"] == "within_limit"


async def test_never_apply_wrong_method_or_a_default(env):
    env.field["season_method"] = "flood"
    limits = {"flood": 85}
    assert checks._efficiency(env.field, limits)["status"] == "unavailable"
    env.field["season_method"] = None
    assert checks._efficiency(env.field, limits)["status"] == "not_configured_for_method"
    env.field["efficiency"] = None
    assert checks._efficiency(env.field, {"drip": 75})["status"] == "unavailable"
    for setting in env.settings.values():
        setting.update(value={}, version=3)
    snapshot = await checks.farm_checks(env.user, FIELD)
    assert snapshot["status"] == "unset"
    assert all(
        r["status"] == "unset" and r["value"] == {} and r["version"] == 3
        for r in snapshot["checks"].values()
    )
    env.conn.fetch.assert_not_awaited()
    env.raster.assert_not_awaited()


async def test_field_farm_and_active_grants_even_when_scope_flag_off(env, monkeypatch):
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "0")
    env.user.role = UserRole.MANAGER
    env.user.farm_ids_access = [FARM]
    from api import farm_scope

    monkeypatch.setattr(farm_scope, "schema_present", AsyncMock(return_value=True))
    env.conn.fetch = AsyncMock(return_value=[{"farm_id": "different"}])
    snapshot = await checks.farm_checks(env.user, FIELD)
    assert snapshot == {"status": "restricted", "requires_review": True}
    env.user.farm_ids_access = [FARM]
    mismatched = await checks.farm_checks(env.user, FIELD, expected_farm="other")
    assert mismatched["status"] == "unbound" and "checks" not in mismatched
    env.read.assert_not_awaited()
    env.raster.assert_not_awaited()


async def test_outages_are_visible_and_do_not_erase_other_evidence(env):
    env.conn.fetch.side_effect = RuntimeError("observation store offline")
    env.raster.return_value = None
    snapshot = await checks.farm_checks(env.user, FIELD)
    assert snapshot["requires_review"]
    rows = snapshot["checks"]
    assert rows["ndvi_change"]["reason"] == "raster_unavailable"
    assert rows["sensor_difference"]["reason"] == "sensor_data_unavailable"
    assert rows["irrigation_min_efficiency_pct"]["status"] == "alert"
    env.read.side_effect = RuntimeError("settings offline")
    assert await checks.farm_checks(env.user, FIELD) == {
        "status": "unavailable",
        "requires_review": True,
    }


async def test_history_requires_original_and_current_farm_even_if_operator_flag_off(
    env, monkeypatch
):
    from api.routers import recommendations as routes
    from fastapi import HTTPException

    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "0")
    env.user.role = UserRole.MANAGER
    env.user.farm_scope_loaded = True
    snapshot = {"farm_id": FARM, "field_id": FIELD, "checks": {"ndvi_change": {"threshold": 0.2}}}
    row = dict(
        rec_id="rec",
        issued_season_id=None,
        issued_at=env.now,
        created_at=env.now,
        farm_id=FARM,
        field_id=FIELD,
        crop="wheat",
        delivered=True,
        reason_ar="",
        recommendation={},
        provenance={"farm_checks": snapshot},
        cross_reference={},
    )
    monkeypatch.setattr(routes, "tenant_connection", checks.tenant_connection)
    for grants in ([FARM], ["moved"], [FARM, "moved"]):
        env.user.farm_ids_access = grants
        env.conn.fetchrow.side_effect = [row, {"farm_id": "moved"}]
        if len(grants) == 1:
            with pytest.raises(HTTPException) as exc:
                await routes.get_recommendation("rec", env.user)
            assert exc.value.status_code == 403
        else:
            body = await routes.get_recommendation("rec", env.user)
            assert body["explanation"]["provenance"]["farm_checks"] == snapshot
    snapshot["farm_id"] = "different"
    env.conn.fetchrow.side_effect = [row, {"farm_id": "moved"}]
    body = await routes.get_recommendation("rec", env.user)
    assert "farm_checks" not in body["explanation"]["provenance"]


@pytest.mark.parametrize(
    ("mode", "farm_review", "expected"),
    [("auto", False, False), ("review", False, True), ("auto", True, True), ("review", True, True)],
)
async def test_farm_review_can_only_strengthen_the_field_gate(
    monkeypatch, mode, farm_review, expected
):
    snapshot = {"requires_review": farm_review, "status": "assessed"}
    read = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(checks, "farm_checks", read)
    actor = object()
    result = await checks.field_review(actor, FIELD, {"execution_mode": mode})
    read.assert_awaited_once_with(actor, FIELD)
    assert result == {"farm_checks": snapshot, "requires_review": expected}
