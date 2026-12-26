"""Executable contract for local field repair and negative evidence checks."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.unit


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync = load("advisor_field_sync", "scripts/advisor_field_sync.py")
job = load("advisor_weather_cell", "scripts/advisor_weather_cell.py")
proj = load("advisor_ndvi_projection", "scripts/advisor_ndvi_projection.py")
raster = load("advisor_grid_client", "services/sahool-platform/api/raster_service_client.py")
TENANT = "00000000-0000-0000-0000-000000000001"
FIELD = "fld_123"
POINT = {"lat": 15.0, "lon": 44.0}
NOW = datetime.now(UTC)
TODAY = NOW.date()
SCOPE = {"tenant_id": TENANT, "field_id": FIELD}


class _FrozenDatetime(datetime):
    """datetime whose now() is NOW: the fixtures above are built from NOW at import, so the
    scripts must read the same instant. A run that starts before 00:00 UTC and reaches these
    tests after it otherwise sees a different TODAY (lab receipt main-57864373-post-v1)."""

    @classmethod
    def now(cls, tz=None):
        # Like the real now(): naive local time without tz (UTC here, as on CI), aware with it.
        return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    for module in (sync, proj):
        monkeypatch.setattr(module, "datetime", _FrozenDatetime)


SEASON = {
    **SCOPE,
    "sowing_date": TODAY.isoformat(),
    "crops": ["maize"],
    "irrigation_type": "drip",
    "cultivar": "maize_test",
}
ACTIVE = {**SEASON, "status": "active", "season_id": "ssn_000000000001"}


def fixture_pack():
    row = {"date": TODAY.isoformat(), "scene_id": "cdse:sh:123", "has_cog": True}
    return {
        **SCOPE,
        "field_profile": {**SCOPE, **POINT, "region": "test-region"},
        "readiness": {"complete": True, "warnings": []},
        "active_season": dict(ACTIVE),
        "generated_at": NOW.isoformat(),
        "weather_history": {"available": True},
        "crop_knowledge": {
            "crop_id": "maize",
            "source_ids": ["source:FAO-56 Table 12"],
            "status": "reference_only",
            "knowledge_digest": "test",
            "decision_authority": "none",
        },
        "imagery_timeline": {
            "per_indicator": {"ndvi": {"dates": [row]}},
            "ndvi_grid_quality": {
                "scene_id": row["scene_id"],
                "acquisition_date": row["date"],
                "valid_pixel_ratio": 0.95,
                "cloud_pct": 0,
                "coverage_ratio": 0.9,
                "source_pixel_mean": 0.4,
                "algorithm_version": "cdse-evalscript-sha256:" + "a" * 64,
                "qa_mask_version": "cdse-native-scl-datamask/3",
                "grid_identity": {"geometry_revision": 7},
                "signed_ndvi_verified": True,
            },
            "ndvi_grid": [[0.0, 0.4]],
        },
    }


def forecast():
    return {
        "utc_offset_seconds": 0,
        "quality_status": "validated",
        "product": "forecast",
        "canonical_state_id": "forecast_id",
        "location": POINT,
        "days": [{"date": (TODAY + timedelta(days=i)).isoformat()} for i in range(7)],
    }


def observation():
    return {
        **POINT,
        "observed_at": NOW.isoformat(),
        "is_stale": False,
        "quality_status": "validated",
        "found": True,
        "data": {"source": "weather-service", "canonical_state_id": "reading_id"},
    }


def test_check_only_reads_authenticated_memory_without_writing_state():
    fixtures = {
        "/fields/" + FIELD: {
            **SCOPE,
            **POINT,
            "farm_id": "farm",
            "geometry": {"coordinates": [[1]]},
        },
        f"/fields/{FIELD}/ai-context-pack": fixture_pack(),
        "/automation/weather/cached": observation(),
        "/weather/forecast": forecast(),
    }

    def call(path, *, params=None):
        return fixtures[path]

    report = {"missing": []}
    args = SimpleNamespace(tenant_id=TENANT, apply=False, wait_seconds=0, weather_container=None)
    sync.sync_field(call, args, FIELD, None, report)
    assert report["missing"] == []
    assert report["active_season_id"] == ACTIVE["season_id"]
    assert len(report["forecast_dates"]) == 7


def test_apply_checks_memory_tenant_before_first_write():
    pack = fixture_pack()
    pack["tenant_id"] = "another"
    call = Mock(
        side_effect=[
            {**SCOPE, **POINT, "farm_id": "farm", "geometry": {"coordinates": [[1]]}},
            pack,
        ]
    )
    with pytest.raises(sync.Blocked, match="scope_mismatch"):
        sync.sync_field(call, SimpleNamespace(tenant_id=TENANT, apply=True), FIELD, SEASON, {})
    assert all("method" not in c.kwargs for c in call.call_args_list)


def test_apply_never_promotes_queued_or_unpersisted_data_to_success():
    pack = fixture_pack()
    pack["imagery_timeline"] = {}
    call = Mock(
        side_effect=[
            {**SCOPE, **POINT, "farm_id": "farm", "geometry": {"coordinates": [[1]]}},
            pack,
            {**SCOPE, **POINT, "registered": True},
            {**SCOPE, "provider": "cdse", "queued": True},
            pack,
            observation(),
            forecast(),
            {**SCOPE, "inputs": {}, "remote_sensing": {}},
        ]
    )
    args = SimpleNamespace(tenant_id=TENANT, apply=True, wait_seconds=0, weather_container=None)
    report = {"missing": []}
    sync.sync_field(call, args, FIELD, None, report)
    assert report["cdse_queued"]
    assert set(report["missing"]) == {
        "recent_signed_ndvi_with_scene_cloud_coverage",
        "persistent_weather_for_field",
        "field_state_incomplete",
        "matching_persisted_ndvi",
    }
    assert call.call_args_list[3].kwargs["body"] == {}


def test_planned_then_activate_never_supersedes_previous_season():
    call = Mock(side_effect=[[], {**ACTIVE, "status": "planned"}, ACTIVE])
    assert sync.add_season(call, "/field", TENANT, FIELD, SEASON, TODAY) == ACTIVE["season_id"]
    assert call.call_args_list[1].kwargs["body"]["initial_status"] == "planned"
    assert call.call_args_list[2].kwargs["body"] == {"status": "active", "base_version": 1}
    assert call.call_args_list[2].kwargs["method"] == "PATCH"
    call = Mock(return_value=[{**ACTIVE, "cultivar": "other"}])
    with pytest.raises(sync.Blocked, match="existing_seasons"):
        sync.add_season(call, "/field", TENANT, FIELD, SEASON, TODAY)
    assert call.call_count == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("tenant_id", "other"),
        ("field_id", "other"),
        ("sowing_date", "2099-01-01"),
        ("season_end", "2001-01-01"),
        ("cultivar", ""),
        ("crops", []),
        ("initial_status", "active"),
    ],
)
def test_invalid_season_never_sent(key, value):
    call = Mock()
    with pytest.raises(sync.Blocked):
        sync.add_season(call, "/field", TENANT, FIELD, {**SEASON, key: value}, TODAY)
    call.assert_not_called()


@pytest.mark.parametrize(
    "key,value",
    [
        ("signed_ndvi_verified", False),
        ("scene_id", "not-cdse"),
        ("algorithm_version", "invalid"),
        ("qa_mask_version", "unknown"),
        ("grid_identity", None),
        ("grid_identity", {"geometry_revision": False}),
        ("coverage_ratio", None),
        ("valid_pixel_ratio", False),
        ("cloud_pct", float("nan")),
        ("qa_mask_version", None),
        ("source_pixel_mean", 2),
        ("acquisition_date", "2099-01-01"),
    ],
)
def test_ndvi_proof_is_conjunctive(key, value):
    pack = fixture_pack()
    assert sync.check_scene(pack, TODAY)
    pack["imagery_timeline"]["ndvi_grid_quality"][key] = value
    assert sync.check_scene(pack, TODAY) is None


def test_day_representative_does_not_replace_signed_scene():
    pack = fixture_pack()
    timeline = pack["imagery_timeline"]
    representative = timeline["per_indicator"]["ndvi"]["dates"][0]
    representative.update(scene_id="cdse:sh:999", cloud_pct=0.1)
    timeline["ndvi_grid_quality"]["cloud_pct"] = 9
    scene = sync.check_scene(pack, TODAY)
    assert scene["scene_id"] == "cdse:sh:123"
    assert scene["cloud_pct"] == 9
    representative["has_cog"] = False
    assert sync.check_scene(pack, TODAY) is None
    representative.update(has_cog=True, date=(TODAY - timedelta(days=1)).isoformat())
    assert sync.check_scene(pack, TODAY) is None


def test_no_stale_or_future_observation_or_discontinuous_forecast():
    for hours in (-2, 1):
        row = {**observation(), "observed_at": (NOW + timedelta(hours=hours)).isoformat()}
        assert not sync.check_weather(row, POINT, NOW)
    assert not sync.check_weather({**observation(), "lat": -34}, POINT, NOW)
    view = forecast()
    view["days"].pop(1)
    assert not sync.forecast_dates(view, POINT, NOW)


def test_scope_mismatch_or_unverified_grid_never_gets_signed_marker():
    product = {
        "provenance": {
            "scene_id": "cdse:sh:123",
            "algorithm_version": "test",
            "qa_mask_version": "mask",
        },
        "index": "ndvi",
        "field_id": FIELD,
        "quality_gate_passed": True,
        "estimated": False,
    }
    payload = {
        "field_id": FIELD,
        "real_data": True,
        "index": "ndvi",
        "grid": [[0.2]],
        "signed_ndvi_verified": True,
        "indicator_product": product,
    }
    assert raster.indicator_grid_from_payload(payload)[1]["signed_ndvi_verified"]
    payload.update(stats_basis="source_pixels", stats={"mean": 0.6}, grid_stats={"mean": 0.3})
    assert raster.indicator_grid_from_payload(payload)[1]["source_pixel_mean"] == 0.6
    payload["stats_basis"] = "grid"
    assert "source_pixel_mean" not in raster.indicator_grid_from_payload(payload)[1]
    for key, val in (("estimated", True), ("field_id", "wrong")):
        changed = {**payload, "indicator_product": {**product, key: val}}
        assert "signed_ndvi_verified" not in raster.indicator_grid_from_payload(changed)[1]
    # An image raster refused gives no grid to read from at all.
    refused = {**payload, "indicator_product": {**product, "quality_gate_passed": False}}
    assert raster.indicator_grid_from_payload(refused) == (None, None)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "https://localhost@example.com",
        "http://localhost/path",
        "http://localhost?redirect=evil",
    ],
)
def test_remote_gateway_refused(url):
    with pytest.raises(sync.Blocked):
        sync.gateway(url, "test")


def test_redirect_cannot_forward_token():
    with pytest.raises(sync.Blocked):
        sync.NoRedirect().redirect_request(None, None, 302, "", {}, "http://localhost/other")


@pytest.mark.parametrize("confirmed", [None, 1])
def test_single_cell_workers_require_db_readback(confirmed):
    worker = Mock()
    obs = worker.get_cached.return_value
    obs.is_stale, obs.observation_age_seconds, obs.fetched_at = False, 0.1, NOW.timestamp()
    obs.observed_at = NOW.isoformat()
    obs.data = {**observation()["data"], "quality_status": "validated"}
    obs.to_dict.return_value = observation()
    worker.refresh_all = AsyncMock(return_value={"refreshed": 1})
    worker._persist_cache = AsyncMock()
    worker.is_registered_cell = AsyncMock(return_value=True)
    worker.has_persisted_cell = AsyncMock(return_value=confirmed)
    pool = Mock(fetchval=AsyncMock(return_value=NOW))
    if confirmed:
        assert asyncio.run(job.refresh(worker, pool, FIELD, **POINT))["found"]
    else:
        with pytest.raises(RuntimeError, match="unconfirmed"):
            asyncio.run(job.refresh(worker, pool, FIELD, **POINT))
    worker.register_location.assert_called_once_with(POINT["lat"], POINT["lon"], FIELD)
    worker._persist_cache.assert_awaited_once_with(POINT["lat"], POINT["lon"], obs.data)


def test_unregistered_cell_never_calls_provider():
    worker = Mock()
    worker.is_registered_cell = AsyncMock(return_value=False)
    pool = Mock()
    with pytest.raises(RuntimeError, match="registered_cell"):
        asyncio.run(job.refresh(worker, pool, FIELD, **POINT))
    worker.register_location.assert_not_called()


def test_wrong_logged_in_tenant_fails_before_any_field_reads(monkeypatch, capsys):
    call = Mock(return_value={"user": {"tenant_id": "other"}})
    monkeypatch.setattr(sync, "gateway", lambda *args: call)
    monkeypatch.setattr(
        sys, "argv", ["sync", "--field-id", FIELD, "--tenant-id", TENANT, "--apply"]
    )
    assert sync.main() == 2
    assert "wrong_authenticated_tenant" in capsys.readouterr().out
    call.assert_called_once_with("/auth/me")


@pytest.mark.parametrize(
    "stamp",
    [
        None,
        0,
        "invalid",
        "2026-12-17T12:00:00",
        (NOW - timedelta(days=1)).isoformat(),
        (NOW + timedelta(days=1)).isoformat(),
    ],
    ids=["missing", "not_string", "invalid", "naive", "stale", "future"],
)
def test_memory_timestamp_must_be_current_before_first_write(stamp):
    pack = fixture_pack()
    if stamp is None:
        pack.pop("generated_at")
    else:
        pack["generated_at"] = stamp
    call = Mock(
        side_effect=[
            {**SCOPE, **POINT, "farm_id": "farm", "geometry": {"coordinates": [[1]]}},
            pack,
        ]
    )
    with pytest.raises(sync.Blocked, match="unverified_memory_timestamp"):
        sync.sync_field(call, SimpleNamespace(tenant_id=TENANT, apply=True), FIELD, SEASON, {})
    assert all("method" not in c.kwargs for c in call.call_args_list)


@pytest.mark.parametrize(
    "validity, expected",
    [
        ("valid", []),
        ("degraded", []),
        ("conflicted", ["field_state_incomplete"]),
        ("insufficient", ["field_state_incomplete"]),
        (None, ["field_state_incomplete"]),
        ("unknown", ["field_state_incomplete"]),
        ([], ["field_state_incomplete"]),
    ],
)
def test_verified_field_projection_remains_scoped(validity, expected):
    pack = fixture_pack()
    call = Mock(
        side_effect=[
            {**SCOPE, **POINT, "farm_id": "farm", "geometry": {"coordinates": [[1]]}},
            pack,
            {**SCOPE, **POINT, "registered": True},
            pack,
            observation(),
            forecast(),
            {
                "field_id": FIELD,
                "inputs": {"weather_age_hours": 0.3},
                **({"validity": validity} if validity is not None else {}),
                "remote_sensing": {
                    "ndvi_date": TODAY.isoformat(),
                    "available": True,
                    "ndvi_mean": 0.4,
                },
            },
        ]
    )
    args = SimpleNamespace(tenant_id=TENANT, apply=True, wait_seconds=0, weather_container=None)
    report = {"missing": []}
    sync.sync_field(call, args, FIELD, None, report)
    assert report["missing"] == expected
    assert report["field_state"] == validity
    assert all(not c.args[0].endswith("/imagery/refresh") for c in call.call_args_list)


def test_partial_memory_missing_region_and_wrong_mean_hold_even_with_valid_date(monkeypatch):
    pack = fixture_pack()
    pack["field_profile"]["region"] = ""
    pack["readiness"] = {"complete": False, "warnings": ["sensitive details"]}
    call = Mock(
        side_effect=[
            {**SCOPE, **POINT, "farm_id": "farm", "geometry": {"coordinates": [[1]]}},
            pack,
            {**SCOPE, **POINT, "registered": True},
            pack,
            observation(),
            forecast(),
            {
                "field_id": FIELD,
                "inputs": {"weather_age_hours": 0.3},
                "validity": "valid",
                "remote_sensing": {
                    "ndvi_date": TODAY.isoformat(),
                    "available": True,
                    "ndvi_mean": 0.1,
                },
            },
        ]
    )
    args = SimpleNamespace(
        tenant_id=TENANT,
        apply=True,
        wait_seconds=0,
        weather_container="v27",
        weather_target=("host", "id"),
    )
    monkeypatch.setattr(sync, "run_weather", Mock(side_effect=sync.Blocked("weather_failure")))
    report = {"missing": []}
    sync.sync_field(call, args, FIELD, None, report)
    assert set(report["missing"]) == {
        "owner_region",
        "weather_job_unconfirmed",
        "partial_field_memory",
        "matching_persisted_ndvi",
    }
    assert "sensitive details" not in str(report)


def test_requires_opt_in_and_verified_local_platform(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["sync", "--field-id", FIELD, "--tenant-id", TENANT, "--apply", "--project-ndvi"],
    )
    gateway = Mock()
    monkeypatch.setattr(sync, "gateway", gateway)
    assert sync.main() == 2
    gateway.assert_not_called()
    assert "projection_requires_apply_and_local_platform" in capsys.readouterr().out


def test_projection_stdin_never_transports_claimed_measurements(monkeypatch):
    execute = Mock(return_value=SimpleNamespace(returncode=0, stdout=b'{"result": "projected"}'))
    monkeypatch.setattr(sync.subprocess, "run", execute)
    scene = sync.check_scene(fixture_pack(), TODAY)
    assert sync.run_projection(("host", "cid"), TENANT, FIELD, scene) == "projected"
    assert json.loads(execute.call_args.kwargs["input"]) == {
        **SCOPE,
        "scene_id": "cdse:sh:123",
        "acquisition_date": TODAY.isoformat(),
    }


@pytest.mark.parametrize(
    "registered,result",
    [(False, None), (True, "projected"), (True, "owner_function_or_role_unavailable")],
)
def test_projection_follows_registration_and_precedes_state(monkeypatch, registered, result):
    pack = fixture_pack()
    # The daily representative and the independently verified grid can differ.
    pack["imagery_timeline"]["per_indicator"]["ndvi"]["dates"][0]["scene_id"] = "cdse:sh:999"
    job_call = Mock(return_value=result)
    monkeypatch.setattr(sync, "run_projection", job_call)
    monkeypatch.setattr(sync, "run_weather", Mock(return_value=observation()))
    call = Mock(
        side_effect=[
            {**SCOPE, **POINT, "farm_id": "farm", "geometry": {"coordinates": [[1]]}},
            pack,
            {**SCOPE, **POINT, "registered": registered},
            pack,
            forecast(),
            {
                **SCOPE,
                "inputs": {"weather_age_hours": 0.3},
                "validity": "valid",
                "remote_sensing": {
                    "ndvi_date": TODAY.isoformat(),
                    "available": True,
                    "ndvi_mean": 0.4,
                },
            },
        ]
    )
    args = SimpleNamespace(
        tenant_id=TENANT,
        apply=True,
        wait_seconds=0,
        weather_container="v27",
        weather_target=("host", "id"),
        project_ndvi=True,
    )
    report = {"missing": []}
    if not registered:
        with pytest.raises(sync.Blocked, match="weather_registration_failed"):
            sync.sync_field(call, args, FIELD, None, report)
        job_call.assert_not_called()
        return
    sync.sync_field(call, args, FIELD, None, report)
    job_call.assert_called_once_with(
        args.weather_target, TENANT, FIELD, sync.check_scene(pack, TODAY)
    )
    assert job_call.call_args.args[-1]["scene_id"] == "cdse:sh:123"
    assert all(not c.args[0].endswith("/imagery/refresh") for c in call.call_args_list)
    assert call.call_args.args[0].endswith("/state")
    assert report["missing"] == ([] if result == "projected" else [result])


def test_projection_verified_raster_only(monkeypatch):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test")
    monkeypatch.setenv("RASTER_SERVICE_URL", "http://sahool-raster-service:8001")
    payload = {
        **SCOPE,
        "index": "ndvi",
        "real_data": True,
        "signed_ndvi_verified": True,
        "grid": [[0.4]],
        "grid_identity": {"geometry_revision": 7},
        "stats_basis": "source_pixels",
        "stats": {"mean": 0.45},
        "cloud_pct": 5,
        "valid_pixel_ratio": 0.86,
        "coverage_ratio": 0.95,
        "indicator_product": {
            "field_id": FIELD,
            "index": "ndvi",
            "quality_gate_passed": True,
            "source": "raster-service",
            "real_data": True,
            "estimated": False,
            "provenance": {
                "scene_id": "cdse:sh:123",
                "algorithm_version": "cdse-evalscript-sha256:" + "a" * 64,
                "qa_mask_version": "cdse-native-scl-datamask/3",
                "acquisition_datetime": TODAY.isoformat(),
            },
        },
    }
    fetch = AsyncMock(return_value=payload)
    monkeypatch.setattr(raster, "get_indicator_grid", fetch)

    def observe():
        return asyncio.run(proj.observe(raster, TENANT, FIELD, "cdse:sh:123", TODAY))

    assert observe() == (7, 0.45)
    assert fetch.call_args.kwargs["tenant_id"] == TENANT
    for key, bad in (
        ("stats_basis", "grid"),
        (
            "indicator_product",
            {
                **payload["indicator_product"],
                "provenance": {
                    **payload["indicator_product"]["provenance"],
                    "scene_id": "cdse:sh:999",
                },
            },
        ),
        ("grid_identity", {}),
        ("signed_ndvi_verified", False),
        ("tenant_id", "another"),
        ("field_id", "another"),
        ("cloud_pct", None),
    ):
        fetch.return_value = {**payload, key: bad}
        with pytest.raises(RuntimeError):
            observe()
    fetch.return_value = payload
    payload["indicator_product"]["provenance"]["scene_id"] = "cdse:sh:999"
    with pytest.raises(RuntimeError):
        observe()


def test_no_remote_job_role_or_unverified_database():
    dsn = "postgresql://sahool_app@sahool-postgres:5432/sahool?sslmode=verify-full"
    assert proj.local_dsn(dsn) == dsn
    for bad in [
        dsn.replace("sahool_app", "sahool_jobs"),
        dsn.replace("sahool-postgres", "remote"),
        dsn + "&host=other",
        dsn.replace("verify-full", "disable"),
    ]:
        with pytest.raises(RuntimeError):
            proj.local_dsn(bad)


@pytest.fixture
def projection_rows():
    before = {
        "revision": 7,
        "last_image_date": None,
        "last_image_id": None,
        "last_ndvi_date": None,
        "last_ndvi_mean": None,
    }
    after = {**before, "last_ndvi_date": TODAY, "last_ndvi_mean": 0.45}
    return before, after


def test_projection_applies_once_for_the_matching_observation(projection_rows):
    before, after = projection_rows
    assert not proj._projection_is_current(before, "cdse:sh:123", TODAY, 7, 0.45)
    assert proj._projection_is_current(after, "cdse:sh:123", TODAY, 7, 0.45)
    proj._verify_projection_readback(before, after, TODAY, 7, 0.45)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("conflict", "conflicting_measurement"),
        ("wrong_revision", "field_or_geometry_mismatch"),
        ("wrong_field", "field_or_geometry_mismatch"),
        ("stale", "newer_measurement"),
    ],
)
def test_projection_refuses_mismatched_owner_rows(projection_rows, case, reason):
    before, after = projection_rows
    row = {
        "conflict": {**after, "last_ndvi_mean": 0.5},
        "wrong_revision": {**before, "revision": 6},
        "wrong_field": None,
        "stale": {**after, "last_ndvi_date": TODAY + timedelta(days=1)},
    }[case]
    with pytest.raises(RuntimeError, match=reason):
        proj._projection_is_current(row, "cdse:sh:123", TODAY, 7, 0.45)


def test_projection_requires_owner_readback(projection_rows):
    before, _ = projection_rows
    with pytest.raises(RuntimeError, match="projection_readback_failed"):
        proj._verify_projection_readback(before, before, TODAY, 7, 0.45)
