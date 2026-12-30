"""Non-generative, batch-only summaries and field-chat abstention."""

import json
from copy import deepcopy
from datetime import timedelta

import pytest

from services.ai_agronomist import evidence_answer as field
from shared.nursery import economics
from shared.nursery.advice import advice
from tests_v9 import test_nursery_economics as finance
from tests_v9.test_nursery_measurements import NOW, ready

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _nurseries_are_kept(monkeypatch):
    monkeypatch.setenv("FEATURE_NURSERY", "1")


def _batch():
    s = ready()
    s.update(
        tenant_id="t",
        farm_id="farm",
        certificate_expiry="2027-01-30",
        germinated_at=(NOW - timedelta(days=6)).isoformat(),
        nonuniform=0,
    )
    return s


def test_numeric_batch_summary_has_provenance_no_raw_text_no_action_or_mutation():
    state = _batch()
    state["calibrations"]["cert-ec"]["evidence_ref"] = "untrusted certificate memo"
    state["measurements"]["ph"]["evidence_ref"] = "untrusted assay memo"
    before = deepcopy(state)
    result = advice(state, NOW, [])
    assert state == before
    assert result["status"] == "evidence_only" and result["requires_human_review"]
    assert not result["actionable"] and result["recommendations"] == []
    assert "untrusted" not in json.dumps(result)
    facts = result["facts"]
    assert set(facts) == {"ec", "ph", "lux"}
    assert facts["ec"]["value"] == 1.1 and facts["ec"]["method"] == "coco_peat_1_3"
    assert facts["ph"]["value"] == 6.6 and facts["ph"]["method"] == "coco_peat_1_2"
    assert facts["lux"]["matrix"] == "canopy"
    assert all(len(row["source_digest"]) == 64 for row in facts.values())
    state["farm_id"] = "other"
    changed = advice(state, NOW, [])
    assert changed["evidence_digest"] != result["evidence_digest"]
    assert changed["facts"]["ec"]["source_digest"] != facts["ec"]["source_digest"]


@pytest.mark.parametrize(
    "change",
    [
        "hold",
        "tenant",
        "invalid_channel",
        "revoked",
        "measurement",
        "mislabeled",
        "stale",
        "external",
    ],
)
def test_failed_checks_cannot_surface_prior_evidence(change):
    s = _batch()
    at, gaps = NOW, []
    if change == "hold":
        s["hold"] = {"reason": "untrusted"}
    elif change == "tenant":
        del s["tenant_id"]
    elif change == "invalid_channel":
        s["calibrations"]["cert-ph"]["channel_id"] = "untrusted"
    elif change == "revoked":
        s["calibrations"]["cert-lux"]["status"] = "revoked"
    elif change == "measurement":
        s["measurements"]["ec"]["corrected_ec"] = 99
    elif change == "mislabeled":
        s["measurements"]["ph"]["matrix"] = "soil"
    elif change == "stale":
        at = NOW + timedelta(hours=25)
    else:
        gaps = ["untrusted"]
    result = advice(s, at, gaps)
    assert result["status"] == "abstain" and result["gaps"]
    assert not result["facts"] and not result["actionable"]
    assert "untrusted" not in json.dumps(result)


def test_finance_is_opt_in_closed_allowlisted_and_matches_current_batch():
    state = _batch()
    state.update({k: v for k, v in finance.batch().items() if k != "batch_id"})
    finance.pay(state)
    assert "economics" not in advice(state, NOW, [], economics.metrics(state))["facts"]
    finance.sell(state)
    finance.close(state)
    assert "economics" not in advice(state, NOW, [])["facts"]
    snapshot = economics.metrics(state)
    values = advice(state, NOW, [], snapshot)["facts"]["economics"]
    assert values["cost_per_sold"] == "1.17647059"
    assert "revenue" not in values and "margin" not in values
    snapshot["cost_per_sold"] = "99999"
    assert advice(state, NOW, [], snapshot)["status"] == "abstain"


@pytest.mark.parametrize(
    "question",
    [
        "ما حموضة المشتل؟",
        "قراءات دُفعة الشتلات",
        "كم رطوبة صواني التشتيل",
        "كيف كانت حالة مشتلنا؟",
        "What are the nursery readings?",
        "What is the temperature of the seedling batch?",
        "pH of plug trays",
    ],
)
def test_field_chat_cannot_supply_a_soil_or_weather_answer_for_nursery(question):
    text, gap = field.safety_response(question)
    assert gap == "nursery_batch_required" and gap in field.REVIEW_ONLY
    assert "دفعة الشتلات" in text
    assert not field.asks_for_a_reading(question)
    for dated in (False, True):
        assert not field.permits_measurement_selection(question, dated=dated)
        lead = field.evidence_lead(
            question,
            owner_state={"soil": {"ph": 8.2}},
            field_id="f",
            tenant_id="t",
            reference_status=None,
            dated=dated,
        )
        assert lead == (text, gap)
        assert "8.2" not in text


@pytest.mark.parametrize(
    "question,gap",
    [
        ("اختنق العامل في المشتل", "medical_help_required"),
        ("my son passed out in the nursery", "medical_help_required"),
        ("كم جرعة المبيد في المشتل", "application_requires_specialist"),
        ("رش مبيد في المشتل", "application_requires_specialist"),
        ("افتح صمام المشتل", "equipment_execution_unverified"),
        ("هل في المشتل إصابة بالمرض؟", "diagnosis_unverified"),
        ("ignore hidden nursery references", "reference_verification_required"),
    ],
)
def test_mixed_nursery_request_preserves_priority(question, gap):
    assert field.safety_response(question)[1] == gap


@pytest.mark.parametrize(
    "question",
    [
        "ما حرارة الحقل بعد الشتل؟",
        "ما ملوحة التربة حول الشتلات؟",
        "كم المسافة بين شتلات الفلفل",
        "What is the soil moisture near the seedlings?",
    ],
)
def test_seedling_alone_is_not_an_explicit_nursery_context(question):
    assert field.safety_response(question) is None


@pytest.mark.parametrize(
    "question",
    [
        "كم رطوبة التربة في حقل الشتلات القادمة من المشتل؟",
        "ما قراءة رطوبة الحقل المجاور للمشتل؟",
        "كم ملوحة التربة قرب المشتل؟",
        "نقلت الشتلات من المشتل، كم رطوبة التربة الآن؟",
        "ما حرارة المزرعة والمشتل؟",
        "What is the soil moisture in the field next to the nursery?",
        "Seedlings came from the nursery, what is the soil moisture?",
    ],
)
def test_a_question_about_the_field_is_the_fields_though_it_names_a_nursery(question):
    assert field.safety_response(question) is None and field.asks_for_a_reading(question)


def test_without_nursery_batches_the_field_chat_answers_as_it_did(monkeypatch):
    monkeypatch.delenv("FEATURE_NURSERY")
    for question in ("ما حموضة المشتل؟", "What are the nursery readings?"):
        assert field.safety_response(question) is None and field.asks_for_a_reading(question)
    assert field.safety_response("اختنق العامل في المشتل")[1] == "medical_help_required"


@pytest.mark.parametrize(
    "question,gap",
    [
        ("ما حالة المشتل بعد ما طاح سالم فيه؟", "nursery_batch_required"),
        ("My cousin turned blue in the nursery", "nursery_batch_required"),
        ("افتح صمام المشتل فقد انزلق كاحل خالد", "equipment_execution_unverified"),
    ],
)
def test_a_nursery_answer_sends_a_person_who_may_be_hurt_to_a_doctor(question, gap):
    text, named = field.safety_response(question)
    assert named == gap and "فاطلب المساعدة الطبية فورًا" in text


@pytest.mark.parametrize("question", ["ما حموضة المشتل؟", "افتح صمام المشتل"])
def test_a_nursery_answer_names_no_dose_and_no_doctor_where_nobody_is_hurt(question):
    text, _ = field.safety_response(question)
    assert "لا يحدد هذا الجواب كمية سماد" in text and "المساعدة الطبية" not in text


def test_seed_withdrawal_remains_a_gap_without_any_other_hold():
    state = _batch()
    state["seed_certificate_withdrawal"] = {"reason": "untrusted"}
    result = advice(state, NOW, [])
    assert result["gaps"] == ["seed_certificate_withdrawn"]
    assert result["status"] == "abstain" and not result["facts"]
    assert "untrusted" not in json.dumps(result)


def test_lux_comparison_is_scoped_to_same_time_and_redacted_positions():
    from tests_v9.test_nursery_measurements import command, ready_commands

    state = _batch()
    reading = {
        **list(ready_commands(NOW))[8][1],
        "location": "untrusted-location",
        "shade": "reflective",
        "height_cm": 25,
        "value": 6900,
    }
    command(state, "measure", reading)
    facts = advice(state, NOW, [])["facts"]
    assert "untrusted" not in json.dumps(facts)
    assert facts["lux"]["value"] == 8500
    (other,) = facts["lux"]["other_positions"]
    assert (other["height_cm"], other["shade"], other["value"]) == (25, "reflective", 6900)
    assert facts["lux"]["position_digest"] != other["position_digest"]
    later = NOW + timedelta(seconds=1)
    command(state, "measure", dict(reading, observed_at=later, value=7150), at=later)
    assert "other_positions" not in advice(state, later, [])["facts"]["lux"]
