"""اختبارات وحدة لرابط التوصية ⇐ أمر العمل (FOES slice 2) — نقيّ وحتميّ."""

from __future__ import annotations

import pytest
from core.work_order import STATUSES, WO_TYPES
from core.work_order_from_recommendation import (
    _infer_wo_type,
    recommendation_to_work_order,
    recommendations_to_work_orders,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        # إنجليزيّ
        ("irrigate the field", "irrigation"),
        ("scout for pests", "scouting"),
        ("inspect the crop", "scouting"),
        ("harvest now", "harvest"),
        ("irrigate and water the field", "irrigation"),
        ("inspect and scout the crop", "scouting"),
        # عربيّ
        ("ابدأ الريّ", "irrigation"),
        ("فحص الإصابة", "scouting"),
        ("حصاد المحصول", "harvest"),
        ("والريّ اليوم", "irrigation"),
        ("وفحص الحقل", "scouting"),
        ("وحصاد المحصول", "harvest"),
    ],
)
def test_infer_wo_type_english_and_arabic(action: str, expected: str) -> None:
    """استدلال النوع يعمل بالكلمات المفتاحيّة الإنجليزيّة والعربيّة معاً."""
    assert _infer_wo_type({"action": action}) == expected
    assert expected in WO_TYPES


# ── الرشّ/التسميد لا يُستنتَجان من نصّ، والنفي لا يُنتج إجراءً ─────────────────────────


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        # سطرُ قالب المشرف حرفيّاً: كان يصير أمر ريّ مخطَّطاً.
        ("تجنب الري عند توقع أمطار", "negated"),
        ("تجنّب الريّ اليوم", "negated"),
        ("ولا ريّ اليوم", "negated"),
        ("فلا ري اليوم", "negated"),
        ("ولن يكون هناك حصاد اليوم", "negated"),
        ("ولا حصاد اليوم", "negated"),
        ("فلا فحص اليوم", "negated"),
        ("وتجنب الري عند توقع المطر", "negated"),
        ("ولا رش مبيد", "negated"),
        # كان يصير أمر رشّ مخطَّطاً.
        ("لا ترش قبل تأكيد التشخيص", "negated"),
        ("Do not irrigate before the rain", "negated"),
        ("Don’t irrigate today", "negated"),
        ("Don‘t harvest today", "negated"),
        ("Donʼt inspect the crop today", "negated"),
        ("avoid spraying in wind", "negated"),
        # ملاحظة آفة ليست أمر رشّ: كانت «مكافحة» تُنتج spraying.
        ("كشف آفة: مكافحة محتملة بعد الفحص", "chemical_requires_explicit_type"),
        ("spray pesticide", "chemical_requires_explicit_type"),
        ("apply fertilizer", "chemical_requires_explicit_type"),
        ("رشّ المبيد", "chemical_requires_explicit_type"),
        ("تسميد الحقل", "chemical_requires_explicit_type"),
        # «ري» جزءٌ من «تقرير»: المطابقة بالرمز لا بجزء الكلمة.
        ("تقرير الحقل الأسبوعي", "not_inferable"),
        ("Inspect before irrigation", "not_inferable"),
        ("Inspect and harvest", "not_inferable"),
        ("فحص الحقل قبل الري", "not_inferable"),
        ("فحص الحقل والحصاد", "not_inferable"),
    ],
)
def test_negated_or_chemical_text_never_yields_an_action_type(title, reason) -> None:
    from core.work_order_from_recommendation import classify_recommendation

    assert classify_recommendation({"title": title}) == (None, reason)
    assert recommendation_to_work_order({"title": title}, field_id="f1", tenant_id="t1") is None


def test_chemical_type_is_explicit_and_carries_no_free_text_product_or_dose() -> None:
    """``wo_type`` صريح يُنتج الأمر، لكن اسم المبيد وجرعته من جسم الطلب لا يُنقَلان."""
    from core.work_order_from_recommendation import classify_recommendation

    rec = {
        "id": "rec-9",
        "wo_type": "spraying",
        "reason_ar": "إيميداكلوبريد",
        "quantity": 2,
        "unit": "L/ha",
        "priority": "high",
    }
    assert classify_recommendation(rec) == ("spraying", "explicit")
    wo = recommendation_to_work_order(rec, field_id="f1", tenant_id="t1")
    assert wo["wo_type"] == "spraying"
    assert wo["payload"] == {"priority": "high"}
    fert = recommendation_to_work_order(
        {"id": "r", "quantity": 50, "unit": "kg/ha"},
        field_id="f1",
        tenant_id="t1",
        wo_type="fertilization",
    )
    assert fert["wo_type"] == "fertilization" and fert["payload"] == {}


def test_explicit_type_wins_and_an_unknown_one_is_refused() -> None:
    from core.work_order_from_recommendation import classify_recommendation

    # A conflicting nonchemical type cannot relabel a chemical directive.
    assert classify_recommendation({"title": "spray now"}, "scouting") == (
        None,
        "chemical_requires_explicit_type",
    )
    assert classify_recommendation({"title": "inspect before irrigation"}, "scouting") == (
        "scouting",
        "explicit",
    )
    assert classify_recommendation({"wo_type": "IRRIGATION"}) == ("irrigation", "explicit")
    assert classify_recommendation({"wo_type": "fumigation"}) == (None, "unknown_wo_type")


def test_unknown_action_returns_none() -> None:
    """إجراء غير معروف ⇐ لا يُخترَع نوع، تُعاد None في الدالّتين."""
    rec = {"id": "r1", "action": "do something unrelated"}
    assert _infer_wo_type(rec) is None
    assert recommendation_to_work_order(rec, field_id="f1", tenant_id="t1") is None


def test_empty_recommendation_returns_none() -> None:
    """توصية بلا حقول إجراء ⇐ None."""
    assert _infer_wo_type({}) is None
    assert recommendation_to_work_order({}, field_id="f1", tenant_id="t1") is None


def test_produced_dict_shape_and_status() -> None:
    """القاموس المُنتَج: wo_type ضمن WO_TYPES، status=='planned'، والمعرّفات مضبوطة."""
    rec = {"id": "rec-42", "action": "irrigate", "reason_ar": "جفاف", "quantity": 30}
    wo = recommendation_to_work_order(rec, field_id="field-9", tenant_id="tenant-1")
    assert wo is not None
    assert wo["wo_type"] in WO_TYPES
    assert wo["status"] == "planned"
    assert wo["status"] in STATUSES
    assert wo["field_id"] == "field-9"
    assert wo["tenant_id"] == "tenant-1"
    assert wo["recommendation_id"] == "rec-42"
    assert wo["payload"] == {"reason_ar": "جفاف", "quantity": 30}


def test_recommendation_id_from_alternate_key() -> None:
    """يُلتقَط المعرّف من recommendation_id حين غياب id (ويُحوَّل إلى نصّ)."""
    rec = {"recommendation_id": 7, "kind": "حصاد"}
    wo = recommendation_to_work_order(rec, field_id="f1", tenant_id="t1")
    assert wo is not None
    assert wo["wo_type"] == "harvest"
    assert wo["recommendation_id"] == "7"


def test_list_helper_drops_nones() -> None:
    """مساعد القائمة يُسقِط التوصيات التي تعذّر استنتاج نوعها."""
    recs = [
        {"id": "a", "action": "irrigate"},
        {"id": "b", "action": "unknown thing"},
        {"id": "c", "action": "حصاد"},
        {"id": "d"},  # بلا إجراء
    ]
    work_orders = recommendations_to_work_orders(recs, field_id="f1", tenant_id="t1")
    assert len(work_orders) == 2
    assert [w["wo_type"] for w in work_orders] == ["irrigation", "harvest"]
    assert all(w["status"] == "planned" for w in work_orders)
    assert all(w["wo_type"] in WO_TYPES for w in work_orders)


# ── G3 (F-D06/F-D09): سلسلة المعرّفات توصية ⇐ قرار ⇐ أمر عمل ⇐ مهمّة ⇐ نتيجة ──


def test_decision_id_rides_on_the_work_order_payload() -> None:
    """معرّف القرار لا يسقط عند التحويل: يُحمَل في الحمولة بجوار recommendation_id."""
    rec = {"id": "rec-1", "decision_id": "dec_abc", "action": "irrigate"}
    wo = recommendation_to_work_order(rec, field_id="f1", tenant_id="t1")
    assert wo is not None
    assert wo["recommendation_id"] == "rec-1"
    assert wo["payload"]["decision_id"] == "dec_abc"


def test_field_task_draft_from_a_work_order_is_minimal_and_linked() -> None:
    """مسوّدة المهمّة تنقل النوع والحقل فقط (لا محتوى زراعيّ مُخترَع) وتُعلن مصدرها."""
    from core.work_order_from_recommendation import work_order_to_field_task

    wo = {"field_id": "f1", "wo_type": "irrigation", "status": "planned"}
    assert work_order_to_field_task(wo) == {
        "field_id": "f1",
        "task_type": "irrigation",
        "status": "pending",
        "source_event_type": "WORK_ORDER_CREATED",
        "source_agent": "work-order",
    }


@pytest.mark.parametrize("status", ["done", "verified", "cancelled"])
def test_no_field_task_draft_from_a_closed_work_order(status: str) -> None:
    from core.work_order_from_recommendation import work_order_to_field_task

    wo = {"field_id": "f1", "wo_type": "irrigation", "status": status}
    assert work_order_to_field_task(wo) is None


def test_outcome_needs_an_explicit_result_and_its_evidence() -> None:
    """إغلاقٌ إداريّ بلا نتيجة صريحة ودليلها ⇒ لا سجلّ؛ ومع كليهما ⇒ سجلّ منسوب غير مُتحقَّق."""
    from core.work_order_from_recommendation import build_work_order_outcome

    wo = {"recommendation_id": "rec-1", "payload": {"decision_id": "dec_1"}}

    def build(result, evidence_ref):
        return build_work_order_outcome(
            wo, task_id="t-1", result=result, evidence_ref=evidence_ref, recorded_by="u"
        )

    assert build(None, None) is None
    assert build("achieved", " ") is None
    assert build(None, "photo:1") is None
    assert build("achieved", "photo:1") == {
        "result": "achieved",
        "evidence_ref": "photo:1",
        "task_id": "t-1",
        "recommendation_id": "rec-1",
        "decision_id": "dec_1",
        "recorded_by": "u",
        "source": "task_close",
        "verified": False,
    }


def test_task_close_request_accepts_exactly_the_core_outcome_results() -> None:
    """نموذج الإغلاق يقبل قيم OUTCOME_RESULTS نفسها، والنتيجة ودليلها معاً مع الإنجاز فقط."""
    from typing import get_args

    from api.api_models import TaskUpdateRequest
    from core.work_order_from_recommendation import OUTCOME_RESULTS
    from pydantic import ValidationError

    annotation = TaskUpdateRequest.model_fields["outcome_result"].annotation
    literal = next(a for a in get_args(annotation) if a is not type(None))
    assert set(get_args(literal)) == set(OUTCOME_RESULTS)

    ok = TaskUpdateRequest(status="completed", outcome_result="achieved", outcome_evidence_ref="e")
    assert ok.outcome_evidence_ref == "e"
    for bad in (
        {"status": "completed", "outcome_result": "achieved"},
        {"status": "completed", "outcome_evidence_ref": "e"},
        {"status": "completed", "outcome_result": "achieved", "outcome_evidence_ref": "  "},
        {"status": "in_progress", "outcome_result": "achieved", "outcome_evidence_ref": "e"},
        {"status": "completed", "outcome_result": "verified", "outcome_evidence_ref": "e"},
    ):
        with pytest.raises(ValidationError):
            TaskUpdateRequest(**bad)


# ── G3 route guards that need no database (lab pre-receipt on #1587) ─────────────────────
# Every branch after the flag reads work_orders under the tenant connection and is proven
# live (tests_v9/test_work_order_field_task_link_live_pg.py). What is measurable without a
# database, and without a stand-in connection, is pinned here: the flag parser, the row
# reader, and that the flag-off paths return before any connection is opened or used
# (no pool exists in this process and no connection is substituted).


def _wo_user():
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id="u1",
        tenant_id="00000000-0000-0000-0000-000000000001",
        role=UserRole.MANAGER,
        name_ar="مدير",
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("off", False),
        ("enabled", False),
        ("1", True),
        ("true", True),
        (" YES ", True),
        ("On", True),
    ],
)
def test_field_task_link_flag_reads_only_explicit_truthy_values(monkeypatch, raw, expected):
    from api.routers import tasks

    if raw is None:
        monkeypatch.delenv(tasks.WORK_ORDER_FIELD_TASK_LINK_FLAG, raising=False)
    else:
        monkeypatch.setenv(tasks.WORK_ORDER_FIELD_TASK_LINK_FLAG, raw)
    assert tasks.work_order_field_task_link_enabled() is expected


def test_work_order_row_payload_is_parsed_and_a_null_payload_reads_empty():
    from api.routers import tasks

    linked = tasks._work_order_dict({"work_order_id": "w1", "payload": '{"field_task_id": "t1"}'})
    assert linked == {"work_order_id": "w1", "payload": {"field_task_id": "t1"}}
    assert tasks._work_order_dict({"work_order_id": "w2", "payload": None})["payload"] == {}


def test_work_order_link_with_the_flag_off_opens_no_connection(monkeypatch):
    import asyncio

    from api.routers import tasks

    # No database pool exists in this process, so opening the tenant connection would fail;
    # the plain "disabled" answer is the proof that the flag-off path never tried.
    monkeypatch.delenv(tasks.WORK_ORDER_FIELD_TASK_LINK_FLAG, raising=False)
    answer = asyncio.run(tasks.create_field_task_from_work_order(_wo_user(), "wo-1"))
    assert answer == {
        "requested": True,
        "created": False,
        "replayed": False,
        "task_id": None,
        "reason": "disabled",
    }


def test_task_close_outcome_needs_a_result_then_the_flag_before_any_read(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from api.routers import tasks

    def record(result, flag):
        if flag is None:
            monkeypatch.delenv(tasks.WORK_ORDER_FIELD_TASK_LINK_FLAG, raising=False)
        else:
            monkeypatch.setenv(tasks.WORK_ORDER_FIELD_TASK_LINK_FLAG, flag)
        req = SimpleNamespace(outcome_result=result, outcome_evidence_ref="photo:1")
        # conn=None: reaching the work_orders read would raise, so these answers prove it
        # was never attempted.
        return asyncio.run(tasks._record_task_outcome(None, _wo_user(), "t-1", req))

    assert record(None, "1") == {"outcome_recorded": False, "outcome_reason": "no_result_supplied"}
    assert record("achieved", None) == {"outcome_recorded": False, "outcome_reason": "disabled"}
    assert record("achieved", "0") == {"outcome_recorded": False, "outcome_reason": "disabled"}


@pytest.mark.parametrize(
    ("stored", "wo_type", "authorized"),
    [
        ({"wo_type": "spraying"}, "spraying", True),
        ({"wo_type": "spraying", "action": "spray after review"}, "spraying", True),
        ({"wo_type": "fertilization", "action": "apply fertilizer"}, "fertilization", True),
        ({"wo_type": "spraying", "action": "لا ترش قبل تأكيد التشخيص"}, "spraying", False),
        ({"wo_type": "spraying", "title": "Don’t spray today"}, "spraying", False),
        ({"wo_type": "fertilization", "title": "ولا تسميد اليوم"}, "fertilization", False),
        ({"wo_type": "unknown", "action": "spray"}, "spraying", False),
        ({"action": "spray fungicide"}, "spraying", True),
        ({"action": "رش مبيد فطري"}, "spraying", True),
        ({"category": "fertilization", "title": "apply fertilizer"}, "fertilization", True),
        ({"action": "تسميد آزوتي"}, "fertilization", True),
        ({"wo_type": "spraying"}, "fertilization", False),
        ({"action": "spray fungicide"}, "fertilization", False),
        ({"action": "irrigate 30 mm", "category": "irrigation"}, "spraying", False),
        ({"action": "لا ترش قبل تأكيد التشخيص"}, "spraying", False),
        ({"action": "Don’t spray fungicide"}, "spraying", False),
        ({"action": "Donʼt apply fertilizer"}, "fertilization", False),
        ({"action": "ولا رش مبيد"}, "spraying", False),
        ({"action": "فلا تسميد الحقل"}, "fertilization", False),
        ({"reason_ar": "رش مبيد"}, "spraying", False),
        ({}, "spraying", False),
        (None, "spraying", False),
        ({"action": "spray fungicide"}, "irrigation", False),
    ],
)
def test_a_stored_recommendation_authorizes_only_the_chemical_type_it_asks_for(
    stored, wo_type, authorized
):
    from core.work_order_from_recommendation import stored_recommendation_authorizes

    assert stored_recommendation_authorizes(stored, wo_type) is authorized


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"wo_type": "spraying", "title": "رش مبيد فطري مع تجنب ساعات الرياح"}, True),
        ({"wo_type": "spraying", "title": "رش المبيد دون تأخير"}, True),
        ({"wo_type": "spraying", "title": "رش مبيد لا يتجاوز 2 لتر"}, True),
        ({"wo_type": "spraying", "title": "الرش غير مطلوب"}, False),
        ({"wo_type": "spraying", "title": "إلغاء الرش"}, False),
        ({"wo_type": "spraying", "title": "فحص الحقل قبل الرش"}, False),
        ({"wo_type": "spraying", "title": "Spraying isn't needed"}, False),
        ({"wo_type": "spraying", "action": "irrigate 30 mm"}, False),
        ({"wo_type": "spraying", "action": "irrigate then harvest"}, False),
        ({"wo_type": "spraying", "title": "رش مبيد دون رش آخر"}, False),
        ({"wo_type": "spraying", "title": "رش مبيد، لكن لا ترش"}, False),
        ({"wo_type": "spraying", "action": "irrigate", "title": "spray fungicide"}, False),
        ({"wo_type": "spraying", "title": "inspect field before spraying"}, False),
    ],
)
def test_r7_stored_chemical_intent_is_not_global_negation_or_a_conflicting_label(stored, expected):
    from core.work_order_from_recommendation import stored_recommendation_authorizes

    assert stored_recommendation_authorizes(stored, "spraying") is expected


@pytest.mark.parametrize("title", ["Irrigate after harvest", "الري بعد الحصاد"])
def test_r7_structured_nonchemical_category_precedes_secondary_title_actions(title):
    from core.work_order_from_recommendation import classify_recommendation

    assert classify_recommendation({"category": "irrigation", "title": title})[0] == "irrigation"


@pytest.mark.parametrize("wo_type", ["irrigation", "scouting"])
def test_r7_chemical_text_cannot_bypass_chemical_gate_by_nonchemical_type(wo_type):
    from core.work_order_from_recommendation import classify_recommendation

    assert classify_recommendation({"wo_type": wo_type, "title": "spray pesticide 2 L"})[0] is None


def test_r7_structured_category_cannot_override_conflicting_primary_action():
    from core.work_order_from_recommendation import classify_recommendation

    assert classify_recommendation({"category": "irrigation", "action": "harvest now"})[0] is None


@pytest.mark.parametrize(
    ("wo_type", "title", "allowed"),
    [
        ("spraying", "رش وقائي دون تأخير", True),
        ("spraying", "ما ترش اليوم", False),
        ("spraying", "وما ترش اليوم", False),
        ("spraying", "فما ترش اليوم", False),
        ("spraying", "رش وقائي وما تَرُشّ اليوم", False),
        ("spraying", "رش وقائي، ما مدة الانتظار؟", True),
        ("fertilization", "ما تسمد اليوم", False),
        ("fertilization", "وما تسمّد اليوم", False),
    ],
)
def test_r8_dialect_chemical_phrase_intent(wo_type, title, allowed):
    from core.work_order_from_recommendation import stored_recommendation_authorizes

    assert (
        stored_recommendation_authorizes({"wo_type": wo_type, "title": title}, wo_type) is allowed
    )


@pytest.mark.parametrize(
    ("title", "allowed"),
    [
        ("لاترش", False),
        ("spraying prohibited", False),
        ("بلا رش", False),
        ("أجّل الرش", False),
        ("الغ الرش", False),
        ("الرش مؤجل", False),
        ("can't spray now", False),
        ("تأخير الرش", False),
        ("وقف الرش", False),
        ("انتظر قبل الرش", False),
        ("ما يحتاج رش", False),
        ("الرش مو مطلوب", False),
        ("لم يعد الرش مطلوبا", False),
        ("أجّل الرش حتى تهدأ الرياح", False),
        ("رش مبيد لكن لا ترش", False),
        ("ري ثم لا ترش", False),
        ("رش مبيد ثم أوقف الرش", False),
        ("رش مبيد لا يقل عن 2 لتر", True),
        ("رش المبيد مع تجنب الرياح", True),
        ("رش المبيد وتجنب ساعات الحر", True),
        ("رش مبيد فطري على البقع غير المعالجة", True),
        ("رش السماد الورقي", True),
        ("ري ثم رش المبيد", True),
        ("Spray fungicide without delay", True),
        ("Spray fungicide, avoid windy hours", True),
        ("Spray no more than 2 L/ha", True),
    ],
)
def test_r9_review_contextual_chemical_literals(title, allowed):
    from core.work_order_from_recommendation import stored_recommendation_authorizes

    assert (
        stored_recommendation_authorizes({"wo_type": "spraying", "title": title}, "spraying")
        is allowed
    )


@pytest.mark.parametrize(
    ("wo_type", "title", "allowed"),
    [
        ("irrigation", "ري بعد الرش", True),
        ("scouting", "فحص الحقل بعد الرش", True),
        ("scouting", "لا ترش، افحص الحقل", True),
        ("scouting", "افحص الحقل بعد الرش، لا تفحص الحقل", False),
        ("scouting", "افحص الحقل بعد الرش، لا تفقد الحقل", False),
        ("irrigation", "ري بعد الرش، لا ترو اليوم", False),
        ("irrigation", "ري بعد الرش، ثم رش مبيد", False),
        ("irrigation", "ري بعد الرش ثم رش مبيد", False),
        ("irrigation", "ري ثم رش مبيد", False),
        ("scouting", "لا ترش، لا تفحص الحقل", False),
        ("scouting", "رش ثم افحص الحقل", False),
        ("irrigation", "رش مبيد ثم ري", False),
        ("irrigation", "Irrigate after spraying", True),
        ("scouting", "Do not spray, inspect the field", True),
    ],
)
def test_r9_review_nonchemical_primary_action(wo_type, title, allowed):
    from core.work_order_from_recommendation import classify_recommendation

    result, _ = classify_recommendation({"wo_type": wo_type, "title": title})
    assert (result == wo_type) is allowed


def test_r9_review_mixed_and_ambiguous_material_require_explicit_intent():
    from core.work_order_from_recommendation import stored_recommendation_authorizes

    assert not stored_recommendation_authorizes({"title": "ري ثم رش المبيد"}, "spraying")
    assert not stored_recommendation_authorizes({"title": "مبيد"}, "spraying")
    assert not stored_recommendation_authorizes(
        {"wo_type": "irrigation", "title": "رش مبيد"}, "spraying"
    )


@pytest.mark.parametrize(
    ("wo_type", "action", "title"),
    [
        ("scouting", "لا تفحص الحقل", "لا ترش، افحص الحقل"),
        ("scouting", "حصاد", "فحص الحقل بعد الرش"),
        ("irrigation", "harvest", "Irrigate after spraying"),
    ],
)
def test_r10_cross_field_contradiction_is_not_hidden_by_subordinate_chemical_title(
    wo_type, action, title
):
    from core.work_order_from_recommendation import classify_recommendation

    assert (
        classify_recommendation({"wo_type": wo_type, "action": action, "title": title})[0] is None
    )


def test_r10_consistent_primary_field_preserves_the_subordinate_chemical_title():
    from core.work_order_from_recommendation import classify_recommendation

    assert (
        classify_recommendation(
            {
                "wo_type": "scouting",
                "action": "فحص الحقل",
                "title": "فحص الحقل بعد الرش",
            }
        )[0]
        == "scouting"
    )


@pytest.mark.parametrize(
    ("wo_type", "title", "allowed"),
    [
        # A later clause without any action leaves the inspection standing.
        ("scouting", "فحص الحقل بعد الرش، قرب البوابة الشمالية", True),
        # The first action is not the requested one.
        ("scouting", "ري الحقل بعد الرش", False),
        ("scouting", "ري الحقل، فحص الحقل بعد الرش", False),
        # A second, different action in the same clause.
        ("scouting", "فحص الحقل وري الحقل بعد الرش", False),
        ("scouting", "Scout and irrigate after spraying", False),
        # Two chemical actions behind one "after".
        ("scouting", "Scout the field after spray fertilize", False),
        # The dialect writes the negation joined to the verb.
        ("scouting", "فحص الحقل بعد الرش، لارش", False),
        ("scouting", "لاترش، فحص الحقل", True),
    ],
)
def test_text_after_or_beside_the_inspection_cannot_hide_a_second_action(wo_type, title, allowed):
    from core.work_order_from_recommendation import classify_recommendation

    result, _ = classify_recommendation({"wo_type": wo_type, "title": title})
    assert (result == wo_type) is allowed


@pytest.mark.parametrize(
    ("wo_type", "title"),
    [
        ("spraying", "الرش لاحقا"),
        ("spraying", "ما في داعي للرش"),
        ("spraying", "الرش خطر اليوم"),
        ("spraying", "بعد الرش"),
        ("spraying", "ترش؟"),
        ("spraying", "الرَّشّ لاحقًا"),
        ("spraying", "الرش في وقت لاحق"),
        ("spraying", "مافي داعي للرش"),
        ("spraying", "الرش خطير اليوم"),
        ("spraying", "قبل الرش"),
        ("spraying", "هل ترش"),
        ("spraying", "متى نرش"),
        ("spraying", "Spraying later"),
        ("spraying", "spraying is dangerous today"),
        ("spraying", "after spraying"),
        ("spraying", "Should I spray?"),
        # The same question without punctuation must still be refused; the
        # modal + pronoun clause is independent of the punctuation guard.
        pytest.param("spraying", "Should I spray", id="modal_without_qmark_spray"),
        pytest.param("fertilization", "Can we fertilize", id="modal_without_qmark_fert"),
        pytest.param("fertilization", "Could you apply fertilizer", id="modal_without_qmark_apply"),
        ("spraying", "Spray?"),
        ("spraying", "رش المبيد، خطر اليوم"),
        ("spraying", "خطر اليوم، رش المبيد"),
        ("spraying", "الرش، لاحقا"),
        ("spraying", "Spray, danger today"),
        ("spraying", "رش المبيد. خطر اليوم"),
        ("spraying", "تنبيه، رش المبيد قد يسبب حروقًا."),
        ("spraying", "Warning, spray causes burns."),
        ("spraying", "Spray; unsafe today"),
        ("spraying", "Spray, dangerous today"),
        ("spraying", "Spray, after review, unsafe today"),
        ("spraying", "رش مبيد، الرش خطر اليوم"),
        ("spraying", "رش مبيد، هل نرش؟"),
        ("fertilization", "التسميد لاحقا"),
        ("fertilization", "ما في داعي للتسميد"),
        ("fertilization", "التسميد خطر اليوم"),
        ("fertilization", "بعد التسميد"),
        ("fertilization", "تسمد؟"),
        ("fertilization", "fertilize later"),
        ("fertilization", "after fertilizing"),
    ],
)
def test_r12_nonaffirmative_chemical_phrase_never_authorizes_stored_type(wo_type, title):
    from core.work_order_from_recommendation import stored_recommendation_authorizes

    # The existing declaration cannot turn a question, deferral, danger signal,
    # or temporal fragment into the positive intent needed at the route gate.
    for key in ("title", "action"):
        assert not stored_recommendation_authorizes({"wo_type": wo_type, key: title}, wo_type)


@pytest.mark.parametrize(
    ("wo_type", "title"),
    [
        ("spraying", "رش المبيد اليوم"),
        ("spraying", "رش المبيد بعد تأكيد التشخيص"),
        ("spraying", "رش وقائي، ما مدة الانتظار؟"),
        ("spraying", "Spray after review"),
        ("fertilization", "تسميد الحقل بعد الفحص"),
        ("fertilization", "apply fertilizer after review"),
    ],
)
def test_r12_affirmative_operations_keep_nonconflicting_conditions(wo_type, title):
    from core.work_order_from_recommendation import stored_recommendation_authorizes

    assert stored_recommendation_authorizes({"wo_type": wo_type, "title": title}, wo_type)


@pytest.mark.parametrize(
    ("action", "title"),
    [
        ("رش المبيد", "خطر اليوم"),
        ("Spray", "Warning: unsafe today"),
        ("تحذير", "رش المبيد"),
        ("Would you spray", "Field A"),
        ("رش المبيد", "لاحقاً"),
        ("Spray", "Later"),
        ("Spray", "Later today"),
        ("رش المبيد", "لاحقاً اليوم"),
    ],
)
def test_chemical_warning_in_another_stored_field_does_not_authorize(action, title):
    from core.work_order_from_recommendation import stored_recommendation_authorizes

    assert not stored_recommendation_authorizes(
        {"wo_type": "spraying", "action": action, "title": title}, "spraying"
    )
