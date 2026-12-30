"""اختبارات مولّد البدائل (offline) — تقييم متعدّد الأهداف، شفّاف، يحترم الوكالة.

يتحقّق من: التقييم الحتميّ حسب الهدف، أنّ كلّ الخيارات تبقى مرئيّة (حتى غير
المناسب)، إبراز الأعلى، تفكيك الدرجة الشفّاف، ومعاملة الصفات المجهولة محايدةً.
"""

from core.engines.candidate_generator import (
    CropCandidate,
    FarmerGoal,
    generate_candidates,
    score_candidate,
)

# ─── أمثلة موثّقة ─────────────────────────────────────────────────────────


def _sorghum():  # أصمد للجفاف، حاجة ماء منخفضة، أساسي
    return CropCandidate(
        crop_id="sorghum",
        name_ar="الذرة الرفيعة",
        is_suited=True,
        water_need_level="low",
        upfront_cost_level="low",
        profit_potential_level="mid",
        is_staple=True,
        drought_score=0.8,
    )


def _grape():  # ربح عالٍ، حاجة ماء عالية، تكلفة عالية، غير أساسي
    return CropCandidate(
        crop_id="grape",
        name_ar="العنب",
        is_suited=True,
        water_need_level="high",
        upfront_cost_level="high",
        profit_potential_level="high",
        is_staple=False,
        drought_score=0.4,
    )


# ─── التقييم حسب الهدف ────────────────────────────────────────────────────


def test_min_water_goal_prefers_low_water_crop():
    out = generate_candidates([_grape(), _sorghum()], FarmerGoal.MIN_WATER)
    assert out["recommended"]["crop_id"] == "sorghum"  # حاجة ماء أقلّ
    assert out["goal"] == "min_water"


def test_max_profit_goal_prefers_high_profit_crop():
    out = generate_candidates([_sorghum(), _grape()], FarmerGoal.MAX_PROFIT)
    assert out["recommended"]["crop_id"] == "grape"  # ربح أعلى


def test_drought_goal_prefers_resilient_crop():
    out = generate_candidates([_grape(), _sorghum()], FarmerGoal.DROUGHT_RESILIENCE)
    assert out["recommended"]["crop_id"] == "sorghum"  # درجة تحمّل أعلى


# ─── الوكالة: لا حذف ─────────────────────────────────────────────────────


def test_all_options_visible_including_unsuited():
    # خيار غير مناسب يبقى معروضاً (مُرتَّب أدنى) — استقلاليّة المزارع
    unsuited = CropCandidate("banana", "الموز", is_suited=False, drought_score=0.1)
    out = generate_candidates([_sorghum(), unsuited], FarmerGoal.FOOD_SECURITY)
    ids = [c["crop_id"] for c in out["candidates"]]
    assert "banana" in ids  # لم يُحذف
    assert out["all_options_visible"] is True
    # غير المناسب أدنى ترتيباً
    banana = next(c for c in out["candidates"] if c["crop_id"] == "banana")
    assert banana["rank"] == len(out["candidates"])
    assert any("غير مناسب" in f for f in banana["flags_ar"])


def test_suited_outranks_unsuited_even_with_higher_raw_score():
    # غير مناسب عالي الربح/رخيص قد تكون درجته أعلى — لكن المناسب يبقى الموصى به
    unsuited_profitable = CropCandidate(
        "grape",
        "العنب",
        is_suited=False,
        profit_potential_level="high",
        upfront_cost_level="low",
    )
    suited_modest = CropCandidate("millet", "الدخن", is_suited=True, profit_potential_level="low")
    out = generate_candidates([unsuited_profitable, suited_modest], FarmerGoal.MAX_PROFIT)
    assert out["recommended"]["crop_id"] == "millet"  # المناسب أوّلاً رغم درجة أدنى
    assert out["recommended"]["is_suited"] is True
    # غير المناسب يبقى معروضاً (لا حذف)
    assert any(c["crop_id"] == "grape" for c in out["candidates"])


def test_unknown_level_value_is_flagged():
    # مستوى ماء خارج {low,mid,high} ⇒ محايد + مُعلَن (لا يمرّ بصمت)
    c = CropCandidate("x", "س", is_suited=True, water_need_level="extreme", drought_score=0.5)
    s = score_candidate(c, FarmerGoal.MIN_WATER)
    assert s["breakdown"]["water"]["value"] == 0.5  # محايد
    assert s["breakdown"]["water"]["known"] is False
    assert any("حاجة الماء مجهول" in f for f in s["flags_ar"])


def test_display_only_and_agency_note_present():
    out = generate_candidates([_sorghum()], FarmerGoal.MAX_PROFIT)
    assert out["display_only"] is True  # لا تفرض قراراً
    assert out["agency_note_ar"]
    assert out["honesty_note_ar"]


# ─── الشفافيّة + الصفات المجهولة ─────────────────────────────────────────


def test_score_breakdown_is_transparent():
    s = score_candidate(_sorghum(), FarmerGoal.MIN_WATER)
    # كلّ مكوّن يُظهر قيمته ووزنه وإسهامه ومصدره
    for comp in s["breakdown"].values():
        assert {"value", "weight", "contribution", "source_ar"} <= comp.keys()
    # مجموع الإسهامات = الدرجة (ضمن تقريب)
    total = sum(c["contribution"] for c in s["breakdown"].values())
    assert abs(total - s["score"]) < 1e-6


def test_unknown_attributes_are_neutral_and_flagged():
    c = CropCandidate("mystery", "مجهول", is_suited=True)  # drought/profit مجهولان
    s = score_candidate(c, FarmerGoal.MAX_PROFIT)
    assert s["breakdown"]["drought"]["value"] == 0.5  # محايد
    assert s["breakdown"]["profit"]["value"] == 0.5  # محايد (unknown)
    assert any("مجهول" in f for f in s["flags_ar"])


def test_highlighted_marks_top_n():
    cands = [
        _sorghum(),
        _grape(),
        CropCandidate("millet", "الدخن", is_suited=True, drought_score=0.7),
    ]
    out = generate_candidates(cands, FarmerGoal.DROUGHT_RESILIENCE, top_n=2)
    highlighted = [c for c in out["candidates"] if c["highlighted"]]
    assert len(highlighted) == 2  # الأعلى اثنان فقط مُبرَزان
    assert all(c["rank"] <= 2 for c in highlighted)


def test_no_eligible_alternative_never_promotes_a_rejection_or_unknown():
    for fit in (False, None):
        out = generate_candidates([CropCandidate("x", "س", is_suited=fit)], FarmerGoal.MAX_PROFIT)
        assert out["recommended"] is None
        assert not out["candidates"][0]["highlighted"]
        assert out["candidates"][0]["is_suited"] is fit
        assert not out["candidates"][0]["breakdown"]["affordability"]["known"]


def test_client_claims_are_comparison_only_even_when_all_attributes_are_claimed():
    out = generate_candidates([_sorghum(), _grape()], FarmerGoal.MAX_PROFIT, client_supplied=True)
    assert out["recommended"] is None
    assert out["decision"] == "HOLD"
    assert all(not c["highlighted"] for c in out["candidates"])
    for c in out["candidates"]:
        assert all(v["source"] == "client_unverified" for v in c["breakdown"].values())
        assert all("suited_for_zone" not in v["source_ar"] for v in c["breakdown"].values())


def test_http_candidates_do_not_accept_client_asserted_provenance():
    from api.platform_runtime import get_current_user
    from api.routers.recommendations import router
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    path = "/api/v1/recommendations/candidates"
    claimed = {
        "crop_id": "wheat",
        "is_suited": True,
        "source": "internal",
        "client_supplied": False,
    }
    assert client.post(path, json=[claimed]).status_code == 401
    app.dependency_overrides[get_current_user] = lambda: UserSchema(
        user_id="u",
        tenant_id="00000000-0000-0000-0000-000000000001",
        role=UserRole.MANAGER,
        name_ar="مدير",
    )
    for bad in ([], [{"crop_id": " "}], [{**claimed, "is_suited": "false"}]):
        assert client.post(path, json=bad).status_code == 422
    # Each refusal says which value is wrong: the farmer reads this sentence.
    for bad, said in (
        ({"drought_score": 1.1}, "drought_score خارج المدى"),
        ({"drought_score": -0.1}, "drought_score خارج المدى"),
        ({"drought_score": True}, "drought_score يجب أن يكون رقماً"),
        ({"is_staple": "false"}, "is_staple يجب أن يكون true/false"),
    ):
        refused = client.post(path, json=[{"crop_id": "wheat", **bad}])
        assert refused.status_code == 422 and said in refused.json()["detail"]
    response = client.post(path, json=[claimed, {"crop_id": "another"}])
    assert response.status_code == 200
    output = response.json()
    assert output["source"] == "client_unverified" and output["recommended"] is None
    assert all(not c["highlighted"] for c in output["candidates"])
    assert output["candidates"][1]["is_suited"] is None
