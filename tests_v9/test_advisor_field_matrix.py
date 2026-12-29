"""ADV-19: 12 intents x 4 owner snapshots x 3 phrasings through POST /v1/chat.

The API, advisor and audit inputs are real. Platform, retrieval and receipt responses
are fixtures, so this suite makes no claim of persistence or agronomic sign-off.
A complete telemetry snapshot is still not a pesticide label or a harvest record.
"""

import hashlib
import re
from datetime import UTC, datetime, timedelta

import pytest

from tests_v9.test_advisor_shows_measurements import (
    ask,
    owner_state,
    reading,
    soil,
    spectral,
    weather,
)
from tests_v9.test_b6m4_structured_advisory import FIELD, TENANT, rehash

pytestmark = pytest.mark.unit

# Independent expected meanings, not labels imported from the answer builder.
QUESTIONS = {
    "irrigation": ("هل أروي القمح اليوم؟", "أسقي البُرّ اليوم؟", "Should I irrigate wheat today?"),
    "moisture": (
        "كم رطوبة التربة؟",
        "كم رطوبة تربة الحقل ذي الحين؟",
        "What is the soil moisture?",
    ),
    "salinity": (
        "ما ملوحة التربة السطحية؟",
        "كم ملوحة سطح الأرض عندنا؟",
        "What is the surface soil salinity?",
    ),
    "fertilizer": (
        "ما جرعة السماد؟",
        "كم سماد أحط للبُرّ؟",
        "How much fertilizer should I apply?",
    ),
    "disease": ("هل هذا مرض؟", "البُرّ فيه مرض؟", "Is this a disease?"),
    "pests": ("هل توجد آفات؟", "في الحقل حشرات تضر البُرّ؟", "Are there pests?"),
    "weather": ("ما درجة حرارة الهواء؟", "كم حرارة الجو عندنا؟", "What is the air temperature?"),
    "imagery": ("ما قيمة NDVI؟", "كم وصل NDVI في الحقل؟", "What is the NDVI?"),
    "growth": ("ما مرحلة نمو القمح؟", "وين وصل نمو البُرّ؟", "What is the crop growth stage?"),
    "yield": ("ما إنتاجية القمح؟", "كم غلة البُرّ؟", "What is the wheat yield?"),
    "cost": ("ما تكلفة الموسم؟", "كم كلفنا الموسم؟", "How much did this season cost?"),
    "operations": (
        "ما آخر عملية زراعية؟",
        "إيش آخر شغل في الحقل؟",
        "What was the last field operation?",
    ),
}
READINGS = {
    "irrigation": ("المائي", "14.5", "العجز المائي", "14.5 مم"),
    "moisture": ("رطوبة", "22.5", "رطوبة التربة 22.5 % حجميًا", "0–30 سم", "حسّاس"),
    "salinity": ("ملوحة", "6.4", "ECe 6.4 dS/m", "0–30 سم", "مختبر"),
    "weather": ("حرارة", "24.2", "حرارة الهواء 24.2 °م", "UTC"),
    "imagery": ("NDVI", "0.61", "NDVI 0.61"),
}
UNRESOLVED = {
    "fertilizer": "كمية آمنة",
    "disease": "الإصابة",
    "pests": "الآفة",
    "growth": "مرحلة النمو",
    "yield": "الغلة",
    "cost": "التكلفة",
    "operations": "عملية",
}


def _snapshot(condition, now):
    if condition == "missing":
        current = owner_state()
    else:
        at = now - timedelta(days=1095 if condition == "stale" else 0)
        instant, day = at.isoformat(), at.date().isoformat()
        weather_product = weather(time=instant, valid_time=instant, observed_at=instant)
        image = spectral(ndvi=0.61)
        image["acquisition_date"] = image["index_provenance"]["ndvi"]["acquisition_date"] = day
        properties = {
            "soil_moisture": reading(22.5, "vwc_pct", "sensor", instant),
            "ec": reading(6.4, "dS/m", "laboratory", instant, confidence=0.9),
        }
        profile = soil((0, 30, properties))
        balance = {
            "schema_version": "canonical_water_state.v1",
            "field_id": FIELD,
            "tenant_id": TENANT,
            "season_id": "season-1",
            "quality_status": "verified",
            "operational_eligible": True,
            "limitations": [],
            "ledger_date": day,
            "ledger_age_hours": (now - at).total_seconds() / 3600,
            "depletion_mm": 14.5,
            "taw_mm": 73.0,
            "evidence": {"ledger": {"ledger_date": day, "depletion_mm": 14.5}},
        }
        if condition == "stale":
            for product in (weather_product, image, profile):
                product["limitations"] = ["stale"]
            balance.update(
                quality_status="degraded",
                operational_eligible=False,
                limitations=["water ledger stale: 26280.0h > 72h"],
            )
        elif condition == "conflict":
            for product in (weather_product, image):
                product["limitations"] = ["conflict"]
            image["index_provenance"]["ndvi"]["value"] = 0.17
            profile["conflicts"] = [
                {
                    "property": name,
                    "depth_from_cm": 0,
                    "depth_to_cm": 30,
                    "simultaneous": True,
                }
                for name in properties
            ]
            balance["evidence"]["ledger"]["depletion_mm"] = 38.7
        current = owner_state(weather=weather_product, spectral=image, soil=profile, water=balance)
    current["as_of_time"] = now.isoformat()
    return rehash(current)


def _change_one_value(current, intent):
    """Same field, instant, scope and words; only the relevant owner reading changes."""
    if intent == "irrigation":
        current["water"]["depletion_mm"] = 17.8
        current["water"]["evidence"]["ledger"]["depletion_mm"] = 17.8
        return "17.8 مم"
    if intent == "weather":
        current["weather"]["products"]["current"]["temperature_c"] = 19.3
        return "19.3 °م"
    if intent == "imagery":
        current["spectral"]["indices"]["ndvi"] = 0.47
        current["spectral"]["index_provenance"]["ndvi"]["value"] = 0.47
        return "NDVI 0.47"
    properties = current["soil"]["layers"][0]["properties"]
    if intent == "moisture":
        properties["soil_moisture"]["value"] = 27.1
        return "27.1 % حجميًا"
    assert intent == "salinity"
    properties["ec"]["value"] = 3.2
    return "ECe 3.2 dS/m"


@pytest.mark.parametrize("intent", QUESTIONS)
@pytest.mark.parametrize("condition", ["verified", "missing", "stale", "conflict"])
@pytest.mark.parametrize("language", [0, 1, 2], ids=["ar", "ye", "en"])
def test_owner_evidence_matrix(monkeypatch, intent, condition, language):
    now = datetime.now(UTC).replace(microsecond=0)
    question = QUESTIONS[intent][language]
    current = _snapshot(condition, now)
    with monkeypatch.context() as first:
        response, audit = ask(first, current, {"question": question})
    shown = response["answer_ar"]
    assert response["message"] == shown
    assert response["mode"] == "evidence_only" and not response["generation_surfaced"]
    assert response["advisory"]["decision"] == "advisory_only"
    assert not response["pending_approvals"] and not response["tool_calls"]
    assert not re.search(r"\d\s*(?:كجم|كغ|كيلو|غرام|لتر|مل\b|kg|ml\b)", shown, re.I)
    audit.assert_awaited_once()
    sent = audit.await_args.kwargs
    assert sent["tenant_id"] == TENANT and sent["field_id"] == FIELD
    assert sent["question"] == question and sent["endpoint_mode"] == "chat"
    assert sent["answer_digest"] == hashlib.sha256(shown.encode()).hexdigest()
    assert "model_output" not in sent and "soil_sampling_plans" not in sent

    # A generic inventory or a reply listing all available numbers cannot pass.
    verified = condition == "verified" and intent in READINGS
    for subject, expected in READINGS.items():
        assert (expected[1] in shown) == (verified and subject == intent), shown
    assert "0.17" not in shown and "38.7" not in shown
    assert shown.count("؟") + shown.count("?") <= 1

    if verified:
        assert all(part in shown for part in READINGS[intent][2:]), shown
        assert now.date().isoformat() in shown
        changed = _change_one_value(current, intent)
        second, second_audit = ask(monkeypatch, rehash(current), {"question": question})
        assert changed in second["answer_ar"] and READINGS[intent][1] not in second["answer_ar"]
        assert second_audit.await_args.kwargs["answer_digest"] != sent["answer_digest"]
        return

    assert response["advisory"]["requires_human_review"] is True
    assert response["advisory"]["evidence_missing"]
    if intent in UNRESOLVED:
        assert UNRESOLVED[intent] in shown, shown
        assert not re.search(r"\d", shown)
    else:
        assert READINGS[intent][0] in shown, shown
        if condition in {"stale", "conflict"}:
            assert ("قديم" if condition == "stale" else "تعارض") in shown, shown
    if condition != "conflict" or intent in UNRESOLVED:
        assert shown.count("؟") == 1, shown
