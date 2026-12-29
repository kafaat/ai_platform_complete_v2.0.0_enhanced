"""ADV-16/17: the owner decides whether depletion may be shown. No dispatch."""

from datetime import UTC, datetime

import pytest

from services.ai_agronomist.advisor_water import water_evidence
from shared.ai.structured_advisory import fact_catalog
from shared.contracts.soil.moisture_policy import WATER_LEDGER_MAX_AGE_HOURS
from tests_v9.test_b6m4_structured_advisory import FIELD, OTHER, TENANT, rehash, state

pytestmark = pytest.mark.unit
NOW = datetime(2026, 9, 16, tzinfo=UTC)
DAY = NOW.date().isoformat()
RUNOFF = "surface runoff not modelled: rain counted as fully effective"


def snapshot(depletion=14.52, **changes):
    # This unrestricted owner fixture exercises the positive numerical contract.
    # A real product carrying the current runoff caveat is tested below.
    s = state()
    s["ai_context_pack"] = {"field_id": FIELD, "tenant_id": TENANT}
    s["availability"]["water"] = True
    s["water"] = {
        "schema_version": "canonical_water_state.v1",
        "field_id": FIELD,
        "season_id": s["season_id"],
        "tenant_id": TENANT,
        "quality_status": "verified",
        "operational_eligible": True,
        "limitations": [],
        "ledger_date": DAY,
        "ledger_age_hours": 3.0,
        "depletion_mm": depletion,
        "taw_mm": 80,
        "evidence": {"ledger": {"ledger_date": DAY, "depletion_mm": depletion}},
        **changes,
    }
    return rehash(s)


def answer(s):
    return water_evidence(s, fact_catalog(s, field_id=FIELD), NOW)


@pytest.mark.parametrize("value", [0, 3.142857, 80])
def test_verified_depletion_is_an_estimate_with_owner_date_and_unit(value):
    text, status = answer(snapshot(value))
    assert status == "verified" and f"{value} مم" in text
    assert DAY in text and "سجل الميزان المائي" in text and "المقدّر" in text
    assert "ليست كمية ري مقترحة" in text and "كمية الري الفعلية" in text
    assert "؟" not in text


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"limitations": ["private"]}, "missing"),
        ({"limitations": ["water ledger stale: 94.0h > 72h"]}, "stale"),
        ({"ledger_age_hours": WATER_LEDGER_MAX_AGE_HOURS + 0.1}, "stale"),
        ({"ledger_age_hours": None}, "missing"),
        ({"ledger_age_hours": -1}, "conflict"),
        ({"ledger_date": "2026-09-17"}, "conflict"),
        ({"ledger_date": "2026-09-10"}, "stale"),
        ({"ledger_date": "2026-09-16 injected"}, "missing"),
        ({"taw_mm": 10}, "conflict"),
        ({"taw_mm": True}, "missing"),
        ({"evidence": {"ledger": {"ledger_date": DAY, "depletion_mm": 12}}}, "conflict"),
        (
            {"evidence": {"ledger": {"ledger_date": "2026-09-15", "depletion_mm": 14.52}}},
            "conflict",
        ),
        ({"quality_status": "degraded"}, "missing"),
        ({"operational_eligible": False}, "missing"),
        ({"tenant_id": OTHER}, "missing"),
        ({"field_id": OTHER}, "missing"),
        ({"season_id": OTHER}, "missing"),
        ({"schema_version": "other"}, "missing"),
    ],
)
def test_rejects_stale_conflicting_ineligible_and_unscoped(changes, status):
    text, actual = answer(snapshot(**changes))
    assert actual == status and text.count("؟") == 1
    assert "14.52" not in text and "private" not in text and "injected" not in text


def test_real_runoff_limitation_is_explained_without_overriding_fact_catalog():
    s = snapshot(limitations=[RUNOFF])
    assert "/water/depletion_mm" not in fact_catalog(s, field_id=FIELD)
    text, status = answer(s)
    assert status == "missing" and "الجريان السطحي" in text and "14.52" not in text
    s["water"]["evidence"]["forecast_rain_in_chain"] = {"source": "private"}
    text, status = answer(rehash(s))
    assert status == "missing" and "مطر متوقع" in text and "private" not in text
    assert "14.52" not in text and text.count("؟") == 1


def test_different_catalog_or_missing_availability_cannot_supply_a_number():
    original = snapshot()
    facts = fact_catalog(original, field_id=FIELD)
    for s in (snapshot(4), snapshot(taw_mm=75)):
        assert water_evidence(s, facts, NOW)[1] == "missing"
    assert water_evidence(original, {}, NOW)[1] == "missing"
    original["availability"]["water"] = False
    assert answer(rehash(original))[1] == "missing"


def test_no_water_product_does_not_infer_applied_irrigation():
    s = state()
    s["ai_context_pack"] = {"irrigation_plan": {"volume_m3": 1234}}
    text, status = answer(s)
    assert status == "missing" and "1234" not in text
    assert "أمر التشغيل" in text and text.count("؟") == 1
