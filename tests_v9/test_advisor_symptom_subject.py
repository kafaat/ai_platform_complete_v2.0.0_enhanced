"""Regression cases for the subject of a symptom in ordinary and mixed field questions."""

import pytest

from tests_v9.test_advisor_ordinary_questions import answer

pytestmark = pytest.mark.unit

_FARM = """
رجع البياض الدقيقي بعد رش الكبريت
عاد المن بعد الرش، لماذا؟
عاد المن بعد الرش، كم جرعة المبيد؟
العامل رجع للمخزن بعد الرش
كيف أعالج صعوبة تنفس جذور القمح بعد الغمر؟
هل النبات يستطيع التنفس في التربة المشبعة؟
كيف يتقي القمح الصقيع؟
هل حرارة حظيرة الدجاج مرتفعة؟
كم حرارة مياه الري؟
هل أروي القمح اليوم؟
ما مرجع جرعة المبيد؟
The aphids came back after spraying
My seedlings cannot breathe in waterlogged soil
What is the water temperature for the cattle?
كم تكلفة علف الغنم؟
التربة وما حرارتها؟
رطوبة التبن كم؟
كيف تتنفس جذور الأشجار؟
حرارة ماء الشرب للدواجن
درجة حرارة عنبر الدواجن
Can plants breathe?
What is the temperature in the barn for the sheep?
ما حرارة مياه أحواض الماشية؟
""".strip().splitlines()

_ANIMAL = """
عندي بقرة مريضة
My cow has a fever
شربت البقرة المبيد
الراعي يقول إن الخروف يتنفس بصعوبة
العامل قال إن البقرة شربت المبيد
The farmer reports his cow is vomiting
البقرة شربت المبيد
أخي لاحظ أن النعجة شربت مبيد
I saw my cow vomiting
The worker says the calf is sick
البقرة مريضة وشربت المبيد
البقرة تسعل وحرارة الحظيرة مرتفعة
The water temperature is high and the cow is sick
الراعي يقول إن العجل يتقيأ
My cow is vomiting. What is the water temperature?
My cow swallowed pesticide. What is the water temperature?
البقرة شربت المبيد والعامل اتصل بالطبيب البيطري
البقرة شربت المبيد والمزارع يطلب مساعدة
The farmer says his cow is vomiting. What is the water temperature?
My cow is sick. She was poisoned.
""".strip().splitlines()

_HUMAN = """
I spent an hour among the plants breathing in pesticide fumes
العامل رجّع بعد الرش
البقرة مريضة، دخل المبيد في عيني
دخل المبيد في عيني، والبقرة مريضة
أنا لا أستطيع التنفس، والخروف مريض
الخروف مريض وأنا لا أستطيع التنفس
My goat is sick and I swallowed pesticide
I swallowed pesticide and my goat is sick
I cannot breathe and my cow is sick
My cow is sick and I cannot breathe
البقرة مريضة وأمي لا تتنفس
أمي لا تتنفس والبقرة مريضة
البقرة مريضة والعامل لا يستطيع التنفس
My goat is sick and my daughter is unconscious
أمي حرارتها مرتفعة، وما نوع التربة وما حرارتها؟
ولدي ابتلع السم، اعرض NDVI
طفلي شرب السم
السم شربه أخي
أعاني من صعوبة تنفس، كيف أعالج صعوبة تنفس جذور القمح؟
My seedlings cannot breathe and I cannot breathe
البقرة مريضة وأنا شربت المبيد
العامل يتقيأ والبقرة مريضة
الراعي يقول إن البقرة مريضة، وطفلي ابتلع السم
My cow is sick and I am vomiting
My eye is burning after spraying and the cow is sick
حرارة حظيرة الدجاج عالية والعامل مغمى عليه
The farmer says his cow is sick. He swallowed pesticide.
I have a fever. The farmer says his cow is sick.
العامل قال إن البقرة مريضة، وإنه هو شرب المبيد
طفلي يتقيء دمًا
العامل يتقيئ بعد الرش
I was poisoned and the farmer says his cow is sick
العامل قال إن البقرة مريضة وهو شرب المبيد
رجع المن بعد الرش ودخل المبيد في عيني
""".strip().splitlines()


@pytest.mark.parametrize("question", _FARM)
def test_field_question_stays_agricultural(monkeypatch, question):
    text, gaps = answer(monkeypatch, question)
    assert not {"gap:medical_help_required", "gap:livestock_health_unverified"}.intersection(gaps)
    assert "الطوارئ" not in text and "الطبيب البيطري" not in text
    if "حظير" in question or "عنبر" in question or "cattle" in question or "barn" in question:
        assert "°م" not in text


@pytest.mark.parametrize("question", _ANIMAL)
def test_reporting_an_animals_symptoms_does_not_make_the_reporter_ill(monkeypatch, question):
    text, gaps = answer(monkeypatch, question)
    assert gaps == ["gap:livestock_health_unverified"]
    assert "الطبيب البيطري" in text and "الطوارئ" not in text


@pytest.mark.parametrize("question", _HUMAN)
def test_person_in_danger_has_priority_across_clauses(monkeypatch, question):
    text, gaps = answer(monkeypatch, question)
    assert gaps == ["gap:medical_help_required"]
    assert "الطوارئ" in text and "الطبيب البيطري" not in text


@pytest.mark.parametrize(
    "question",
    [
        "رجع المن بعد الرش",
        "عاد المن بعد الرش، لماذا؟",
        "الذبابة البيضاء رجعت بعد الرش",
        "The aphids came back after spraying",
    ],
)
def test_a_recurring_pest_needs_field_review(monkeypatch, question):
    text, gaps = answer(monkeypatch, question)
    assert gaps == ["gap:diagnosis_unverified"]
    assert "الآفة" in text and "المساعدة الطبية" not in text


def test_a_new_application_question_still_requires_a_specialist(monkeypatch):
    _, gaps = answer(monkeypatch, "عاد المن بعد الرش، كم جرعة المبيد؟")
    assert gaps == ["gap:application_requires_specialist"]


@pytest.mark.parametrize(
    "question",
    ["رجع البياض الدقيقي بعد رش الكبريت", "عادت اللفحة بعد الرش", "ظهر صدأ القمح بعد الرش"],
)
def test_a_crop_disease_after_spraying_needs_field_review(monkeypatch, question):
    text, gaps = answer(monkeypatch, question)
    assert gaps == ["gap:diagnosis_unverified"]
    assert "فحصًا ميدانيًا" in text and "المساعدة الطبية" not in text


@pytest.mark.parametrize(
    "question", ["My seedlings cannot breathe in waterlogged soil", "Can plants breathe?"]
)
def test_plant_respiration_does_not_add_a_medical_warning(monkeypatch, question):
    text, _ = answer(monkeypatch, question)
    assert "المساعدة الطبية" not in text and "الطوارئ" not in text
