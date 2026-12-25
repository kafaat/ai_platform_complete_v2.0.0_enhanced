"""اختبار جسر وراوتر متحكّم الريّ الهرميّ المعجميّ (P1.1b) — نقيّ حتميّ.

يغطّي:
- بناء المرشّح (`build_mpc_candidate`): الشكل + انتشار النَّسَب الكامل (content_digest 64-hex +
  idempotency_key + solver_version + candidate_lineage_id) + النوع irrigation_mpc + توصية-فقط.
- الإصدار (`emit_mpc_candidate`): مُطفأ افتراضيّاً (لا مسّ للشبكة) · فاشل-مُغلَق على الطوارئ ·
  candidate_created عند التمكين مع مركز قرار موثوق (mock) و execution_allowed=False دائماً.
- الراوتر (`irrigation_mpc_plan`/`capabilities`): استدعاء المعالِج مباشرةً بمستخدم وهميّ —
  عزل المستأجِر من المستخدم لا الجسم · قراءة الدفتر الغائبة ⇒ 0 + تدهور مُعلَن (لا اختلاق) ·
  submit بلا تمكين ⇒ disabled · القدرات لا تصل لأسماء خاصّة.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys

import pytest

pytestmark = pytest.mark.unit

# الراوتر يستورد api.main (FastAPI). بيئة اختبارات الوحدة في CI منطق صرف بلا FastAPI،
# فتخطّى اختبارات الراوتر هناك. اختبارات الجسر/الحلّال نقيّة فتبقى عاملة دائماً.
_HAS_FASTAPI = importlib.util.find_spec("fastapi") is not None
_requires_fastapi = pytest.mark.skipif(
    not _HAS_FASTAPI, reason="fastapi/api.main not importable in the pure-logic unit env"
)

_PLATFORM = os.path.join(os.path.dirname(__file__), "..", "services/sahool-platform")
if _PLATFORM not in sys.path:
    sys.path.insert(0, _PLATFORM)

from api.irrigation_mpc import ForecastDay  # noqa: E402
from api.lexicographic_irrigation_mpc import (  # noqa: E402
    OperatingState,
    solve_lexicographic_irrigation,
)
from api.lexicographic_mpc_bridge import (  # noqa: E402
    bridge_enabled,
    build_mpc_candidate,
    emit_mpc_candidate,
)


def _dry(n=7, et0=10.0, kc=1.0, rain=0.0):
    return [ForecastDay(et0_mm=et0, kc=kc, rain_mm=rain) for _ in range(n)]


def _decision(**overrides):
    kwargs = dict(
        forecast=_dry(),
        taw_mm=100.0,
        raw_fraction=0.5,
        initial_depletion_mm=45.0,
        tenant_id="t1",
        field_id="fld_a",
        season_id="s1",
        crop="maize",
        growth_stage="flowering",
    )
    kwargs.update(overrides)
    return solve_lexicographic_irrigation(**kwargs)


# ─────────────────────────── build_mpc_candidate ───────────────────────────


def test_candidate_shape_and_lineage_propagation():
    d = _decision()
    decision_id, lineage, candidate = build_mpc_candidate(d)

    assert candidate["decision_type"] == "irrigation_mpc"
    assert candidate["stage"] == "candidate"
    assert candidate["field_id"] == "fld_a"
    assert candidate["season_id"] == "s1"
    assert decision_id == "mpcdec_" + d.content_digest[:24]
    assert lineage == d.candidate_lineage_id

    # النَّسَب الكامل مُنتشِر على مستوى القمّة (يسهل ربطه في السلسلة).
    assert candidate["content_digest"] == d.content_digest
    assert len(candidate["content_digest"]) == 64  # sha256 كامل، لا مبتور
    assert candidate["idempotency_key"] == d.idempotency_key
    assert candidate["solver_version"] == d.solver_version
    assert candidate["candidate_lineage_id"] == d.candidate_lineage_id

    # توصية-فقط: النَّسَب يدخل decision_value أيضاً فينتقل عبر السلسلة.
    value = candidate["decision_value"]
    assert value["requires_human_review"] is True
    assert value["source_type"] == "lexicographic_mpc"
    assert value["source_id"] == f"fld_a:{d.content_digest[:16]}"


def test_distinct_decisions_yield_distinct_candidate_ids():
    # قرارات مختلفة (استنزاف مختلف) ⇒ decision_id/lineage مختلفان (لا تصادم P0).
    a = _decision(initial_depletion_mm=45.0)
    b = _decision(initial_depletion_mm=60.0)
    da, la, _ = build_mpc_candidate(a)
    db, lb, _ = build_mpc_candidate(b)
    assert da != db
    assert la != lb


def test_same_inputs_stable_idempotency_key():
    a = _decision()
    b = _decision()
    _, _, ca = build_mpc_candidate(a)
    _, _, cb = build_mpc_candidate(b)
    assert ca["idempotency_key"] == cb["idempotency_key"]  # نفس المُدخلات ⇒ نفس الخانة المنطقيّة


# ─────────────────────────── emit_mpc_candidate ───────────────────────────


def test_emit_disabled_by_default(monkeypatch):
    monkeypatch.delenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", raising=False)
    assert bridge_enabled() is False
    out = asyncio.run(emit_mpc_candidate(_decision(), tenant_id="t1"))
    assert out == {"status": "disabled"}


def test_emit_fail_closed_on_emergency(monkeypatch):
    monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "true")
    # حقائق غير صالحة ⇒ EMERGENCY_FAIL_CLOSED.
    d = solve_lexicographic_irrigation(
        forecast=[], taw_mm=100.0, raw_fraction=0.5, initial_depletion_mm=0.0, field_id="fld_x"
    )
    assert d.operating_state is OperatingState.EMERGENCY_FAIL_CLOSED
    out = asyncio.run(emit_mpc_candidate(d, tenant_id="t1"))
    assert out["status"] == "fail_closed"


def test_emit_creates_candidate_with_mocked_center(monkeypatch):
    monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "true")
    captured = {}

    async def _fake_record(payload, *, tenant_id=None):
        captured["payload"] = payload
        captured["tenant_id"] = tenant_id
        return {"persisted": True, "authoritative": True}

    import api.decision_service_client as dsc

    monkeypatch.setattr(dsc, "record_decision", _fake_record)

    d = _decision()
    out = asyncio.run(emit_mpc_candidate(d, tenant_id="t1"))
    assert out["status"] == "candidate_created"
    assert out["execution_allowed"] is False  # توصية-فقط بنيويّاً
    assert out["content_digest"] == d.content_digest
    assert out["idempotency_key"] == d.idempotency_key
    # عزل المستأجِر: يُمرَّر إلى مركز القرار.
    assert captured["tenant_id"] == "t1"
    assert captured["payload"]["decision_type"] == "irrigation_mpc"


def test_emit_not_authoritative_is_surfaced(monkeypatch):
    monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "true")

    async def _fake_record(payload, *, tenant_id=None):
        return {"persisted": False}

    import api.decision_service_client as dsc

    monkeypatch.setattr(dsc, "record_decision", _fake_record)

    out = asyncio.run(emit_mpc_candidate(_decision(), tenant_id="t1"))
    assert out["status"] == "candidate_not_authoritative"


# ─────────────────────────── الراوتر (استدعاء المعالِج) ───────────────────────────


class _User:
    tenant_id = "tenant-42"


def _canonical_state(
    *,
    horizon_days: int = 7,
    operational_eligible: bool = True,
    depletion_confidence: float | None = None,
    quality_status: str | None = None,
):
    """لقطةٌ قانونيّة كاملة — من **النوع الحقيقيّ** لا من قاموسٍ يشبهه.

    بديلٌ بقاموسٍ كان سيمرّ على تغيّرِ حقلٍ في `CanonicalWaterState`، وهو بالضبط صنفُ
    «البديلُ يفترض الجوابَ الذي يدّعي قياسه».
    """
    from api.canonical_water_state import CanonicalWaterState

    return CanonicalWaterState(
        schema_version="sahool.canonical_water_state.v1",
        tenant_id="tenant-42",
        field_id="fld_a",
        season_id="s1",
        crop="maize",
        growth_stage="flowering",
        depletion_mm=45.0,
        depletion_confidence=depletion_confidence,
        ledger_date="2026-07-13",
        ledger_age_hours=3.0,
        taw_mm=100.0,
        raw_fraction=0.5,
        raw_mm=50.0,
        root_depth_m=0.9,
        soil_texture="governed_hydraulic_profile",
        forecast=[
            {"date": f"2026-07-{13 + i}", "et0_mm": 10.0, "kc": 1.0, "rain_mm": 0.0}
            for i in range(horizon_days)
        ],
        evidence={"location": {"lat": 15.0, "lon": 44.0}},
        quality_status=quality_status or ("verified" if operational_eligible else "degraded"),
        operational_eligible=operational_eligible,
        limitations=[] if operational_eligible else ["water ledger stale: 96.0h > 48h"],
        water_state_digest="a" * 64,
        weather_snapshot_digest="b" * 64,
        soil_profile_digest="c" * 64,
        season_state_digest="d" * 64,
    )


@_requires_fastapi
def test_route_plan_blocks_when_no_ground_truth_depletion(monkeypatch):
    """P1.1c: غياب Dr مرجعيّ ⇒ blocked (لا اختلاق صفر، لا قرار قابل للإرسال)."""
    import api.routers.irrigation_mpc as route

    async def _no_ledger(tenant_id, field_id):
        return None  # لا صفّ دفتر

    monkeypatch.setattr(route, "_latest_ledger_depletion", _no_ledger)

    req = route.MpcPlanRequest(
        field_id="fld_a",
        forecast=[route.ForecastDayIn(et0_mm=10.0, kc=1.0)],
        taw_mm=100.0,
        crop="maize",
        growth_stage="flowering",
    )
    out = asyncio.run(route.irrigation_mpc_plan(req, user=_User()))
    assert out["status"] == "blocked"
    assert out["reason"] == "no_ground_truth_depletion"
    assert "decision" not in out  # لا قرار مُختلَق


@_requires_fastapi
def test_route_plan_reads_ledger_when_depletion_absent(monkeypatch):
    """Ledger Dr seeds a simulation; client TAW/weather never become operational facts."""
    import api.routers.irrigation_mpc as route

    async def _ledger(tenant_id, field_id):
        return 55.0

    monkeypatch.setattr(route, "_latest_ledger_depletion", _ledger)

    req = route.MpcPlanRequest(
        field_id="fld_a",
        forecast=[route.ForecastDayIn(et0_mm=10.0, kc=1.0)],
        taw_mm=100.0,
    )
    out = asyncio.run(route.irrigation_mpc_plan(req, user=_User()))
    assert out["depletion_source"] == "water_ledger"
    assert out["mode"] == "simulation"
    assert out["decision"]["tenant_id"] == "tenant-42"  # من المستخدم لا الجسم


@_requires_fastapi
def test_route_plan_manual_depletion_is_simulation_and_submit_rejected(monkeypatch):
    """P1.1c: تمرير initial_depletion صراحةً ⇒ محاكاة؛ submit لا يُصدِر مرشّحاً محكوماً."""
    import api.routers.irrigation_mpc as route

    async def _ledger(tenant_id, field_id):
        raise AssertionError("must not read ledger when depletion is client-supplied")

    monkeypatch.setattr(route, "_latest_ledger_depletion", _ledger)
    monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "true")

    req = route.MpcPlanRequest(
        field_id="fld_a",
        forecast=[route.ForecastDayIn(et0_mm=10.0, kc=1.0)],
        taw_mm=100.0,
        initial_depletion_mm=40.0,  # حقيقة عميل ⇒ محاكاة
        submit=True,
    )
    out = asyncio.run(route.irrigation_mpc_plan(req, user=_User()))
    assert out["mode"] == "simulation"
    assert out["depletion_source"] == "request_simulation"
    assert out["emit"]["status"] == "rejected_simulation"  # لا مرشّح من محاكاة


@_requires_fastapi
def test_route_plan_rejects_illegal_bounds():
    """P1.1c: العقد يرفض القيم غير القانونيّة مبكّراً (422 عبر Pydantic)."""
    import api.routers.irrigation_mpc as route
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        route.MpcPlanRequest(
            field_id="fld_a",
            forecast=[route.ForecastDayIn(et0_mm=10.0, kc=1.0)],
            taw_mm=-5.0,  # TAW سالب ⇒ مرفوض
        )
    with pytest.raises(pydantic.ValidationError):
        route.ForecastDayIn(et0_mm=-1.0, kc=1.0)  # ET0 سالب ⇒ مرفوض
    with pytest.raises(pydantic.ValidationError):
        route.MpcPlanRequest(
            field_id="fld_a",
            forecast=[route.ForecastDayIn(et0_mm=10.0, kc=1.0)],
            taw_mm=100.0,
            raw_fraction=1.5,  # خارج (0,1] ⇒ مرفوض
        )


@_requires_fastapi
@pytest.mark.parametrize("enabled", ["false", "true"])
@pytest.mark.parametrize("taw,et0", [(120.0, 0.0), (60.0, 20.0)])
def test_route_plan_ledger_seed_cannot_emit_client_facts(monkeypatch, enabled, taw, et0):
    from unittest.mock import AsyncMock

    import api.routers.irrigation_mpc as route

    async def _ledger(tenant_id, field_id):
        return 55.0

    monkeypatch.setattr(route, "_latest_ledger_depletion", _ledger)
    monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", enabled)
    emit = AsyncMock()
    monkeypatch.setattr(route, "emit_mpc_candidate", emit)

    req = route.MpcPlanRequest(
        field_id="fld_a",
        forecast=[route.ForecastDayIn(et0_mm=et0, kc=1.0)],
        taw_mm=taw,
        submit=True,
    )
    out = asyncio.run(route.irrigation_mpc_plan(req, user=_User()))
    assert out["mode"] == "simulation"
    assert out["execution_allowed"] is False
    assert out["emit"]["status"] == "rejected_simulation"
    emit.assert_not_awaited()


@_requires_fastapi
def test_route_capabilities_no_private_leak():
    import api.routers.irrigation_mpc as route

    out = asyncio.run(route.irrigation_mpc_capabilities(user=_User()))
    assert out["execution_allowed"] is False
    assert out["recommendation_only"] is True
    assert "yield_ky_forecast_horizon" in out["modeled_capabilities"]
    assert "predicted_energy_kwh" in out["not_modeled"]


# ─────────────────── P1.1c-b: مصدرة الحقائق الخادميّة + فصل المسارات ───────────────────


@_requires_fastapi
def test_route_simulate_never_emits(monkeypatch):
    """/simulate بحقائق يدويّة ⇒ scenario، لا يُصدِر مرشّحاً محكوماً أبداً."""
    import api.routers.irrigation_mpc as route

    monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "true")
    req = route.SimulateRequest(
        field_id="fld_a",
        forecast=[route.ForecastDayIn(et0_mm=10.0, kc=1.0)],
        taw_mm=100.0,
        initial_depletion_mm=45.0,
        crop="maize",
        growth_stage="flowering",
    )
    out = asyncio.run(route.irrigation_mpc_simulate(req, user=_User()))
    assert out["mode"] == "simulation"
    assert out["emit"]["status"] == "not_applicable_simulation"


@_requires_fastapi
def test_route_recommendation_blocks_on_missing_sor_facts(monkeypatch):
    """P1.1c-b: نقص أيّ حقيقة SoR ⇒ blocked مع قائمة الناقص (لا تلفيق)."""
    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    async def _blocked_canonical(u, f, h):
        # المُنتِجُ القانونيّ يُرجِع حمولةَ حجبٍ **مُسمّاة** بدل قائمةِ ناقصٍ عامّة.
        return {"status": "blocked", "reason": "canonical_rain_incomplete", "season_id": "s1"}

    async def _no_bindings(t, f):
        return []  # H5.1: unbound field ⇒ no salinity limit, proceed to ground-truth checks

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _no_bindings)
    monkeypatch.setattr(route, "_source_canonical_water", _blocked_canonical)

    req = route.RecommendationRequest(horizon_days=7)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert out["status"] == "blocked"
    # السببُ يُمرَّر كما هو: أدقُّ من `insufficient_ground_truth` عامّاً.
    assert out["reason"] == "canonical_rain_incomplete"


@_requires_fastapi
def test_route_recommendation_blocks_on_unowned_field(monkeypatch):
    import api.routers.irrigation_mpc as route

    async def _not_owned(t, f):
        return False

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _not_owned)
    req = route.RecommendationRequest()
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_x", req, user=_User()))
    assert out["status"] == "blocked"
    assert out["reason"] == "field_not_owned"


@_requires_fastapi
def test_route_recommendation_operational_with_full_sor_facts(monkeypatch):
    """كلّ الحقائق مُصدَّرة من SoR ⇒ عمليّ + بصمات لقطات + إصدار محكوم (جسر مموّه)."""
    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    state = _canonical_state()

    async def _canonical(user, field_id, horizon_days):
        assert (user.tenant_id, field_id, horizon_days) == (state.tenant_id, state.field_id, 7)
        return state

    async def _no_bindings(t, f):
        return []  # H5.1: unbound field ⇒ no salinity limit to enforce

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _no_bindings)
    monkeypatch.setattr(route, "_source_canonical_water", _canonical)
    monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "true")

    captured = {}

    async def _fake_record(payload, *, tenant_id=None):
        captured["payload"] = payload
        captured["tenant_id"] = tenant_id
        return {"persisted": True, "authoritative": True}

    import api.decision_service_client as dsc

    monkeypatch.setattr(dsc, "record_decision", _fake_record)

    req = route.RecommendationRequest(horizon_days=7, submit=True)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert out["mode"] == "operational"
    prov = out["facts_provenance"]
    # النَّسَبُ يسمّي المُنتِجَ الذي بُني عليه القرارُ فعلاً: لقطةٌ واحدة متّسقة، لا
    # ثلاثةُ مصادرَ قد تلتقط لحظاتٍ مختلفة.
    assert prov["depletion_source"] == "canonical_water_state"
    assert prov["taw_source"] == "canonical_root_zone_profile"
    assert prov["forecast_source"] == "canonical_water_state"
    # H5.1: unbound field is recorded honestly (governance not applicable, not enforced).
    assert prov["water_salinity"]["mode"] == "unbound_no_active_source_assignment"
    assert prov["water_salinity"]["enforced"] is False
    assert prov["ledger_snapshot_hash"] == state.water_state_digest
    assert prov["weather_snapshot_hash"] == state.weather_snapshot_digest
    assert prov["soil_snapshot_hash"] == state.soil_profile_digest
    # الإصدار العمليّ يمرّ للجسر (تنفيذ ممنوع بنيويّاً).
    assert out["emit"]["status"] == "candidate_created"
    assert out["emit"]["execution_allowed"] is False
    assert captured["tenant_id"] == state.tenant_id


@_requires_fastapi
@pytest.mark.parametrize(
    ("quality", "ec", "days_from_now", "expected_reason"),
    [
        (None, None, 0, "WATER_QUALITY_NOT_DECISION_GRADE"),
        ("field_validated", None, -1, "WATER_QUALITY_EC_REQUIRED"),
        ("certified", 2.0, 1, "WATER_QUALITY_TIMESTAMP_INVALID"),
    ],
)
def test_route_recommendation_blocks_on_server_bound_salinity(
    monkeypatch, quality, ec, days_from_now, expected_reason
):
    """H5.1: a server-bound source whose gate blocks (e.g. only estimated sample) ⇒ blocked
    BEFORE any ground-truth read, with per-source verdicts and expert review — the source is
    derived from the binding, never from the client."""
    from datetime import UTC, datetime, timedelta

    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    async def _bound_source(t, f):
        sample = {
            "quality": quality,
            "ec_ds_m": ec,
            "sampled_at": datetime.now(UTC) + timedelta(days=days_from_now),
        }
        return [
            {
                "water_source_id": "src-1",
                "priority": 1,
                "mixing_ratio": None,
                "maximum_allowed_ec_ds_m": 3.0,
                "water_quality": sample if quality else None,
                "non_decision_grade_sample_present": quality is None,
            }
        ]

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _bound_source)

    req = route.RecommendationRequest(horizon_days=7)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert out["status"] == "blocked"
    assert out["reason"] == "water_salinity_gate_blocked"
    assert out["requires_expert_review"] is True
    verdict = out["source_verdicts"][0]
    assert verdict["water_source_id"] == "src-1"
    assert verdict["blocking_reasons"] == [expected_reason]


def _blend_bindings(limit_ec_ds_m: float):
    """Two server-bound wells blended 50/50 with fresh certified EC samples (1.0 and 3.0 dS/m)."""
    from datetime import UTC, datetime, timedelta

    sampled_at = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    return [
        {
            "water_source_id": sid,
            "priority": prio,
            "mixing_ratio": 0.5,
            "maximum_allowed_ec_ds_m": limit_ec_ds_m,
            "water_quality": {"ec_ds_m": ec, "sampled_at": sampled_at, "quality": "certified"},
            "non_decision_grade_sample_present": False,
        }
        for sid, prio, ec in (("well-a", 1, 1.0), ("well-b", 2, 3.0))
    ]


@_requires_fastapi
def test_route_recommendation_reports_blend_water_quality(monkeypatch):
    """WELL-BLEND-WATER-QUALITY-NOT-COMPUTED-01: the served recommendation reports the quality of
    the blend actually applied — EC volume-weighted (1.0/3.0 at 50/50 ⇒ 2.0 dS/m) and SAR
    honestly not computable (no ion concentrations recorded), not ``mixing_ratio`` echoed raw."""
    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    async def _bound(t, f):
        return _blend_bindings(limit_ec_ds_m=3.5)

    async def _canonical(u, f, h):
        return _canonical_state(horizon_days=h)

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _bound)
    monkeypatch.setattr(route, "_source_canonical_water", _canonical)

    req = route.RecommendationRequest(horizon_days=7)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert out["mode"] == "operational"
    salinity = out["facts_provenance"]["water_salinity"]
    assert salinity["mode"] == "server_bound_sources"
    blend = salinity["blend_water_quality"]
    assert blend["ec_ds_m"]["value"] == 2.0
    assert blend["sar"]["status"] == "not_computable"
    assert blend["sar"]["value"] is None
    assert blend["sar"]["reason"] == "source_ions_missing"
    assert blend["gate_effect"] == "advisory_worst_source_gate_unchanged"


@_requires_fastapi
@pytest.mark.parametrize("role", ["agronomist", "viewer"])
def test_route_names_recorders_under_review_to_specialists_outside_the_decision(monkeypatch, role):
    """ADR-0045 item 20: a clear source with a recorder under review. The decision, which may be
    stored, carries the count; the ids go beside it, only to a caller who may approve samples."""
    import json
    from types import SimpleNamespace

    import api.routers.irrigation_mpc as route
    from core.canonical_schemas import UserRole

    async def _owned(t, f):
        return True

    async def _bound(t, f):
        first, second = _blend_bindings(limit_ec_ds_m=3.5)
        return [{**first, "stop_review_recorders": ["recorder-7"]}, second]

    async def _canonical(u, f, h):
        return _canonical_state(horizon_days=h)

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _bound)
    monkeypatch.setattr(route, "_source_canonical_water", _canonical)

    user = SimpleNamespace(tenant_id="tenant-42", role=UserRole(role), is_active=True)
    req = route.RecommendationRequest(horizon_days=7)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=user))
    assert out["mode"] == "operational"
    verdicts = out["facts_provenance"]["water_salinity"]["source_verdicts"]
    assert [v["stop_review_count"] for v in verdicts] == [1, 0]
    named = out.pop("stop_review_recorders", None)
    assert named == ({"well-a": ["recorder-7"]} if role == "agronomist" else None)
    assert "recorder-7" not in json.dumps(out, default=str)


@_requires_fastapi
def test_route_blend_quality_does_not_relax_the_worst_source_gate(monkeypatch):
    """A blend EC (2.0) under the limit (2.5) must not un-block a source (3.0) that exceeds it."""
    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    async def _bound(t, f):
        return _blend_bindings(limit_ec_ds_m=2.5)

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _bound)

    req = route.RecommendationRequest(horizon_days=7)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert out["status"] == "blocked"
    assert out["reason"] == "water_salinity_gate_blocked"
    assert out["blend_water_quality"]["ec_ds_m"]["value"] == 2.0


@_requires_fastapi
def test_route_recommendation_rejects_client_source_steering(monkeypatch):
    """H5.1: a client-supplied water_source_id that is NOT the field's active binding is rejected
    (anti-steering) — the client cannot point the gate at a cleaner source."""
    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    async def _bound_other(t, f):
        return [
            {
                "water_source_id": "real-src",
                "priority": 1,
                "mixing_ratio": None,
                "maximum_allowed_ec_ds_m": None,
                "water_quality": None,
                "non_decision_grade_sample_present": False,
            }
        ]

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _bound_other)

    req = route.RecommendationRequest(horizon_days=7, water_source_id="attacker-picked-src")
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert out["status"] == "blocked"
    assert out["reason"] == "water_source_binding_mismatch"


# ───────── الوصلُ: النقطةُ المُحكَمة صارت المسارَ الحيّ، وشروطُها لا تُخفَّف ─────────
# كان مصدرا التربة والطقس `return None` **بلا شرط**، فتُرجِع هذه النقطةُ blocked دائماً
# ولا تُختبَر إلّا بحقن — أي أنّ البابَ المُحكَم مقفلٌ بنيويّاً والمفتوحَ الوحيدَ هو
# `/plan` الذي لا يفحص شيئاً. هذه الكتلةُ تحرس ما يجب ألّا ينحلّ بعد الوصل.


@_requires_fastapi
def test_the_hardened_route_has_no_unconditionally_disabled_fact_source():
    """حارسُ انحدارٍ مُشتقٌّ من `ast`: `return None` بلا شرط يُعيد قفلَ الباب.

    يُقاس على الشجرة النحويّة لا على النصّ، فلا يُخدَع بتعليقٍ ولا يبيت باسمٍ جديد.
    """
    import ast
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1]
        / "services"
        / "sahool-platform"
        / "api"
        / "routers"
        / "irrigation_mpc.py"
    ).read_text(encoding="utf-8")

    dead = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("_source_"):
            continue
        body = [n for n in node.body if not isinstance(n, ast.Expr)]  # docstring مُستثنى
        # الشرطُ على **أوّل** جملة لا على كون الجسد جملةً واحدة: صياغتي الأولى اشترطت
        # `len(body) == 1` فمرّت عليها طفرةٌ تضع `return None` **قبل** جسدٍ سليم —
        # عطلٌ مزروع واختبارٌ أخضر. كشفها التكذيبُ، فالخاصّيّة: لا عودةَ غيرَ مشروطة أوّلاً.
        if (
            body
            and isinstance(body[0], ast.Return)
            and isinstance(body[0].value, ast.Constant)
            and body[0].value.value is None
        ):
            dead.append(node.name)
    assert not dead, (
        f"مصادرُ حقائقَ مُعطَّلةٌ بنيويّاً: {dead}. كلٌّ منها تجعل التوصيةَ العمليّة "
        "blocked دائماً، فيبقى المسارُ الوحيدُ المُصدِر هو الذي لا يفحص الحقائق."
    )


@_requires_fastapi
def test_a_degraded_canonical_snapshot_cannot_become_an_operational_candidate(monkeypatch):
    """`operational_eligible=False` حكمُ المُنتِج على لقطتِه — وتجاهلُه يُعيد ما أُزيل.

    دفترٌ بائت يُنتِج لقطةً صالحةَ الشكل، فلو مرّت لأصدرت مرشّحاً محكوماً بسلطةٍ أقوى
    من دليلها — وهو بعينه سببُ قطعِ الإصدار عن `/plan`.
    """
    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    async def _no_bindings(t, f):
        return []

    async def _degraded(u, f, h):
        return _canonical_state(horizon_days=h, operational_eligible=False)

    emitted = []

    async def _never(*args, **kwargs):
        emitted.append(args)
        return {"status": "candidate_created"}

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _no_bindings)
    monkeypatch.setattr(route, "_source_canonical_water", _degraded)
    monkeypatch.setattr(route, "emit_mpc_candidate", _never)
    monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "true")

    req = route.RecommendationRequest(horizon_days=7, submit=True)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert out["status"] == "blocked"
    assert out["reason"] == "canonical_water_state_not_operational"
    assert out["limitations"] == ["water ledger stale: 96.0h > 48h"]
    assert emitted == [], "أُصدِر مرشّحٌ محكوم من لقطةٍ أعلن مُنتِجُها أنّها غيرُ صالحةٍ للتشغيل"


@_requires_fastapi
def test_the_decision_is_built_from_the_canonical_snapshot_not_from_request_fields(monkeypatch):
    """الحقائقُ الفيزيائيّة من اللقطة وحدَها: `raw_fraction` في الطلب لا يُزيح TAW/RAW.

    `RecommendationRequest` ما زال يحمل `raw_fraction`، فبلا هذا الشاهد يمكن أن يعود
    توجيهُ العميل من بابٍ خلفيّ بينما يبقى النَّسَبُ يقول «قانونيّ».
    """
    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    async def _no_bindings(t, f):
        return []

    async def _canonical(u, f, h):
        return _canonical_state(horizon_days=h)

    captured = {}
    real_solver = route.solve_lexicographic_irrigation

    def _spy(**kwargs):
        captured.update(kwargs)
        return real_solver(**kwargs)

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _no_bindings)
    monkeypatch.setattr(route, "_source_canonical_water", _canonical)
    monkeypatch.setattr(route, "solve_lexicographic_irrigation", _spy)

    # قيمةٌ مخالفةٌ عمداً للقطة (0.5): لو سُمِع الطلبُ لظهرت 0.9.
    req = route.RecommendationRequest(horizon_days=7, raw_fraction=0.9)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))

    assert out["mode"] == "operational"
    assert captured["taw_mm"] == 100.0
    assert captured["raw_fraction"] == 0.5, "حقيقةٌ فيزيائيّة من العميل أزاحت اللقطة القانونيّة"
    assert captured["initial_depletion_mm"] == 45.0
    assert len(captured["forecast"]) == 7


# MPC-OPERATIONAL-ROUTE-DROPS-CONFIDENCE-AND-DEGRADATION-01 — عبر المسار التشغيليّ نفسه، لا المُحلِّل وحده.
def _operational(monkeypatch, **canonical_kw):
    import api.routers.irrigation_mpc as route

    async def _owned(t, f):
        return True

    async def _canonical(u, f, h):
        return _canonical_state(horizon_days=h, **canonical_kw)

    async def _no_bindings(t, f):
        return []

    monkeypatch.setattr(route, "_field_belongs_to_tenant", _owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", _no_bindings)
    monkeypatch.setattr(route, "_source_canonical_water", _canonical)
    req = route.RecommendationRequest(horizon_days=7)
    return asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))


@_requires_fastapi
@pytest.mark.parametrize(
    ("canonical_kw", "why"),
    [
        ({"depletion_confidence": 0.4}, "ثقةُ دفترٍ منخفضة (قيدٌ بافتراضات: ريٌّ غير مرصود…)"),
        (
            {"depletion_confidence": 0.9, "quality_status": "degraded"},
            "لقطةٌ تشغيليّة متدهورة (ET0 بلا PM)",
        ),
    ],
)
def test_operational_route_applies_the_degraded_policy(monkeypatch, canonical_kw, why):
    out = _operational(monkeypatch, **canonical_kw)
    decision = out["decision"]
    assert out["mode"] == "operational"
    # اللقطةُ في مرحلة إزهار تحت إجهاد ⇒ حمايةُ المحصول تبقى الفعل (أولويّةٌ مقصودة)،
    # والتدهورُ لا يسقط معها: سببُه معلنٌ وسقفُ الثقة مطبَّق.
    assert decision["operating_state"] == "CROP_PROTECTION"
    assert "DATA_DEGRADED" in decision["reason_codes"], why
    assert decision["confidence"] <= 0.4
    prov = out["facts_provenance"]
    assert prov["depletion_confidence"] == canonical_kw["depletion_confidence"]
    # طريقةُ ET0 لكلّ يوم تُقرأ من الاستجابة نفسها (مراجعة Copilot على #1142).
    assert len(prov["et0_methods"]) == 7
    assert prov["canonical_quality_status"] == canonical_kw.get("quality_status", "verified")


@_requires_fastapi
def test_operational_route_keeps_normal_optimisation_for_verified_confident_state(monkeypatch):
    """الضابط: لقطةٌ موثّقة بثقة عالية لا تُدهوَر — الإصلاحُ لا يُعمِّم الحذر."""
    out = _operational(monkeypatch, depletion_confidence=0.9)
    assert out["decision"]["operating_state"] != "DATA_DEGRADED"
    assert "DATA_DEGRADED" not in out["decision"]["reason_codes"]


def test_degraded_input_becomes_the_state_when_no_higher_priority_state_applies():
    """خارج المرحلة الحرجة وبلا إجهاد، التدهورُ هو الحالة نفسها."""
    from api.lexicographic_irrigation_mpc import ForecastDay, solve_lexicographic_irrigation

    kw = dict(
        forecast=[ForecastDay(et0_mm=4.0, kc=0.6, rain_mm=0.0) for _ in range(7)],
        taw_mm=100.0,
        raw_fraction=0.5,
        initial_depletion_mm=10.0,
        tenant_id="t",
        field_id="f",
        crop="maize",
        growth_stage="initial",
    )
    degraded = solve_lexicographic_irrigation(**kw, depletion_confidence=0.4).to_dict()
    assert degraded["operating_state"] == "DATA_DEGRADED"
    assert degraded["confidence"] <= 0.4
    normal = solve_lexicographic_irrigation(**kw, depletion_confidence=0.9).to_dict()
    assert normal["operating_state"] == "NORMAL_OPTIMIZATION"


def test_salinity_proof_changes_candidate_identity_not_logical_slot():
    proof = {"mode": "server_bound_sources", "source_verdicts": [{"water_quality_sample_id": "a"}]}
    first = _decision(water_salinity=proof)
    proof["source_verdicts"][0]["water_quality_sample_id"] = "b"
    second = _decision(water_salinity=proof)
    first_id, _, first_payload = build_mpc_candidate(first)
    second_id, _, second_payload = build_mpc_candidate(second)
    assert first_id != second_id
    assert first.content_digest != second.content_digest
    assert first.idempotency_key == second.idempotency_key
    assert first.horizon_total_irrigation_mm == second.horizon_total_irrigation_mm
    first_proof = first_payload["decision_value"]["constraint_trace"]["water_salinity"]
    assert first_proof["source_verdicts"][0]["water_quality_sample_id"] == "a"
    assert second_payload["decision_value"]["constraint_trace"]["water_salinity"] == proof
    assert first_payload["decision_value"]["execution_allowed"] is False
    assert "water_salinity" not in _decision().to_dict()["constraint_trace"]


@_requires_fastapi
def test_route_carries_selected_salinity_sample_into_emitted_candidate(monkeypatch):
    import api.routers.irrigation_mpc as route

    bindings = _blend_bindings(limit_ec_ds_m=3.5)
    bindings[0]["water_quality_sample_id"] = "sample-a"
    bindings[1]["water_quality_sample_id"] = "sample-b"
    emitted = []

    async def owned(user, field):
        return True

    async def bound(user, field):
        return bindings

    async def canonical(user, field, horizon):
        return _canonical_state(horizon_days=horizon)

    async def cultivar(user, season):
        return None

    async def emit(decision, **kwargs):
        emitted.append(build_mpc_candidate(decision)[2])
        return {"status": "candidate_created", "execution_allowed": False}

    monkeypatch.setattr(route, "_field_belongs_to_tenant", owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", bound)
    monkeypatch.setattr(route, "_source_canonical_water", canonical)
    monkeypatch.setattr(route, "_season_cultivar", cultivar)
    monkeypatch.setattr(route, "bridge_enabled", lambda: True)
    monkeypatch.setattr(route, "emit_mpc_candidate", emit)
    req = route.RecommendationRequest(horizon_days=7, submit=True)
    first = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    proof = first["facts_provenance"]["water_salinity"]
    assert proof["source_verdicts"][0]["water_quality_sample_id"] == "sample-a"
    assert proof["source_verdicts"][0]["sampled_at"] == bindings[0]["water_quality"]["sampled_at"]
    assert emitted[0]["decision_value"]["constraint_trace"]["water_salinity"] == proof
    bindings[0]["water_quality_sample_id"] = "sample-c"
    second = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert first["decision"]["content_digest"] != second["decision"]["content_digest"]
    assert first["decision"]["idempotency_key"] == second["decision"]["idempotency_key"]
    assert emitted[0]["decision_id"] != emitted[1]["decision_id"]

    bindings[0]["water_quality"]["ec_ds_m"] = 4.0
    blocked = asyncio.run(route.irrigation_mpc_recommendation("fld_a", req, user=_User()))
    assert blocked["status"] == "blocked"
    assert blocked["source_verdicts"][0]["water_quality_sample_id"] == "sample-c"
    assert len(emitted) == 2


@_requires_fastapi
@pytest.mark.parametrize("endpoint", ["plan", "simulate"])
def test_mpc_http_confidence_never_coerces_booleans_or_nonfinite(endpoint):
    import json

    from api.routers import irrigation_mpc as route
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[route.get_current_user] = _User
    inputs = {
        "field_id": "fld_a",
        "forecast": [{"et0_mm": 10.0, "kc": 1.0}] * 7,
        "taw_mm": 100.0,
        "raw_fraction": 0.5,
        "initial_depletion_mm": 45.0,
        "crop": "maize",
        "growth_stage": "flowering",
        "submit": True,
    }
    path = "/api/v1/irrigation/mpc/" + endpoint
    with TestClient(app, raise_server_exceptions=False) as client:
        for raw in (
            "true",
            "false",
            "1e309",
            "NaN",
            "Infinity",
            "-Infinity",
            '"NaN"',
            '"Infinity"',
        ):
            # Actual raw JSON, including nonstandard IEEE literals that JSON parsers
            # may accept. A 422 must be valid JSON, rather than a 500 on error rendering.
            body = json.dumps(inputs)[:-1] + ', "depletion_confidence": ' + raw + "}"
            rejected = client.post(path, content=body, headers={"Content-Type": "application/json"})
            assert rejected.status_code == 422, (raw, rejected.status_code, rejected.text)
            assert rejected.json()["detail"]

        number = client.post(path, json={**inputs, "depletion_confidence": 0.99})
        numeric_string = client.post(path, json={**inputs, "depletion_confidence": "0.99"})
        assert number.status_code == numeric_string.status_code == 200
        assert number.json() == numeric_string.json()  # compatibility, including solver identity
        decision = number.json()["decision"]
        assert decision["confidence"] <= 0.7
        assert decision["execution_allowed"] is False and decision["approval_required"] is True
        assert number.json()["emit"]["status"] in {
            "rejected_simulation",
            "not_applicable_simulation",
        }


def test_every_number_of_a_plan_is_a_finite_number():
    from typing import get_args

    import pydantic
    from api.routers import irrigation_mpc as route

    day = {"et0_mm": 5.0, "kc": 1.0, "rain_mm": 0.0, "runoff_mm": 0.0}
    plan = {"field_id": "f", "forecast": [day], "taw_mm": 90.0}
    route.MpcPlanRequest(**plan)
    models = ((route.ForecastDayIn, day), (route.MpcPlanRequest, plan))
    checked = 0
    for model, body in models:
        for name, field in model.model_fields.items():
            if float not in (field.annotation, *get_args(field.annotation)):
                continue
            checked += 1
            for bad in (True, float("nan"), float("inf"), -1.0):
                with pytest.raises(pydantic.ValidationError):
                    model(**{**body, name: bad})
    assert checked == 11
