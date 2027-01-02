"""اختبارات نقيّة لمُحلّل نيّة NL-GIS (api.nl_gis_intent).

تصنيف حتميّ لقائمة نيّات مغلقة + استخلاص خانات من النصّ فقط (لا تلفيق)، ورفض
صريح لما هو خارج القائمة (لا تخمين، لا SQL حُرّ).
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit

CORE = os.path.join(os.path.dirname(__file__), "..", "services/sahool-platform")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

from api.nl_gis_intent import SUPPORTED_INTENTS, parse_nl_intent  # noqa: E402


def test_ndvi_drop_with_explicit_threshold():
    out = parse_nl_intent("اعرض الحقول التي انخفض NDVI فيها أكثر من 15%")
    assert out["intent"] == "ndvi_drop"
    assert out["supported"] is True
    assert out["slots"]["threshold_pct"] == 15.0
    assert out["slots"]["threshold_is_default"] is False


def test_ndvi_drop_default_threshold_when_unspecified():
    # ذكر NDVI وانخفاض بلا رقم ⇒ عتبة افتراضيّة مُوثَّقة (موسومة default، لا مُختلقة).
    out = parse_nl_intent("ما الحقول التي تراجع فيها مؤشّر الغطاء النباتي؟")
    assert out["intent"] == "ndvi_drop"
    assert out["slots"]["threshold_pct"] == 15.0
    assert out["slots"]["threshold_is_default"] is True


def test_alert_filter_crop_region_and_type():
    out = parse_nl_intent("اعرض حقول القمح في الجوف التي لديها تنبيه حرارة")
    assert out["intent"] == "alert_filter"
    assert out["slots"]["crop"] == "قمح"
    assert out["slots"]["region"] == "الجوف"
    assert out["slots"]["alert_type"] == "heat_stress"
    assert out["confidence"] > 0.8  # ثلاثة مُرشِّحات ⇒ ثقة عالية


def test_alert_filter_type_only_no_crop_region():
    out = parse_nl_intent("أظهر التنبيهات النشطة عن خطر المرض")
    assert out["intent"] == "alert_filter"
    assert out["slots"]["alert_type"] == "disease_risk"
    assert out["slots"]["crop"] is None
    assert out["slots"]["region"] is None


def test_irrigation_gap_with_days():
    out = parse_nl_intent("اعرض الحقول التي لم تُروَ منذ 5 أيّام")
    assert out["intent"] == "irrigation_gap"
    assert out["slots"]["days"] == 5
    assert out["slots"]["days_is_default"] is False


def test_irrigation_gap_default_days():
    # ريّ + «لم» بلا رقم ⇒ فجوة افتراضيّة مُوثَّقة.
    out = parse_nl_intent("ما الحقول التي لم تُسقَ مؤخّراً؟")
    assert out["intent"] == "irrigation_gap"
    assert out["slots"]["days"] == 5
    assert out["slots"]["days_is_default"] is True


def test_unsupported_query_is_rejected_with_reason():
    # طلب خارج القائمة ⇒ unsupported صريح (لا تخمين، لا تنفيذ).
    out = parse_nl_intent("احذف الحقل رقم 3 وأنشئ حقلاً جديداً")
    assert out["intent"] == "unsupported"
    assert out["supported"] is False
    assert out["reason_ar"]
    assert out["confidence"] == 0.0


def test_empty_query_is_unsupported():
    out = parse_nl_intent("   ")
    assert out["intent"] == "unsupported"
    assert out["supported"] is False


def test_supported_intents_whitelist_excludes_unsupported():
    assert "unsupported" not in SUPPORTED_INTENTS
    assert SUPPORTED_INTENTS == {"ndvi_drop", "alert_filter", "irrigation_gap"}


def test_intent_never_returns_sql_or_freeform():
    # ضمان أمنيّ: المخرجات خانات مُقيَّدة فقط — لا مفتاح يحمل SQL/جملة حُرّة.
    out = parse_nl_intent("اعرض حقول الطماطم التي لديها تنبيه رطوبة")
    assert set(out.keys()) <= {"intent", "slots", "confidence", "supported", "reason_ar"}
    assert "sql" not in out and "query" not in out
    assert out["slots"]["alert_type"] == "low_moisture"
    assert out["slots"]["crop"] == "طماطم"


@pytest.mark.parametrize(
    "value,expected",
    [("0%", 0), ("٠٪", 0), ("٢٠٪", 20), ("20٪", 20), ("٢٠٫٥٪", 20.5), ("0 بالمائة", 0)],
)
def test_explicit_ndvi_percent_never_implies_coffee(value, expected):
    result = parse_nl_intent(f"اعرض الحقول التي انخفض فيها NDVI بنسبة {value}")
    assert result["supported"]
    slots = result["slots"]
    assert slots["threshold_pct"] == expected
    assert slots["threshold_is_default"] is False
    assert slots["crop"] is None and slots["region"] is None


@pytest.mark.parametrize(
    "constraint",
    [
        "شمال الوادي",
        "بالجنوب",
        "غرب إب",
        "خلال آخر 30 يوم",
        "آخر ٣٠ يومًا",
        "منذ أسبوع",
        "-5%",
        "101٪",
        "10% أو 20%",
        "20",
        "نسبة غير معروفة",
    ],
)
def test_never_silently_broaden_ndvi_query(constraint):
    parsed = parse_nl_intent("انخفض NDVI " + constraint)
    assert not parsed["supported"] and parsed["intent"] == "unsupported"
    assert parsed["reason_ar"]


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("انخفض NDVI في محافظة", "حدّد اسم منطقة معروفة."),
        ("انخفض NDVI في حقول المحصول", "حدّد اسم محصول معروف."),
        ("اعرض NDVI في إب", "اذكر انخفاض مؤشر الغطاء النباتي."),
        ("انخفض NDVI أكثر من", "حدّد نسبة الانخفاض المطلوبة."),
    ],
)
def test_incomplete_ndvi_request_cannot_set_default_scope_or_threshold(query, reason):
    result = parse_nl_intent(query)
    assert result["intent"] == "unsupported"
    assert result["supported"] is False
    assert result["slots"] == {}
    assert result["reason_ar"] == reason


def test_real_coffee_and_governorate_filters_survive():
    slots = parse_nl_intent("انخفض NDVI في حقول البن بإب بنسبة ٢٠٪")["slots"]
    assert (slots["crop"], slots["region"], slots["threshold_pct"]) == ("بن", "إب", 20)


@pytest.mark.parametrize(
    "query",
    [
        "انخفض NDVI في حقول القمح والشعير",
        "تنبيهات القمح والبن في الجوف",
        "حقول القمح والسمسم لم ترو منذ ٣ أيام",
        "تنبيه حر في ذمار وصنعاء",
        "انخفاض NDVI في إب وتعز",
        "تنبيه حرارة شمال الوادي",
        "حقول البن جنوب إب لم ترو منذ ٤ أيام",
        "انخفض NDVI في وادي مجهول",
        "انخفض NDVI بالقرب من تعز",
        "انخفض NDVI الموسم الماضي",
        "تنبيهات الحرارة أمس",
        "تنبيه حرارة أو صقيع",
        "انخفض NDVI مع تنبيه رطوبة",
        "انخفض NDVI أقل من ٢٠٪",
        "لم ترو منذ خمسة أيام",
        "لم ترو منذ ٢٫٥ يوم",
        "لم ترو منذ صفر يوم",
        "لم ترو منذ ٠ يوم",
        "لم ترو منذ ٧ أيام أو ١٠ أيام",
        "لم ترو منذ أسبوعين",
        "لم ترو منذ",
        "لم ترو منذ ٢ يوم في الشهر الماضي",
        "وريني حقول البن بإب اللي تسقى كل ٣ أيام",
        "الحقول التي لم ترو كل ٥ أيام",
        "حقول القمح التي يتم ريها منذ ٤ أيام",
        "حقول الذرة التي تروى ٣ أيام",
        "تنبيهات البن بالشمال الشرقي لإب",
        "انخفض NDVI جنوب غرب ذي السفال",
        "حقول البن ما انخفض فيها NDVI",
    ],
)
def test_ambiguous_or_unresolved_scope_stops_before_dispatch(query):
    result = parse_nl_intent(query)
    assert result["intent"] == "unsupported"
    assert result["supported"] is False
    assert result["reason_ar"]


@pytest.mark.parametrize(
    "query,intent,expected",
    [
        (
            "وريني حقول البُنّ بإب اللي انخفض فيها NDVI بنسبة ١٢٫٥٪",
            "ndvi_drop",
            {"crop": "بن", "region": "إب", "threshold_pct": 12.5},
        ),
        (
            "وين حقول الذرة بذي السفال اللي لم ترو منذ ٧ ايام؟",
            "irrigation_gap",
            {"crop": "ذرة", "region": "ذي السفال", "days": 7, "days_is_default": False},
        ),
        (
            "أظهر تنبيهات الحرّ للقمح بمأرب",
            "alert_filter",
            {"crop": "قمح", "region": "مأرب", "alert_type": "heat_stress"},
        ),
        (
            "اعرض تنبيهات الرطوبة في الحديدة",
            "alert_filter",
            {"crop": None, "region": "الحديدة", "alert_type": "low_moisture"},
        ),
    ],
)
def test_local_wording_preserves_all_filters(query, intent, expected):
    result = parse_nl_intent(query)
    assert result["intent"] == intent
    assert result["slots"].items() >= expected.items()


def test_all_fields_is_not_a_recurring_irrigation_schedule():
    result = parse_nl_intent("اعرض كل حقول البن بإب التي تأخر ريها ٣ أيام")
    assert result["intent"] == "irrigation_gap"
    assert result["slots"] == {"days": 3, "days_is_default": False, "crop": "بن", "region": "إب"}


@pytest.mark.parametrize("phrase", ["الأمطار الغزيرة", "الامطار الغزيرة", "المطر الغزير"])
def test_definite_heavy_rain_filter(phrase):
    query = f"اعرض تنبيهات {phrase}"
    assert parse_nl_intent(query)["slots"]["alert_type"] == "heavy_rain"
    assert not parse_nl_intent(query + " والصقيع")["supported"]
