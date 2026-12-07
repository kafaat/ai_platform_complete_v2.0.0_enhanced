"""اختبار نَسَب القرار عبر النقاط (Decision Lineage E2E) — استدعاء مباشر.

يثبت أنّ decision_id موحَّد يمرّ عبر السلسلة الحقيقيّة:
  decision (crop-twin/decision) → outcome (outcome/measure) → adaptation (calibration/
  adapt-from-evidence, whose lineage is the same ensure_decision_id + lineage_stage pair)
كلّ نقطة تُسَكّ معرّفاً إن غاب، وتُعيد المُمرَّر لإعادة استخدام السلسلة، وتُرفِق lineage
صحيحة (stage/parent/position). بلا شبكة/قاعدة.
"""

import api.main  # noqa: F401 — تهيئة api.main قبل استيراد الموجِّهات
import pytest
from api.decision_lineage import ensure_decision_id, lineage_stage
from api.routers.crop_twin import (
    ComposeForecastDay,
    ComposeManagement,
    ComposeSoil,
    CropDecisionRequest,
    compose_crop_decision,
)
from api.routers.outcome import (
    OutcomeActual,
    OutcomePlanned,
    OutcomeRequest,
    measure_decision_outcome,
)
from core.canonical_schemas import UserRole, UserSchema

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _patch_engine_gdd(monkeypatch):
    """WS-C.1c Zero-Legacy: مسار compose يجلب GDD من المحرّك (async) — نُبدِّله بمزيّف في الوحدة."""

    async def _fake_gdd(*, daily_t_min, daily_t_max, base_c, upper_cutoff_c, method, **_kw):
        daily = []
        for mn, mx in zip(daily_t_min, daily_t_max, strict=False):
            tmax = max(min(mx, upper_cutoff_c) if upper_cutoff_c is not None else mx, base_c)
            tmin = max(mn, base_c)
            daily.append(round(max(0.0, (tmax + tmin) / 2.0 - base_c), 3))
        return {
            "product": "gdd",
            "calculation_version": "gdd/daily/1.0.0",
            "daily_gdd": daily,
            "accumulated_gdd": round(sum(daily), 3),
            "thresholds_used": {
                "base_c": base_c,
                "upper_cutoff_c": upper_cutoff_c,
                "method": method,
            },
            "valid_period": {"days": len(daily)},
            "limitations": [],
        }

    import api.routers.crop_twin as mod

    monkeypatch.setattr(mod, "get_gdd_product", _fake_gdd)


_USER = UserSchema(
    user_id="u-lin",
    tenant_id="00000000-0000-0000-0000-000000000002",
    role=UserRole.OWNER,
    name_ar="نَسَب",
)


def _decision_req(**kw):
    base = dict(
        crop="wheat",
        stage="mid",
        forecast=[
            ComposeForecastDay(t_min_c=12.0, t_max_c=32.0, et0_mm=8.0, kc=1.1) for _ in range(8)
        ],
        soil=ComposeSoil(texture="loam", root_depth_m=1.0),
        management=ComposeManagement(target_uptake_kg_ha=120.0, initial_depletion_mm=40.0),
    )
    base.update(kw)
    return CropDecisionRequest(**base)


async def test_decision_mints_id_and_lineage():
    out = await compose_crop_decision(req=_decision_req(), user=_USER)
    assert out["decision_id"].startswith("dec_")
    lin = out["lineage"]
    assert lin["decision_id"] == out["decision_id"]
    assert lin["stage"] == "decision"
    assert lin["parent_stage"] is None
    assert lin["position"] == 1


async def test_decision_reuses_passed_id():
    out = await compose_crop_decision(req=_decision_req(decision_id="dec_fixed123"), user=_USER)
    assert out["decision_id"] == "dec_fixed123"
    assert out["lineage"]["decision_id"] == "dec_fixed123"


async def test_outcome_links_to_decision():
    out = await measure_decision_outcome(
        req=OutcomeRequest(
            field_id="f1",
            decision_id="dec_fixed123",  # نفس معرّف القرار
            planned=OutcomePlanned(recommended_irrigation_mm=100.0, predicted_stress_days=3),
            actual=OutcomeActual(actual_irrigation_mm=100.0, observed_stress_days=1),
        ),
        user=_USER,
    )
    assert out["decision_id"] == "dec_fixed123"
    assert out["lineage"]["stage"] == "outcome"
    assert out["lineage"]["parent_stage"] == "decision"  # مرتبط بالقرار
    assert out["lineage"]["position"] == 2
    # القياس نفسه ما زال يعمل (نَسَب لا يكسر المنطق).
    assert "metrics" in out


@pytest.fixture
def adaptation(monkeypatch):
    """Calls POST /calibration/{region}/adapt-from-evidence with only its database read stubbed.

    The payload route these tests used to call, POST /calibration/{region}/adapt, was retired
    in #1766. The endpoint itself attaches decision_id and lineage, so dropping either from
    propose_region_adaptation_from_evidence turns these tests red (hospital review of #1766).
    """
    from contextlib import asynccontextmanager

    from api.api_models import AdaptFromEvidenceRequest
    from api.routers import calibration as router

    @asynccontextmanager
    async def connection(user):
        yield object()

    async def persisted_evidence(conn, user, prof, review_id, *, old_values=None):
        effective = router.apply_region_override(prof.region, {})
        ev = router.evidence_from_persisted_outcomes(prof.region, [])
        return effective, ev, None, {"status": "no_review"}

    monkeypatch.setattr(router, "tenant_connection", connection)
    monkeypatch.setattr(router, "_adaptation_evidence", persisted_evidence)

    async def call(decision_id):
        return await router.propose_region_adaptation_from_evidence(
            region="jawf", req=AdaptFromEvidenceRequest(decision_id=decision_id), user=_USER
        )

    return call


async def test_adaptation_links_lineage(adaptation):
    out = await adaptation("dec_fixed123")
    assert out["evidence_source"] == "persisted_outcomes"
    assert out["decision_id"] == "dec_fixed123"
    assert out["lineage"]["stage"] == "adaptation"
    assert out["lineage"]["position"] == 4
    assert out["lineage"]["region"] == "jawf"


async def test_full_chain_shares_one_id(adaptation):
    # سلسلة كاملة بمعرّف واحد: قرار ⇒ قياس ⇒ تكيّف.
    dec = await compose_crop_decision(req=_decision_req(), user=_USER)
    did = dec["decision_id"]
    oc = await measure_decision_outcome(
        req=OutcomeRequest(
            field_id="f1",
            decision_id=did,
            planned=OutcomePlanned(recommended_irrigation_mm=100.0),
            actual=OutcomeActual(actual_irrigation_mm=95.0),
        ),
        user=_USER,
    )
    ad = await adaptation(did)
    assert dec["decision_id"] == oc["decision_id"] == ad["decision_id"] == did
    assert [dec["lineage"]["stage"], oc["lineage"]["stage"], ad["lineage"]["stage"]] == [
        "decision",
        "outcome",
        "adaptation",
    ]
