"""Regression tests for the unified independent audit remediation PR.

Each test encodes a concrete counterexample verified against ``main``:
- field-intelligence confidence preservation with ``cloud_cover``/``rvi``,
  actual post-cloud fusion weights in provenance, and stale-data confidence downgrade.
- hourly energy-aware MPC quality propagation (``degraded`` never upgraded to
  ``verified``) and cost-ordered window selection when waiting causes zero stress.
- MSAVI negative radicand returning ``NaN`` instead of fabricated ``1.0``.
- ``SAHOOL_ENV=prod`` recognition and RS256 readiness parity with startup guard.
- ``detect_superseded`` preserving distinct ``measured_at`` observations and
  ``record_operation_offline`` flagging full-queue failures.
- ``recommendations_hub.Recommendation.to_dict()`` emitting a stable ``rec_id``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PLATFORM_DIR = ROOT / "services" / "sahool-platform"
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_field_intelligence_cloud_cover_and_rvi_do_not_collapse_confidence():
    from core.agronomic_state_engine import SignalInput, compose_field_state

    now = datetime.now(UTC).isoformat()
    state = compose_field_state(
        field_id="f-1",
        signals=[
            SignalInput(source="ndvi", value=0.65, observed_at=now),
            SignalInput(source="rvi", value=0.58, observed_at=now),
            SignalInput(source="cloud_cover", value=0.0, observed_at=now),
        ],
    )
    assert state.confidence != "none"
    assert state.confidence == "medium"


def test_field_intelligence_provenance_records_actual_post_cloud_fusion_weights():
    from core.agronomic_state_engine import SignalInput, compose_field_state

    now = datetime.now(UTC).isoformat()
    state = compose_field_state(
        field_id="f-2",
        signals=[
            SignalInput(source="ndvi", value=0.40, observed_at=now),
            SignalInput(source="rvi", value=0.70, observed_at=now),
            SignalInput(source="cloud_cover", value=80.0, observed_at=now),
        ],
    )
    vigor_prov = {
        p["source"]: p["weight"]
        for p in state.provenance
        if p.get("contributes_to") == "crop_vigor"
    }
    assert vigor_prov["ndvi"] == pytest.approx(1 / 11, abs=0.002)
    assert vigor_prov["rvi"] == pytest.approx(10 / 11, abs=0.002)


def test_field_intelligence_stale_observation_downgrades_confidence():
    from core.agronomic_state_engine import SignalInput, compose_field_state

    old = (datetime.now(UTC) - timedelta(days=20)).isoformat()
    state = compose_field_state(
        field_id="f-3",
        signals=[SignalInput(source="ndvi", value=0.62, observed_at=old)],
    )
    assert any(c.get("type") == "stale_observation" for c in state.contradictions)
    assert state.confidence == "low"


def _digest(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _base_hourly_mpc_inputs(*, quality_status: str = "verified", water_limitations=None):
    water_state = {
        "operational_eligible": True,
        "quality_status": quality_status,
        "limitations": list(water_limitations or []),
        "taw_mm": 100.0,
        "raw_mm": 40.0,
        "depletion_mm": 30.0,
        "water_state_digest": _digest("ws"),
        "weather_snapshot_digest": _digest("wx"),
        "soil_profile_digest": _digest("soil"),
        "season_state_digest": _digest("season"),
    }
    cap = {
        "status": "verified",
        "irrigation_capability_digest": _digest("cap"),
        "maximum_flow_lps": 30.0,
        "maximum_daily_depth_mm": 25.0,
        "maximum_safe_depth_mm_event": 20.0,
        "specific_energy_kwh_m3": 0.3,
        "pump_starting_kva": 25.0,
        "required_energy_load_ids": ["pump-1"],
        "required_electrical_power_kw": 54.0,
        "remaining_seasonal_volume_m3": 5000.0,
    }
    gate = {
        "status": "executable",
        "execution_allowed": True,
        "executability_digest": _digest("gate"),
    }
    forecast = [
        {
            "hour": "2026-11-29T08:00:00Z",
            "etc_mm": 0.0,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "energy_cost_per_kwh": 10.0,
            "renewable_fraction": 0.0,
            "permitted_load_ids": ["pump-1"],
            "energy_window_digest": _digest("h0"),
        },
        {
            "hour": "2026-11-29T09:00:00Z",
            "etc_mm": 0.0,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "energy_cost_per_kwh": 0.1,
            "renewable_fraction": 1.0,
            "permitted_load_ids": ["pump-1"],
            "energy_window_digest": _digest("h1"),
        },
    ]
    return water_state, cap, gate, forecast


def test_hourly_mpc_never_upgrades_degraded_water_state_to_verified():
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    ws, cap, gate, forecast = _base_hourly_mpc_inputs(
        quality_status="degraded", water_limitations=["DEGRADED_ET0"]
    )
    res = solve_hourly_energy_aware_mpc(
        tenant_id="t1",
        field_id="f1",
        season_id="s1",
        area_ha=1.0,
        canonical_water_state=ws,
        irrigation_capability=cap,
        commissioning_gate=gate,
        hourly_forecast=forecast,
        target_depletion_fraction_of_raw=0.5,
    )
    assert res.status == "degraded"
    assert "CANONICAL_WATER_STATE_DEGRADED" in res.limitations
    assert "DEGRADED_ET0" in res.limitations


def test_hourly_mpc_selects_lower_cost_window_when_waiting_causes_zero_stress():
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    ws, cap, gate, forecast = _base_hourly_mpc_inputs()
    res = solve_hourly_energy_aware_mpc(
        tenant_id="t1",
        field_id="f1",
        season_id="s1",
        area_ha=1.0,
        canonical_water_state=ws,
        irrigation_capability=cap,
        commissioning_gate=gate,
        hourly_forecast=forecast,
        target_depletion_fraction_of_raw=0.5,
    )
    assert res.status == "verified"
    assert len(res.actions) == 1
    assert res.actions[0]["hour"] == "2026-11-29T09:00:00Z"
    assert res.objectives["j4_total_energy_cost"] == pytest.approx(3.0, abs=0.05)
    assert res.objectives["j6_renewable_fraction"] == pytest.approx(1.0, abs=0.01)


def test_msavi_negative_radicand_returns_nan():
    band_math = _load("services/raster-service/band_math.py", "_test_band_math_audit")
    out = band_math.msavi(np.array([-0.01]), np.array([0.5]), np)
    assert np.isnan(out[0])


def test_detect_superseded_preserves_distinct_measured_at_observations():
    from core.offline_first import OperationKind, PendingOperation, detect_superseded

    op_am = PendingOperation(
        op_id="op-am",
        tenant_id="t1",
        user_id="u1",
        kind=OperationKind.OBSERVATION_CREATE,
        payload={
            "field_id": "f1",
            "observable_id": "soil_moisture",
            "measured_at": "2026-11-29T07:00:00Z",
        },
        created_at="2026-11-29T07:01:00Z",
    )
    op_pm = PendingOperation(
        op_id="op-pm",
        tenant_id="t1",
        user_id="u1",
        kind=OperationKind.OBSERVATION_CREATE,
        payload={
            "field_id": "f1",
            "observable_id": "soil_moisture",
            "measured_at": "2026-11-29T13:00:00Z",
        },
        created_at="2026-11-29T13:01:00Z",
    )
    assert detect_superseded([op_am, op_pm]) == []


def test_record_operation_offline_marks_failed_when_queue_is_full():
    from core.offline_first import (
        OfflineQueue,
        OperationKind,
        SyncStatus,
        record_operation_offline,
    )

    q = OfflineQueue(max_per_tenant=1)
    op1 = record_operation_offline(
        q, tenant_id="t1", user_id="u1", kind=OperationKind.OBSERVATION_CREATE, payload={"a": 1}
    )
    op2 = record_operation_offline(
        q, tenant_id="t1", user_id="u1", kind=OperationKind.OBSERVATION_CREATE, payload={"a": 2}
    )
    assert op1.status == SyncStatus.QUEUED
    assert op2.status == SyncStatus.FAILED
    assert op2.last_error == "offline_queue_full"


def test_recommendation_to_dict_emits_stable_rec_id():
    from api.recommendations_hub import Recommendation

    r = Recommendation(
        category="irrigation",
        priority="high",
        title_ar="ري وقائي",
        detail_ar="التفصيل لمحصول القمح",
        source="water_balance",
    )
    r_other_crop = Recommendation(
        category="irrigation",
        priority="high",
        title_ar="ري وقائي",
        detail_ar="التفصيل لمحصول الشعير",
        source="water_balance",
    )
    d1 = r.to_dict()
    d2 = r.to_dict()
    assert d1["rec_id"].startswith("rec_")
    assert d1["rec_id"] == d2["rec_id"]
    assert d1["rec_id"] != r_other_crop.to_dict()["rec_id"]


def test_detect_superseded_ignores_unhashable_measured_at():
    from core.offline_first import OperationKind, PendingOperation, detect_superseded

    op = PendingOperation(
        op_id="op-bad-ts",
        tenant_id="t1",
        user_id="u1",
        kind=OperationKind.OBSERVATION_CREATE,
        payload={"field_id": "f1", "observable_id": "soil_moisture", "measured_at": ["bad"]},
        created_at="2026-11-29T07:01:00Z",
    )
    assert detect_superseded([op]) == []


def test_hourly_mpc_verified_water_state_with_runoff_caveat_stays_verified():
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    ws, cap, gate, forecast = _base_hourly_mpc_inputs(
        quality_status="verified", water_limitations=["SURFACE_RUNOFF_ASSUMED_ZERO"]
    )
    res = solve_hourly_energy_aware_mpc(
        tenant_id="t1",
        field_id="f1",
        season_id="s1",
        area_ha=1.0,
        canonical_water_state=ws,
        irrigation_capability=cap,
        commissioning_gate=gate,
        hourly_forecast=forecast,
        target_depletion_fraction_of_raw=0.5,
    )
    assert res.status == "verified"
    assert res.limitations == []


def test_hourly_mpc_does_not_defer_across_midnight_when_next_day_quota_causes_stress():
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    ws, cap, gate, _ = _base_hourly_mpc_inputs(quality_status="verified")
    ws["depletion_mm"] = 30.0  # raw=40, target=20, required_refill=10 mm
    cap["maximum_daily_depth_mm"] = 6.0  # needs 2 days (today + tomorrow) to deliver 10 mm
    cap["maximum_safe_depth_mm_event"] = 6.0
    forecast = [
        {
            "hour": "2026-11-29T23:00:00Z",
            "etc_mm": 2.0,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "permitted_load_ids": ["pump-1"],
            "energy_window_digest": "d" * 64,
            "energy_cost_per_kwh": 0.50,
            "renewable_fraction": 0.0,
        },
        {
            "hour": "2026-11-30T00:00:00Z",
            "etc_mm": 4.0,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "permitted_load_ids": ["pump-1"],
            "energy_window_digest": "e" * 64,
            "energy_cost_per_kwh": 0.05,
            "renewable_fraction": 1.0,
        },
        {
            "hour": "2026-11-30T01:00:00Z",
            "etc_mm": 4.0,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "permitted_load_ids": ["pump-1"],
            "energy_window_digest": "f" * 64,
            "energy_cost_per_kwh": 0.05,
            "renewable_fraction": 1.0,
        },
        {
            "hour": "2026-11-30T02:00:00Z",
            "etc_mm": 4.0,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "permitted_load_ids": ["pump-1"],
            "energy_window_digest": "1" * 64,
            "energy_cost_per_kwh": 0.05,
            "renewable_fraction": 1.0,
        },
    ]
    res = solve_hourly_energy_aware_mpc(
        tenant_id="t1",
        field_id="f1",
        season_id="s1",
        area_ha=1.0,
        canonical_water_state=ws,
        irrigation_capability=cap,
        commissioning_gate=gate,
        hourly_forecast=forecast,
        target_depletion_fraction_of_raw=0.5,
    )
    # Must use today's 23:00Z quota so tomorrow's 6 mm daily cap does not leave crop stressed
    assert res.status == "verified"
    assert res.actions[0]["hour"] == "2026-11-29T23:00:00Z"
    assert res.objectives["j1_critical_stress_hours"] == 0


def test_hourly_mpc_does_not_defer_when_seasonal_balance_and_min_runtime_cause_stress():
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    ws, cap, gate, _ = _base_hourly_mpc_inputs(quality_status="verified")
    # raw=40, target=20, depletion=35 => required_refill=15 mm, seasonal balance=130 m3 = 13 mm
    ws["depletion_mm"] = 35.0
    cap["maximum_flow_lps"] = 30.0  # min_depth at 30m = 5.4 mm
    cap["maximum_daily_depth_mm"] = 25.0
    cap["maximum_safe_depth_mm_event"] = 10.0
    cap["remaining_seasonal_volume_m3"] = 130.0  # 13 mm for 1 ha
    forecast = [
        {
            "hour": f"2026-11-29T{h:02d}:00:00Z",
            "etc_mm": 1.5,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "permitted_load_ids": ["pump-1"],
            "energy_window_digest": _digest(f"s{h}"),
            "energy_cost_per_kwh": 0.50 if h == 8 else 0.05,
            "renewable_fraction": 0.0 if h == 8 else 1.0,
        }
        for h in range(8, 15)
    ]
    res = solve_hourly_energy_aware_mpc(
        tenant_id="t1",
        field_id="f1",
        season_id="s1",
        area_ha=1.0,
        canonical_water_state=ws,
        irrigation_capability=cap,
        commissioning_gate=gate,
        hourly_forecast=forecast,
        target_depletion_fraction_of_raw=0.5,
    )
    assert res.actions[0]["hour"] == "2026-11-29T08:00:00Z"
    assert res.objectives["j1_critical_stress_hours"] == 0


def test_hourly_mpc_seasonal_48h_counterexample_matches_13mm_zero_stress():
    """Exact 48h F5 counterexample: 130 m3 (13 mm) seasonal balance, 9 mm daily, 5 mm event."""
    from datetime import datetime, timedelta, timezone

    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    ws, cap, gate, _ = _base_hourly_mpc_inputs(quality_status="verified")
    ws["taw_mm"] = 76.0
    ws["raw_mm"] = 38.0
    ws["depletion_mm"] = 33.0
    cap["maximum_flow_lps"] = 20.0
    cap["maximum_daily_depth_mm"] = 9.0
    cap["maximum_safe_depth_mm_event"] = 5.0
    cap["remaining_seasonal_volume_m3"] = 130.0
    start = datetime(2026, 11, 29, 0, 0, tzinfo=UTC)
    forecast = []
    for i in range(48):
        dt = start + timedelta(hours=i)
        cost = 0.1 if i == 0 else (5.0 if i < 24 else 1.0)
        etc = 0.5 if 6 <= dt.hour <= 21 else 0.0
        forecast.append(
            {
                "hour": dt.isoformat().replace("+00:00", "Z"),
                "etc_mm": etc,
                "effective_rain_mm": 0.0,
                "maximum_available_power_kw": 100.0,
                "maximum_starting_kva": 100.0,
                "permitted_load_ids": ["pump-1"],
                "energy_window_digest": _digest(f"f5-{i}"),
                "energy_cost_per_kwh": cost,
                "renewable_fraction": 0.0,
            }
        )
    res = solve_hourly_energy_aware_mpc(
        tenant_id="t1",
        field_id="f1",
        season_id="s1",
        area_ha=1.0,
        canonical_water_state=ws,
        irrigation_capability=cap,
        commissioning_gate=gate,
        hourly_forecast=forecast,
        target_depletion_fraction_of_raw=0.5,
    )
    assert res.scheduled_irrigation_mm == 13.0
    assert res.objectives["j1_critical_stress_hours"] == 0


def test_irrigation_mpc_latest_ledger_depletion_joins_fields_on_field_id():
    src = (ROOT / "services/sahool-platform/api/routers/irrigation_mpc.py").read_text(
        encoding="utf-8"
    )
    assert "ON f.field_id = wl.field_id" in src
    assert "ON f.id = wl.field_id" not in src, (
        "fields primary key is field_id, not id; joining on f.id breaks valid water_ledger reads"
    )


def _solve_hourly(ws, cap, gate, forecast):
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    return solve_hourly_energy_aware_mpc(
        tenant_id="t1",
        field_id="f1",
        season_id="s1",
        area_ha=1.0,
        canonical_water_state=ws,
        irrigation_capability=cap,
        commissioning_gate=gate,
        hourly_forecast=forecast,
        target_depletion_fraction_of_raw=0.5,
    )


def test_hourly_mpc_degraded_water_state_is_not_labelled_energy_constrained():
    """تدهور حالة الماء قيدُ بيانات لا قيدُ طاقة: كلّ النوافذ ممكنة طاقيّاً ⇒ الحالة التشغيليّة
    NORMAL_OPTIMIZATION، ويبقى التدهور في ``limitations`` و``status=degraded``."""
    ws, cap, gate, forecast = _base_hourly_mpc_inputs(
        quality_status="degraded", water_limitations=["DEGRADED_ET0"]
    )
    res = _solve_hourly(ws, cap, gate, forecast)
    assert res.status == "degraded"
    assert "CANONICAL_WATER_STATE_DEGRADED" in res.limitations
    assert "DEGRADED_ET0" in res.limitations
    assert res.operating_state == "NORMAL_OPTIMIZATION", (
        "a water-state limitation with every hour energy-feasible must not read as ENERGY_CONSTRAINED"
    )


def test_hourly_mpc_energy_infeasible_hour_is_energy_constrained():
    ws, cap, gate, forecast = _base_hourly_mpc_inputs()
    forecast[0]["maximum_available_power_kw"] = 1.0  # أقلّ من قدرة المضخّة ⇒ ساعة غير ممكنة
    res = _solve_hourly(ws, cap, gate, forecast)
    assert res.operating_state == "ENERGY_CONSTRAINED"


@pytest.mark.parametrize(
    ("raw_limitations", "expected"),
    [
        ("DEGRADED_ET0", ["DEGRADED_ET0"]),
        (("DEGRADED_ET0", "STALE_LEDGER"), ["DEGRADED_ET0", "STALE_LEDGER"]),
        ({"DEGRADED_ET0": True}, []),
        (7, []),
    ],
)
def test_hourly_mpc_water_limitations_shape_is_normalized(raw_limitations, expected):
    """سلسلة مفردة تُلَفّ (لا تُفكَّك حروفاً)، list/tuple تُقبَل، وغيرها يُتجاهَل."""
    ws, cap, gate, forecast = _base_hourly_mpc_inputs(quality_status="degraded")
    ws["limitations"] = raw_limitations
    res = _solve_hourly(ws, cap, gate, forecast)
    water_lims = [x for x in res.limitations if x != "CANONICAL_WATER_STATE_DEGRADED"]
    water_lims = [x for x in water_lims if not x.startswith("HOURLY_CAPABILITY_")]
    assert water_lims == expected


def test_irrigation_mpc_latest_ledger_depletion_joins_fields_within_tenant():
    """IRR-MPC-LEDGER: الضمّ على field_id وحده يثق بأنّ RLS يعزل الجدولين؛ ``fields.tenant_id``
    قابل لـNULL (v9_foundation) و``field_id`` نصّ حرّ ⇒ نُقيّد الضمّ بالمستأجر نفسه صراحةً
    (نمط ``lab_store.list_samples``) دفاعاً في العمق."""
    src = (ROOT / "services/sahool-platform/api/routers/irrigation_mpc.py").read_text(
        encoding="utf-8"
    )
    assert "ON f.field_id = wl.field_id AND f.tenant_id = wl.tenant_id" in src
