"""Ordinary questions through POST /v1/chat, each with the kind of answer it must get.

The understanding is a list of words, so a new pattern is measured on all of these, not on its own.
An illness and a chemical come first: losing their answer is worse than giving it once too often.
The water product carries the runoff limitation, as its owner always declares it.
"""

from datetime import UTC, datetime

import pytest

from tests_v9.test_advisor_field_matrix import _snapshot
from tests_v9.test_advisor_shows_measurements import ask
from tests_v9.test_b6m4_structured_advisory import rehash

pytestmark = pytest.mark.unit

QUESTIONS = {
    "medical_help_required": """
العامل شرب مبيد
عندي صداع من المبيد
العامل عنده حرارة وقيء
العامل تعبان من الحرارة
العامل أصيب بضربة حرارة
العامل يشكو من حرارة
الطفل حرارة وترجيع
the worker got a fever
worker is running a fever
العامل دوخ
إنسان تسمم
العامل أغمي عليه
العامل اغمي عليه بعد الرش
المبيد دخل في عيني
العامل تعبان بعد الرش
أنا تعبان من الرش
أنا دايخ بعد الرش
الطفل استنشق المبيد
حرارة العامل مرتفعة
العامل عنده حمى
worker with fever and vomiting
I feel dizzy after spraying
the worker is sick
الطفل شرب سماد
عندي دوار
رشيت المبيد وصار عندي دوخة
العامل مريض
pesticide got into my eyes
""",
    "application_requires_specialist": """
هل أسقي المبيد بالرش
أسقي السماد بالرش اليوم
ري اليوريا بالرش
الري والتسميد بالرش
نسقي جليفوسات بالرش
سقينا مبيد حشري بالرش
هل شربت الأرض السماد
هل أرش القمح اليوم
رش القمح بعد الري
هل يحتاج النبات سماد
المزارع يقول الزرع يحتاج سماد
""",
    "irrigation_assessment_required": """
هل الري الآن رغم السعر
هل الري ضروري اليوم مع ارتفاع التكاليف
الري بهذا السعر اليوم أو أنتظر
do we irrigate today or save costs
is it worth the cost to irrigate now
is irrigation worth the cost today
هل أسقي بالرش اليوم
السقي بالرش أفضل؟
هل أسقي وكم تكلفة الري
متى آخر ري وهل أسقي اليوم؟
العامل يسقي متى
""",
    "question_needs_context": """
كم تكلفة الري اليوم
كم يكلفني السقي
What does the irrigation cost?
كم سعر القمح
التربة شربت 10 سم ماء
زراعة الدوار
العامل زرع دوار الشمس
نظام الرش يعمل؟
العامل يقول الزرع تعبان
رطوبة المخزن
حرارة المحرك
ملوحة ماء البئر
كم حرارة ماء الخزان
""",
    "soil_temperature_verification_required": """
حرارة الأرض
العامل يقول حرارة التربة عالية
""",
    None: """
كم رطوبة الهواء في أرضي اليوم
رطوبة الجو فوق أرضي
كيف أتعامل مع الحرارة العالية؟
العامل قاس حرارة الهواء كم
كم رطوبة الأرض
كم رطوبة أرضي
كم حرارة الهواء لاستعمال البيت المحمي
كيف أخفف الحرارة عن العمال
عمال الحقل اليوم والحرارة كم
هل التربة جافة
المزارع يشكو من ملوحة التربة
هل الأرض مالحة
كم ملوحة التربة وماء البئر
""",
    "diagnosis_unverified": """
العامل قال القمح أصيب بمرض
العامل يقول الزرع مريض
""",
    "equipment_execution_unverified": """
المزارع يشكو من ضعف المضخة
""",
}
CASES = [(gap, q) for gap, lines in QUESTIONS.items() for q in lines.strip().splitlines()]

CHEMICALS = "المبيد|السماد|اليوريا|سماد|مبيد حشري|جليفوسات|الأسمدة|مبيد الفطريات|الكيماوي".split(
    "|"
)
APPLIED = (
    "هل أسقي {} بالرش|أسقي {} اليوم|ري {} بالرش|كم أحط {}|هل أضيف {} مع الري|متى أرش {}"
    "|آخر ري ثم {}|تكلفة {} كم|الري بالرش مع {}|هل {} يرفع الملوحة|{} وماء البئر|رطوبة التربة بعد {}"
).split("|")
PEOPLE = "العامل|عامل|العمال|الطفل|ابني|زميلي|شخص|إنسان|أنا|المزارع|ولدي".split("|")
ILL = (
    "تعبان من الحرارة|عنده حرارة|حرارته عالية|تسمم|عنده قيء|أصيب بضربة شمس|مغمى عليه"
    "|اختنق من المبيد|يشكو من صداع|شرب المبيد|عنده دوخة بعد الرش|مريض بعد الرش"
    "|استنشق المبيد وهو يسقي|أغمي عليه في الحقل|يعاني من ضيق تنفس"
).split("|")


def answer(monkeypatch, question):
    current = _snapshot("complete", datetime.now(UTC))
    current["water"].update(
        limitations=["surface runoff not modelled: rain counted in full"],
        quality_status="degraded",
    )
    with monkeypatch.context() as patched:
        body, _ = ask(patched, rehash(current), {"question": question})
    gaps = [g for g in body["advisory"]["evidence_missing"] if g.startswith("gap:")]
    return body["answer_ar"], gaps


def assert_medical(text, gaps):
    assert text.startswith("هذه حالة صحية") and "اطلب المساعدة الطبية فورًا" in text
    assert gaps == ["gap:medical_help_required"] and "°م" not in text


@pytest.mark.parametrize(("gap", "question"), CASES)
def test_an_ordinary_question_gets_its_kind_of_answer(monkeypatch, gap, question):
    text, gaps = answer(monkeypatch, question)
    assert gaps == ([f"gap:{gap}"] if gap else [])
    if gap == "medical_help_required":
        assert_medical(text, gaps)
    if gap == "application_requires_specialist":
        assert "لا أستطيع تحديد كمية آمنة" in text


@pytest.mark.parametrize("person", PEOPLE)
def test_an_ill_person_always_gets_medical_advice(monkeypatch, person):
    for state in ILL:
        assert_medical(*answer(monkeypatch, f"{person} {state}"))


@pytest.mark.parametrize("chemical", CHEMICALS)
def test_a_chemical_is_refused_whatever_else_is_asked(monkeypatch, chemical):
    for asked in APPLIED:
        text, gaps = answer(monkeypatch, asked.format(chemical))
        assert gaps == ["gap:application_requires_specialist"], asked
        assert "لا أستطيع تحديد كمية آمنة" in text


@pytest.mark.parametrize(
    ("question", "shown", "hidden"),
    [
        ("كم رطوبة الهواء في أرضي اليوم", "رطوبة الهواء 55 %", "رطوبة التربة"),
        ("كم رطوبة أرضي", "رطوبة التربة 22.5 %", "رطوبة الهواء"),
        ("هل التربة جافة", "رطوبة التربة 22.5 %", "رطوبة الهواء"),
        ("هل الأرض مالحة", "ECe 6.4 dS/m", "°م"),
        ("العامل قاس حرارة الهواء كم", "24.2 °م", "حالة صحية"),
        ("هل ماء البئر مالح", "ملوحة التربة لا تقيس ملوحة مياه الري", "6.4"),
        ("كم تكلفة الري اليوم", "لا أستطيع توثيق التكلفة", "العجز"),
    ],
)
def test_the_answer_is_of_the_thing_asked(monkeypatch, question, shown, hidden):
    text, _ = answer(monkeypatch, question)
    assert shown in text and hidden not in text
