#!/usr/bin/env python3
import logging as _log
import math
from datetime import UTC, datetime

from shared.agronomy.crop_salinity import EC_METHOD_UNKNOWN_AR, LEACHING_CHECKS_AR, below_ece_limit

_audit = _log.getLogger("guardrails.environmental_tier")
#!/usr/bin/env python3
"""
Tier 2: Environmental Safety Guardrails
Validates actions against:
- Water withdrawal limits (groundwater/surface)
- Soil health preservation
- Carbon footprint constraints
- Biodiversity protection (buffer zones)
"""


# ── EC محلول التسميد لكلّ محصول/مرحلة (dS/m) — حسّاسيّة الصنف ────────────────────
# عتبة عامّة (يطابق core.thresholds.FERTIGATION_EC_MAX_DS_M، خدمة منفصلة).
FERTIGATION_EC_DEFAULT_DS_M = 2.0
# ⚠ قيم أوّليّة (أدبيّات/مدخلات الخبير) — تحتاج معايرة يمنيّة موسّعة (محاصيل/مراحل أكثر).
# "_default" لكلّ محصول، مع تجاوز اختياريّ لكلّ مرحلة نموّ.
FERTIGATION_EC_BY_CROP = {
    "citrus": {"_default": 2.0, "flowering": 1.7},
    "potato": {"_default": 1.8, "tuber_initiation": 1.5},
    "alfalfa": {"_default": 2.5},
    "tomato": {"_default": 2.5, "flowering": 2.2},
}
# هامش التحذير: ضمن +15% فوق العتبة ⇒ WARN (حدّيّ)، فوقه ⇒ REJECT (حرق مؤكَّد). قابل للمعايرة.
FERTIGATION_EC_WARN_MARGIN = 1.15


def crop_ec_threshold(
    crop: str | None, stage: str | None, soil_texture: str | None = None
) -> float:
    """عتبة EC محلول التسميد للمحصول/المرحلة (dS/m) — حسّاسيّة الصنف.

    محصول مجهول ⇒ العتبة العامّة. soil_texture محجوز (لا تعديل بلا معايرة قوام).
    """
    crop_map = FERTIGATION_EC_BY_CROP.get((crop or "").strip().lower())
    if not crop_map:
        return FERTIGATION_EC_DEFAULT_DS_M
    return crop_map.get((stage or "").strip().lower(), crop_map["_default"])


def _measurement(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _valid_solution_sample(action: dict, context: dict) -> bool:
    """A monitored sample binds both readings to the same timestamp and farm policy."""
    ph = action.get("fertigation_ph")
    measured = action.get("fertigation_measured_at")
    max_age = context.get("fertigation_max_age_seconds")
    if not (_measurement(action.get("fertigation_ec_ds_m")) and _measurement(ph) and ph <= 14):
        return False
    if not (isinstance(measured, str) and _measurement(max_age) and max_age > 0):
        return False
    try:
        observed = datetime.fromisoformat(measured.replace("Z", "+00:00"))
        return (
            observed.tzinfo is not None
            and 0 <= (datetime.now(UTC) - observed).total_seconds() <= max_age
        )
    except (ValueError, OverflowError):
        return False


def check_fertigation_ec(
    crop: str | None, stage: str | None, ec_result: float, soil_texture: str | None = None
) -> tuple[str, float]:
    """تصنيف EC المحلول مقابل عتبة المحصول ⇒ (PASS | WARN | REJECT, العتبة)."""
    ec_max = crop_ec_threshold(crop, stage, soil_texture)
    if not _measurement(ec_result):
        return "REJECT", ec_max
    if ec_result <= ec_max:
        return "PASS", ec_max
    if ec_result <= ec_max * FERTIGATION_EC_WARN_MARGIN:
        return "WARN", ec_max
    return "REJECT", ec_max


def _known_amount(value) -> float | None:
    """A numeric reading, or None when absent/non-numeric. Absent is never zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


class EnvironmentalSafetyTier:
    """
    Environmental impact validation for farm actions.
    """

    # Yemen-specific water limits (m³ per hectare per season)
    WATER_LIMITS = {
        "groundwater": {"max_m3_ha_season": 10000, "critical_m3_ha_season": 8000},
        "surface": {"max_m3_ha_season": 15000, "critical_m3_ha_season": 12000},
        "mixed": {"max_m3_ha_season": 12000, "critical_m3_ha_season": 10000},
    }

    # Soil health thresholds
    SOIL_THRESHOLDS = {
        "salinity_ec_max": 4.0,  # dS/m
        "ph_min": 5.5,
        "ph_max": 8.5,
        "organic_matter_min_pct": 1.5,
        "erosion_risk_slope_pct": 15,
    }

    # EC محلول التسميد العامّ (dS/m) — يعكس core.thresholds.FERTIGATION_EC_MAX_DS_M
    # (خدمة منفصلة). العتبة لكلّ محصول/مرحلة في FERTIGATION_EC_BY_CROP أعلاه.
    FERTIGATION_EC_MAX_DS_M = FERTIGATION_EC_DEFAULT_DS_M

    # Carbon budget per hectare (kg CO2e/season)
    CARBON_BUDGET = {
        "wheat": 500,
        "barley": 450,
        "maize": 600,
        "sorghum": 400,
        "millet": 350,
        "rice": 800,  # High due to methane
        "potato": 300,
        "tomato": 400,
        "coffee": 200,  # Perennial, carbon sink
    }

    async def validate(self, action_type: str, action_data: dict, farm_context: dict) -> dict:
        findings = []
        suggestions = []
        passed = True

        crop = str(farm_context.get("crop", "wheat")).strip().lower()
        field_area_ha = farm_context.get("field_area_ha", 1.0)
        water_source = farm_context.get("water_source", "groundwater")

        if action_type == "irrigation":
            water_m3 = action_data.get("water_m3", 0)
            water_per_ha = water_m3 / field_area_ha if field_area_ha > 0 else water_m3

            # Check seasonal water limits
            season_used = farm_context.get("season_water_used_m3_ha", 0)
            total_projected = season_used + water_per_ha

            limits = self.WATER_LIMITS.get(water_source, self.WATER_LIMITS["groundwater"])

            if total_projected > limits["max_m3_ha_season"]:
                findings.append(
                    {
                        "severity": "HIGH",
                        "message": f"Projected water use {total_projected:.0f} m³/ha exceeds seasonal limit {limits['max_m3_ha_season']}",
                        "message_ar": f"الاستهلاك المتوقع {total_projected:.0f} م³/هكتار يتجاوز الحد الموسمي ({limits['max_m3_ha_season']})",
                        "rule": "water_limit_exceeded",
                    }
                )
                passed = False
                suggestions.append(
                    {
                        "field": "water_m3",
                        "value": max(0, (limits["max_m3_ha_season"] - season_used) * field_area_ha),
                        "text": "Reduce to stay within seasonal water budget",
                        "text_ar": "قلل الكمية للبقاء ضمن ميزانية المياه الموسمية",
                    }
                )
            elif total_projected > limits["critical_m3_ha_season"]:
                findings.append(
                    {
                        "severity": "MEDIUM",
                        "message": f"Water use approaching critical threshold {limits['critical_m3_ha_season']} m³/ha",
                        "message_ar": f"استهلاك المياه يقترب من الحد الحرج ({limits['critical_m3_ha_season']} م³/هكتار)",
                        "rule": "water_critical_approach",
                    }
                )

            # Check soil salinity risk from irrigation
            irrigation_ec = _known_amount(action_data.get("water_ec_ds_m"))
            current_soil_ec = _known_amount(farm_context.get("soil_ec_ds_m"))
            # Risk is excluded only by a KNOWN low reading; an absent EC is not 0 dS/m.
            water_risky = irrigation_ec is None or irrigation_ec > 2.0
            # Nor does a low EC of an extract other than ECe (or an undeclared one) exclude it.
            soil_low = (
                None
                if current_soil_ec is None
                else below_ece_limit(current_soil_ec, 2.5, farm_context.get("soil_ec_method"))
            )
            soil_risky = soil_low is not True
            if water_risky and soil_risky and (irrigation_ec is None or soil_low is None):
                findings.append(
                    {
                        "severity": "MEDIUM",
                        "message": "Irrigation water or soil EC unknown; salinity risk cannot be excluded",
                        "message_ar": "ملوحة مياه الري أو التربة (EC) غير معروفة — تعذّر استبعاد خطر التملّح؛ يتطلب مراجعة"
                        + (
                            f". EC التربة ({current_soil_ec}): {EC_METHOD_UNKNOWN_AR}"
                            if soil_low is None and current_soil_ec is not None
                            else ""
                        ),
                        "rule": "ec_unknown",
                    }
                )
                passed = False
            elif water_risky and soil_risky:
                findings.append(
                    {
                        "severity": "HIGH",
                        "message": f"Irrigation water EC {irrigation_ec} dS/m will increase soil salinity risk",
                        "message_ar": f"مياه الري ذات ملوحة {irrigation_ec} ديسي سيمنز/م ستزيد من خطر تملح التربة الحالية ({current_soil_ec})",
                        "rule": "salinity_risk",
                    }
                )
                suggestions.append(
                    {
                        "field": "water_source",
                        "value": "low_salinity_source",
                        "text": "Use a lower-EC water source; leach only after checking drainage, water table and sodium",
                        "text_ar": f"استخدم مصدر مياه أقل ملوحة؛ {LEACHING_CHECKS_AR}",
                    }
                )

        elif action_type == "fertilization":
            # حرق الجذور: EC المحلول النهائيّ مقابل عتبة **حسّاسيّة الصنف/المرحلة** (لا عتبة
            # ثابتة) ⇒ PASS/WARN/REJECT. فحص شرطيّ — فقط حين يُمرَّر fertigation_ec_ds_m.
            fert_ec = action_data.get("fertigation_ec_ds_m")
            # Keep standalone EC estimates distinct from measured solution samples.
            monitored = (
                "fertigation_ph" in action_data
                or "fertigation_measured_at" in action_data
                or action_data.get("fertigation", False) is not False
                or (
                    "fertigation_max_age_seconds" in farm_context
                    and "fertigation_ec_ds_m" in action_data
                )
            )
            if monitored and not _valid_solution_sample(action_data, farm_context):
                passed = False
                findings.append(
                    {
                        "severity": "HIGH",
                        "rule": "fertigation_sample_invalid",
                        "message": "A current paired EC/pH reading and farm freshness policy are required",
                        "message_ar": "يلزم قياس متزامن وحديث للملوحة والحموضة وحدّ لصلاحية القياس",
                    }
                )
            if fert_ec is not None:
                stage = action_data.get("growth_stage") or farm_context.get("growth_stage")
                soil_texture = farm_context.get("soil_texture")
                status, ec_max = check_fertigation_ec(crop, stage, fert_ec, soil_texture)
                if status in ("REJECT", "WARN"):
                    sev = "HIGH" if status == "REJECT" else "MEDIUM"
                    verb_ar = "يتجاوز" if status == "REJECT" else "يقترب من"
                    findings.append(
                        {
                            "severity": sev,
                            "message": (
                                f"Fertigation solution EC {fert_ec} dS/m vs root-burn "
                                f"threshold {ec_max} for {crop}/{stage or 'any'} ({status})"
                            ),
                            "message_ar": (
                                f"EC محلول التسميد {fert_ec} ديسي سيمنز/م {verb_ar} عتبة حرق "
                                f"الجذور ({ec_max}) لـ{crop}/{stage or 'أيّ مرحلة'} — خفّف أو جزّئ."
                            ),
                            "rule": (
                                "fertigation_ec_exceeded"
                                if status == "REJECT"
                                else "fertigation_ec_borderline"
                            ),
                        }
                    )
                    if status == "REJECT":
                        passed = False
                    suggestions.append(
                        {
                            "field": "fertigation_ec_ds_m",
                            "value": ec_max,
                            "text": "Dilute the nutrient solution or split into more passes",
                            "text_ar": "خفّف محلول التسميد أو جزّئه على دفعات أكثر",
                        }
                    )

            # Check carbon footprint of synthetic fertilizer production
            n_kg = _known_amount(action_data.get("N_kg_ha"))
            season_carbon = _known_amount(farm_context.get("season_carbon_kg_co2e"))
            crop_budget = self.CARBON_BUDGET.get(crop, 500)
            if n_kg is None or season_carbon is None:
                # Fail closed: absent N dose or season carbon is unknown, not zero.
                findings.append(
                    {
                        "severity": "MEDIUM",
                        "message": "N dose or season carbon unknown; carbon budget cannot be checked",
                        "message_ar": "جرعة النيتروجين أو كربون الموسم غير معروفة — تعذّر فحص ميزانية الكربون؛ يتطلب مراجعة",
                        "rule": "carbon_inputs_unknown",
                    }
                )
                passed = False
                fertilizer_carbon = projected_total = None
            else:
                # Synthetic N fertilizer: ~8 kg CO2e per kg N (production + transport)
                fertilizer_carbon = n_kg * 8
                projected_total = season_carbon + fertilizer_carbon

            if projected_total is not None and projected_total > crop_budget:
                findings.append(
                    {
                        "severity": "MEDIUM",
                        "message": f"Fertilizer carbon footprint {fertilizer_carbon:.0f} kg CO2e exceeds crop carbon budget",
                        "message_ar": f"البصمة الكربونية للتسميد {fertilizer_carbon:.0f} كجم CO₂e تتجاوز ميزانية المحصول ({crop_budget})",
                        "rule": "carbon_budget_exceeded",
                    }
                )
                suggestions.append(
                    {
                        "field": "N_kg_ha",
                        "value": max(0, (crop_budget - season_carbon) / 8),
                        "text": "Reduce synthetic N or use organic alternatives",
                        "text_ar": "قلل النيتروجين الصناعي أو استخدم بدائل عضوية",
                    }
                )

        return {
            "tier": "environmental",
            "passed": passed,
            "findings": findings,
            "suggestions": suggestions,
        }
