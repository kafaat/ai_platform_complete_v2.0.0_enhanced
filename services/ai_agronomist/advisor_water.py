"""Report canonical depletion only. This read path cannot schedule or authorise irrigation."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from math import isfinite

from shared.ai.structured_advisory import digest
from shared.contracts.soil.moisture_policy import WATER_LEDGER_MAX_AGE_HOURS

_PATH = "/water/depletion_mm"
_CAUTION = " لا أستطيع حسم الحاجة إلى الري. الخطة أو أمر التشغيل لا يثبتان كمية الري الفعلية."
_MISSING = (
    "لا يتوفر سجل مؤهل للميزان المائي لهذا الحقل."
    + _CAUTION
    + " ما آخر كمية ري سجّلها عدّاد التدفق؟",
    "missing",
)
_CONFLICT = (
    "يوجد تعارض في بيانات الميزان المائي، فحجبت القيمة."
    + _CAUTION
    + " هل يمكنك التحقق من سجل المياه لهذا الحقل؟",
    "conflict",
)
_STALE = (
    "سجل الميزان المائي قديم، فلا أعرضه كحالة راهنة."
    + _CAUTION
    + " هل يتوفر سجل مائي أحدث لهذا الحقل؟",
    "stale",
)


def _number(value: object) -> bool:
    try:
        return type(value) in (float, int) and isfinite(value)
    except OverflowError:
        return False


def water_evidence(state: dict, facts: dict, now: datetime) -> tuple[str, str]:
    """Use only the authenticated owner snapshot and its validated fact_catalog.

    The ledger day is local to the owner. Its age comes from the owner's clock.
    No RAW comparison, substitution of planned irrigation or conversion to an order.
    """
    if not isinstance(state, dict) or not isinstance(state.get("water"), dict):
        return _MISSING
    water = state["water"]
    pack = state.get("ai_context_pack")
    tenant = pack.get("tenant_id") if isinstance(pack, dict) else state.get("tenant_id")
    scope = {
        "tenant_id": tenant,
        "field_id": state.get("field_id"),
        "season_id": state.get("season_id"),
    }
    if (
        not all(scope.values())
        or any(water.get(k) != v for k, v in scope.items())
        or state.get("tenant_id", tenant) != tenant
        or water.get("schema_version") != "canonical_water_state.v1"
        or not isinstance(state.get("availability"), dict)
        or state["availability"].get("water") is not True
        or not isinstance(state.get("evidence_digests"), dict)
        or state["evidence_digests"].get("water") != digest(water)
    ):
        return _MISSING

    limits = water.get("limitations")
    if not isinstance(limits, list) or not all(isinstance(s, str) for s in limits):
        return _MISSING
    age = water.get("ledger_age_hours")
    if any(s.startswith("water ledger stale:") for s in limits):
        return _STALE
    if not _number(age) or now.tzinfo is None:
        return _MISSING
    if age > WATER_LEDGER_MAX_AGE_HOURS:
        return _STALE
    try:
        day = date.fromisoformat(water["ledger_date"])
    except (KeyError, TypeError, ValueError):
        return _MISSING
    if day.isoformat() != water["ledger_date"]:
        return _MISSING
    # The snapshot has no ledger zone. Reject impossible dates even if a cached
    # product still says it was fresh. A UTC offset is always under one day.
    elapsed = now.astimezone(UTC) - datetime(day.year, day.month, day.day, tzinfo=UTC)
    if age < 0 or elapsed <= -timedelta(days=1):
        return _CONFLICT
    if elapsed >= timedelta(days=1, hours=WATER_LEDGER_MAX_AGE_HOURS):
        return _STALE

    evidence = water.get("evidence")
    row = evidence.get("ledger") if isinstance(evidence, dict) else None
    if not isinstance(row, dict):
        return _MISSING
    value, capacity = water.get("depletion_mm"), water.get("taw_mm")
    if not all(_number(v) for v in (value, capacity, row.get("depletion_mm"))):
        return _MISSING
    if (
        capacity <= 0
        or not 0 <= value <= capacity
        or row.get("ledger_date") != day.isoformat()
        or row["depletion_mm"] != value
    ):
        return _CONFLICT

    # The live owner currently always declares runoff as a limitation. Explain
    # it without lifting the fact_catalog ban on any limited product.
    if "forecast_rain_in_chain" in evidence or any(
        s.startswith("depletion_lower_bound_forecast_rain") for s in limits
    ):
        return (
            "لا يتوفر عجز مائي موثّق. يدخل في الميزان مطر متوقع لم يتأكد هطوله."
            + _CAUTION
            + " هل تتوفر قراءة مطر مقاسة لتلك الفترة؟",
            "missing",
        )
    if any(s.startswith("surface runoff not modelled:") for s in limits):
        return (
            "لا يتوفر عجز مائي موثّق. يحتسب الميزان كامل المطر دون تقدير الجريان السطحي."
            + _CAUTION
            + " هل لوحظ جريان سطحي في الحقل بعد المطر؟",
            "missing",
        )

    fact = facts.get(_PATH) if isinstance(facts, dict) else None
    if (
        limits
        or water.get("quality_status") != "verified"
        or water.get("operational_eligible") is not True
        or not isinstance(fact, dict)
        or fact.get("path") != _PATH
        or fact.get("product_digest") != state["evidence_digests"]["water"]
        or not _number(fact.get("value"))
        or fact["value"] != value
    ):
        return _MISSING
    return (
        f"بحسب سجل الميزان المائي بتاريخ {day.isoformat()} بلغ العجز المائي المقدّر "
        f"{value} مم. هذه قيمة استنزاف وليست كمية ري مقترحة." + _CAUTION,
        "verified",
    )
