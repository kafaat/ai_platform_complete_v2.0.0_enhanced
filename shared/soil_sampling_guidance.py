"""Field collection guidance shared by the sampling planner and the protocol API.

It also holds the one sample-currency policy the advice paths share (VRA lab support,
field 4R plan): when an approved soil-lab sample still counts as *current* evidence.
"""

from __future__ import annotations

from datetime import date, datetime

# Numeric depths come from the local laboratory's calibration and field protocol.
PURPOSE_GUIDANCE = {
    "no_till": "خذ طبقات منفصلة في الحقل غير المحروث عند فحص التدرّج السطحي. اتبع أعماق المعايرة المعتمدة لكل تحليل.",
    "fertility": "وزّع جسات متساوية الحجم داخل وحدة الإدارة المتجانسة، وافصل البقع الشاذة. حدّد العمق الذي عاير المختبر عليه اختبار الخصوبة.",
    "nitrate": "خذ جسات موزعة داخل الوحدة حتى العمق الذي يحدده المختبر والمحصول وعمق الجذور الفعلي. ضع كل طبقة في كيس مستقل وسجّل وقت الجمع قبل التسميد.",
    "salinity": "افصل البقع المتأثرة عن مواضع المقارنة وخذ طبقات مستقلة عبر منطقة الجذور. في التنقيط افصل وسط البلل عن حافته، وسجّل المسافة من النقاطة وتوقيت الري وطريقة مستخلص الملوحة.",
    "orchard": "اختر أشجاراً ممثلة من قطاع إدارة واحد، وكرّر المسافة من الجذع والنقاطة داخل منطقة البلل. افصل كل عمق وموضع بلل والصنف أو الأصل المختلف.",
    "texture": "اختر موضعاً ممثلاً لكل وحدة تربة، وافصل الآفاق أو طبقات العمق في أكياس مستقلة. اطلب نسب الرمل والغرين والطين من المختبر.",
}


COMPOSITE_PURPOSES = frozenset({"fertility", "nitrate", "orchard", "no_till"})


# ── Sample currency for current advice (F-SN-01 / F-SN-04) ─────────────────────────
# Days since collection after which an approved soil-lab sample no longer gives *current*
# eligibility for a nutrient or lime recommendation. It mirrors the canonical nutrient
# ledger (sahool-platform ``api/canonical_nutrient_ledger.py``: ``max_soil_age_days=730``
# and ``SOIL_SUPPLY_TTL_DAYS`` P/K = 730); a parity test keeps them equal. An older
# sample stays a historical record that readers still show — it only stops granting
# current-advice eligibility. Local agronomic policy may shorten this, never lengthen it.
SOIL_LAB_CURRENT_ADVICE_MAX_AGE_DAYS = 730

# Phosphorus extraction the platform's P thresholds are calibrated on (Olsen; the 4R
# engine's ``recommend_phosphorus``). Bray/Mehlich/total-P values are not comparable.
OLSEN_P_METHOD_CODES = frozenset({"olsen", "olsen_p", "olsen-p"})

# Olsen-P (mg/kg) below which the platform reads the soil as needing phosphorus; at or above
# it the need is low. One constant for the 4R engine (``recommend_phosphorus``) and VRA lab
# support. It is approximate: the local value is an agronomist's decision, changed here only.
OLSEN_P_DEFICIENT_BELOW_MG_KG = 10.0


def _collection_date(sampled_on) -> date | None:
    if isinstance(sampled_on, datetime):
        return sampled_on.date()
    if isinstance(sampled_on, date):
        return sampled_on
    if isinstance(sampled_on, str) and sampled_on.strip():
        try:
            return date.fromisoformat(sampled_on.strip()[:10])
        except ValueError:
            return None
    return None


def sample_currency_limitation(
    sampled_on,
    as_of: date,
    max_age_days: int = SOIL_LAB_CURRENT_ADVICE_MAX_AGE_DAYS,
) -> str | None:
    """``None`` when the sample is current evidence on ``as_of``; else the reason it is not.

    An undated (or unparseable) collection date is never assumed current.
    """
    collected = _collection_date(sampled_on)
    if collected is None:
        return "sample_collection_date_unknown"
    age_days = (as_of - collected).days
    if age_days < 0:
        return "sample_dated_in_future"
    if age_days > max_age_days:
        return "sample_older_than_current_advice_policy"
    return None
