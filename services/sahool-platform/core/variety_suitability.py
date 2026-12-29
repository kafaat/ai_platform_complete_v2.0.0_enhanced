"""
sahool_core.variety_suitability
===============================
محرّك ملاءمة زراعيّة على مستوى الصنف (variety-aware agronomic suitability).

محرّك نقيّ (pure): المدخل/المخرج الوحيد عبر ``core.crop_cards.loader``.
لا يكتب شيئاً في البطاقات ولا يرفع استثناءات على البيانات الناقصة —
بل يتدهور بصدق (degrade honestly) ويُرجع None/فراغاً عند الجهل.

تنبيه حياديّة الموقع: دالّة ``salinity_suitability`` حسابُ دعمِ قرارٍ لكلّ
حقلٍ (مدخل قياس ECe ميدانيّ) — ليست بيانات تُخزَّن في البطاقة المحايدة
للموقع. تبقى في هذا المحرّك ولا تُكتب أبداً إلى البطاقات.
"""

from __future__ import annotations

import datetime
from datetime import date, timedelta
from itertools import product
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from core.crop_cards.loader import load_crop_card, load_variety_card
from core.engines.fao56 import kc_for_age
from core.irrigation_water_analysis import classify_ec, classify_infiltration, classify_sar
from core.season_phenology import crop_kc_profile
from shared.agronomy.crop_salinity import (
    MeasurementMethod,
    Quantity,
    YieldDeclineCurve,
    crop_card_source,
    expected_relative_yield_maas_hoffman,
    records_from_crop_card,
    yield_loss_pct,
)
from shared.agronomy.numeric_validation import (
    MIN_APPLICATION_EFFICIENCY,
    FiniteNumber,
    finite_number,
    validate_finite_result,
)
from shared.agronomy.suitability import soil_ece

# عتبات تصنيف الملاءمة الملحيّة (موثّقة هنا، لا تُخزَّن في البطاقة):
#   - القياس عند/تحت العتبة            ⇒ "suitable"   (0% فقدان)
#   - فوق العتبة وفقدان متوقَّع ≤ 25%   ⇒ "marginal"
#   - فوق العتبة وفقدان متوقَّع  > 25%   ⇒ "unsuitable"
_MARGINAL_MAX_LOSS_PCT = 25.0


def _variety_curve(variety: dict) -> YieldDeclineCurve | None:
    """A parent curve plus an unverified modifier cannot establish a cultivar response."""
    salinity = variety.get("salinity")
    if not isinstance(salinity, dict) or not str(salinity.get("source") or "").strip():
        return None
    variety_id = variety["variety_id"]
    source = crop_card_source(
        {"crop_id": variety_id, "salinity": salinity},
        f"services/sahool-platform/core/crop_cards/varieties/{variety_id}.yaml",
    )
    try:
        return YieldDeclineCurve(
            variety_id,
            finite_number(salinity.get("threshold_ece_ds_m"), "threshold"),
            finite_number(salinity.get("slope_pct_per_ds_m"), "slope"),
            Quantity.SOIL_ECE,
            MeasurementMethod.SATURATION_EXTRACT_25C,
            source,
        )
    except ValueError:
        return None


def variety_salinity_threshold(variety_id: str) -> float | None:
    """Only return the threshold of a documented, cultivar-specific curve."""
    curve = _variety_curve(load_variety_card(variety_id) or {})
    return curve.threshold_ds_m if curve else None


def _reference(reading, curve: YieldDeclineCurve) -> dict:
    loss = yield_loss_pct(reading, curve)
    return {
        "source_id": curve.source.source_id,
        "reference": curve.source.reference,
        "salinity_meaning": curve.meaning.value,
        "threshold_ece_ds_m": curve.threshold_ds_m,
        "slope_pct_per_ds_m": curve.slope_pct_per_ds_m,
        "measured_ece_ds_m": reading.value_ds_m,
        "class": "suitable"
        if loss == 0
        else "marginal"
        if loss <= _MARGINAL_MAX_LOSS_PCT
        else "unsuitable",
        "expected_yield_loss_pct": round(loss, 2),
    }


def salinity_suitability(variety_id: str, measured_ece_ds_m: float) -> dict:
    """Keep the parent yield reference distinct from evidence for this variety."""
    variety = load_variety_card(variety_id)
    try:
        reading = soil_ece(measured_ece_ds_m)
    except ValueError:
        reading = None
    result = {
        "variety_id": variety_id,
        "decision": "HOLD",
        "display_only": True,
        "ec_quantity": Quantity.SOIL_ECE.value,
        "threshold_ece_ds_m": None,
        "measured_ece_ds_m": reading.value_ds_m if reading else None,
        "class": None,
        "expected_yield_loss_pct": None,
        "parent_reference": None,
        "note_ar": "بيانات غير كافية",
    }
    if not variety or not reading or variety.get("variety_id") != variety_id:
        return result

    parent = variety.get("parent_crop_id")
    crop = load_crop_card(parent) if parent else None
    if not crop or crop.get("crop_id") != parent:
        return result
    for curve in records_from_crop_card(
        crop, f"services/sahool-platform/core/crop_cards/{parent}.yaml"
    ):
        if isinstance(curve, YieldDeclineCurve):
            result["parent_reference"] = {"crop": parent, **_reference(reading, curve)}
            result["note_ar"] = "تقييم الصنف معلّق. منحنى الملوحة مرجع للمحصول الأمّ وحده."
            break

    curve = _variety_curve(variety)
    if curve:
        result.update(_reference(reading, curve))
        result["decision"] = "PROVISIONAL"
        result["note_ar"] = "تقدير مرجعي لأثر الملوحة وحدها وفق بطاقة الصنف."
    return result


def expected_harvest(variety_id: str, sowing_date: datetime.date) -> dict:
    """يقدّر تواريخ التزهير/الحصاد من phenology للصنف وتاريخ الزراعة.

    يعتمد phenology.days_to_maturity و days_to_50pct_flowering (تواريخ ISO).
    الحقول None عندما يفتقر الصنف إلى phenology المعنيّة (صدق عند الجهل).
    """
    variety = load_variety_card(variety_id)
    phenology = variety.get("phenology", {}) if variety else {}

    days_to_maturity = phenology.get("days_to_maturity")
    days_to_flowering = phenology.get("days_to_50pct_flowering")

    expected_harvest_date = None
    if days_to_maturity is not None:
        expected_harvest_date = (
            sowing_date + datetime.timedelta(days=int(days_to_maturity))
        ).isoformat()

    expected_flowering_date = None
    if days_to_flowering is not None:
        expected_flowering_date = (
            sowing_date + datetime.timedelta(days=int(days_to_flowering))
        ).isoformat()

    return {
        "variety_id": variety_id,
        "sowing_date": sowing_date.isoformat(),
        "days_to_maturity": days_to_maturity,
        "expected_harvest_date": expected_harvest_date,
        "days_to_50pct_flowering": days_to_flowering,
        "expected_flowering_date": expected_flowering_date,
    }


def variety_disease_watch(variety_id: str) -> dict:
    """يُرجع تحمّلات الأمراض المُصرَّح بها للصنف فقط (لا اختلاق).

    إن كانت disease_resistance_ar فارغة ⇒ resistant_ar [] مع ملاحظة أنّ الدليل
    لا يُصرّح بتحمّل محدّد (يُنصح بمسحٍ ميدانيّ واسع — scout broadly).
    لا تُخترَع أمراض لم تذكرها البطاقة.
    """
    variety = load_variety_card(variety_id)
    if variety is None:
        return {
            "variety_id": variety_id,
            "resistant_ar": [],
            "note_ar": "الصنف غير معروف — لا توجد بطاقة لاستخلاص تحمّلاته",
        }

    resistances = variety.get("variety_traits", {}).get("disease_resistance_ar") or []
    resistant_ar = list(resistances)
    if resistant_ar:
        note = "تحمّلات مُصرَّح بها في الدليل — تبقى المتابعة الميدانيّة مطلوبة"
    else:
        note = "الدليل لا يُصرّح بتحمّل مرضيّ محدّد لهذا الصنف — يُنصح بمسحٍ ميدانيّ واسع"

    return {
        "variety_id": variety_id,
        "resistant_ar": resistant_ar,
        "note_ar": note,
    }


# ── Planting scenarios («ماذا أزرع؟») ─────────────────────────────────────────────
# Read-only, user-supplied planting scenarios. No field writes or authority.
#
# The card identifies a crop, never a calibrated local cultivar. A day is the
# next farm-local calendar day from start_date, including days with no delivery.
# All volumes are for the field, all concentrations carry their own units.

Amount = Annotated[FiniteNumber, Field(ge=0)]
Hours = Annotated[FiniteNumber, Field(ge=0, le=24)]
Key = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[a-z0-9_]+$")]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PlantingDay(_Input):
    et0_mm: Amount
    effective_rain_mm: Amount
    pumping_hours: Hours | None = None


class Supply(_Input):
    flow_m3_h: Amount
    network_m3_h: Amount
    hours_per_day: Hours
    seasonal_m3: Amount
    efficiency: FiniteNumber = Field(ge=MIN_APPLICATION_EFFICIENCY, le=1)
    ecw_ds_m: Amount | None = None
    sar: Amount | None = None
    boron_mg_l: Amount | None = None
    chloride_mg_l: Amount | None = None


class Zone(_Input):
    zone_id: str = Field(min_length=1, max_length=64)
    polygon: list[tuple[FiniteNumber, FiniteNumber]] = Field(min_length=3, max_length=128)
    ph: FiniteNumber | None = Field(default=None, ge=0, le=14)
    ece_ds_m: Amount | None = None
    conflict: StrictBool = False


class OrchardYear(_Input):
    year: int = Field(strict=True, ge=1900, le=2300)
    chill_hours: Amount
    required_heat_met: StrictBool
    frost_at_bloom: StrictBool
    water_sufficient: StrictBool
    net_cash_flow: FiniteNumber


class Orchard(_Input):
    rootstock_compatible: StrictBool
    pollination_compatible: StrictBool
    required_chill_hours: Amount
    climate_source: str = Field(min_length=1, max_length=160)
    years: list[OrchardYear] = Field(min_length=2, max_length=100)
    establishment_cost: Amount
    discount_rate: FiniteNumber = Field(ge=0, le=1)


class PlantingCase(_Input):
    crop: Key
    variety_id: Key | None = None
    max_ecw_ds_m: Amount | None = None
    max_boron_mg_l: Amount | None = None
    max_chloride_mg_l: Amount | None = None
    risk_review: Literal["clear", "unknown", "conflict", "blocked"] = "unknown"
    sales_per_ha: Amount | None = None
    costs_per_ha: Amount | None = None  # excludes pumping
    orchard: Orchard | None = None
    seasonal_ky: Amount | None = None  # supplied scenario, never inferred from salinity


class PlantingScenario(_Input):
    source_ref: str = Field(min_length=1, max_length=160)
    start_date: date
    area_ha: FiniteNumber = Field(gt=0)
    initial_store_mm: Amount
    storage_mm: Amount
    root_zone_confirmed: StrictBool
    surface_ece_ds_m: Amount | None = None
    leaching_fraction: FiniteNumber = Field(ge=0, lt=1)
    drainage_verified: StrictBool | None = None
    supply: Supply | None = None
    energy_per_m3: Amount | None = None  # pumping cost per m³, in currency
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    goal: Literal["water", "profit", "return_per_m3", "npv"]
    mix_blocks: int | None = Field(default=None, strict=True, ge=2, le=12)
    cases: list[PlantingCase] = Field(min_length=1, max_length=32)
    days: list[PlantingDay] = Field(min_length=1, max_length=366)
    zones: list[Zone] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def consistent(self):
        if self.initial_store_mm > self.storage_mm or not 1900 <= self.start_date.year <= 2200:
            raise ValueError("invalid_storage_or_start_date")
        keys = {(case.crop, case.variety_id) for case in self.cases}
        if len(keys) != len(self.cases):
            raise ValueError("duplicate_planting_case")
        if self.mix_blocks and (self.goal != "profit" or len(self.cases) > 3 or self.zones):
            raise ValueError("mix_requires_profit_one_homogeneous_field_up_to_three_cases")
        if self.zones:
            try:
                from shapely.geometry import Polygon
            except ImportError as exc:
                raise ValueError("zone_validation_unavailable") from exc
            seen = {}
            for zone in self.zones:
                shape = Polygon(zone.polygon)
                if zone.zone_id in seen or not shape.is_valid or shape.area <= 0:
                    raise ValueError("invalid_planting_zone")
                if any(not shape.relate_pattern(other, "F********") for other in seen.values()):
                    raise ValueError("overlapping_planting_zones")
                seen[zone.zone_id] = shape
        return self


def daily_budget(etc, rain, capacity, area, efficiency, initial, storage, leaching, quota, start):
    """Daily bucket with no imaginary carry of unused pump time.

    Full-service demand and constrained ET use separate stores. No double
    counting of rain, initial usable soil water or the seasonal withdrawal cap.
    """
    day = date.fromisoformat(start)
    monthly = {}
    daily = []
    gross = peak = gap = delivered = actual_et = 0.0
    store = actual_store = initial
    feasible = area
    losses = efficiency * (1 - leaching)
    for demand, effective, available in zip(etc, rain, capacity, strict=True):
        use = min(demand, store + effective)
        store = min(storage, store + effective - use)
        per_ha = (demand - use) * 10 / losses
        required = per_ha * area
        if per_ha > 0:
            feasible = min(feasible, available / per_ha)
        daily.append(required)
        gross += required
        peak = max(peak, required)
        gap = max(gap, required - available)
        month = day.strftime("%Y-%m")
        monthly[month] = monthly.get(month, 0) + required
        draw = min(required, available, max(0, quota - delivered))
        delivered += draw
        actual = actual_store + effective + draw * losses / (10 * area)
        actual_et += min(demand, actual)
        actual_store = min(storage, max(0, actual - demand))
        day += timedelta(days=1)
    if gross:
        feasible = min(feasible, quota / gross * area)
    result = dict(
        daily_m3=daily,
        gross_m3=gross,
        monthly_m3=monthly,
        peak_m3=peak,
        peak_deficit_m3=gap,
        seasonal_deficit_m3=max(0, gross - quota),
        unserved_m3=max(0, gross - delivered),
        feasible_ha=feasible,
        etc_mm=sum(etc),
        actual_et_mm=actual_et,
    )
    validate_finite_result(result)
    return result


def _water(s, case, irrigated, hold, exclude):
    profile = crop_kc_profile(case.crop)
    complete = profile and len(s.days) >= profile.total_season_days
    if not complete:
        hold.append("complete_daily_series")
    days = s.days[: profile.total_season_days] if profile else []
    supply = s.supply
    if irrigated is None or (irrigated and not supply):
        hold.append("supply")
        return None
    if s.leaching_fraction and s.drainage_verified is not True:
        hold.append("drainage")
    if irrigated:
        flow = min(supply.flow_m3_h, supply.network_m3_h)
        capacity = [
            flow * (d.pumping_hours if d.pumping_hours is not None else supply.hours_per_day)
            for d in days
        ]
        quota, efficiency = supply.seasonal_m3, supply.efficiency
        for key in ("ecw_ds_m", "boron_mg_l", "chloride_mg_l"):
            value, maximum = getattr(supply, key), getattr(case, "max_" + key)
            if value is None or maximum is None:
                hold.append(key)
            elif value > maximum:
                exclude.append(key)
        if classify_ec(supply.ecw_ds_m)["class"] == "severe":
            hold.append("severe_ecw_review")
        if classify_sar(supply.sar)["class"] in {"high", "very_high"}:
            hold.append("sodicity_review")
        risk = classify_infiltration(supply.sar, supply.ecw_ds_m)["class"]
        if risk == "severe":
            exclude.append("infiltration")
        elif risk != "none":
            hold.append("infiltration_review")
    else:
        capacity, quota, efficiency, risk = [0.0] * len(days), 0.0, 1.0, None
    if not complete:
        return None
    series = [kc_for_age(profile, i) for i in range(1, len(days) + 1)]
    etc = [d.et0_mm * kc for d, (kc, _) in zip(days, series, strict=True)]
    out = daily_budget(
        etc,
        [d.effective_rain_mm for d in days],
        capacity,
        s.area_ha,
        efficiency,
        s.initial_store_mm,
        s.storage_mm,
        s.leaching_fraction,
        quota,
        s.start_date.isoformat(),
    )
    out["infiltration_fao29"] = risk
    out["etc_by_stage_mm"] = stages = {}
    for value, (_, stage) in zip(etc, series, strict=True):
        stages[stage.value] = stages.get(stage.value, 0.0) + value
    if out["peak_deficit_m3"] > 1e-8:
        exclude.append("peak_water")
    if out["seasonal_deficit_m3"] > 1e-8:
        exclude.append("seasonal_water")
    if not out["etc_mm"]:
        hold.append("zero_season_et")
    elif case.seasonal_ky is not None:
        ratio = min(1.0, out["actual_et_mm"] / out["etc_mm"])
        out["relative_yield_water_only_pct"] = 100 * max(0, 1 - case.seasonal_ky * (1 - ratio))
    return out


def _soil(card, ph, ece):
    limits = card.get("governing", {})
    lower = limits.get("ph", {}).get("min")
    upper = limits.get("ph", {}).get("max")
    maximum = limits.get("ece_ds_m", {}).get("max")
    if ph is not None and (
        (lower is not None and ph < lower) or (upper is not None and ph > upper)
    ):
        return "EXCLUDED", "حموضة خارج نطاق البطاقة"
    if ece is not None and maximum is not None and ece > maximum:
        return "EXCLUDED", "تجاوز الحد الحاكم لملوحة الجذور"
    if None in (ph, ece, lower, upper, maximum):
        return "UNKNOWN", "قياس أو حد زراعي غير متاح"
    return "CONDITIONAL", "ضمن حدود الحموضة والملوحة فقط"


def _orchard(s, case, card, hold, exclude, conflicts):
    orchard = case.orchard
    if not orchard:
        hold.append("orchard_evidence")
        return None
    if not orchard.pollination_compatible or not orchard.rootstock_compatible:
        exclude.append("rootstock_or_pollination")
    if not s.currency:
        hold.append("currency")
    npv = -orchard.establishment_cost
    payback = None
    risks = []
    for i, year in enumerate(orchard.years):
        if year.year != s.start_date.year + i:
            conflicts.append("orchard_year_sequence")
        if (
            year.chill_hours < orchard.required_chill_hours
            or not year.required_heat_met
            or year.frost_at_bloom
            or not year.water_sufficient
        ):
            risks.append(year.year)
        npv += year.net_cash_flow / (1 + orchard.discount_rate) ** (i + 1)
        # Paid back only if the balance never turns negative again.
        payback = (payback or i + 1) if npv >= 0 else None
    if risks:
        hold.append("future_climate_or_water_risk")
    if orchard.required_chill_hours < (card.get("thermal", {}).get("chilling_hours_required") or 0):
        conflicts.append("chill_requirement")
    return dict(
        npv=npv,
        discounted_payback_years=payback,
        risk_years=risks,
        climate_source=orchard.climate_source,
    )


def _evaluate(s, case, conditions, calendar, temp_range):
    hold, exclude, conflicts = [], [], []
    card = load_crop_card(case.crop)
    if not card or card.get("crop_id") != case.crop:
        raise ValueError("unknown_crop_card")
    if not temp_range or conditions.temp_mean_c is None:
        hold.append("temperature")
    elif not temp_range[0] <= conditions.temp_mean_c <= temp_range[1]:
        hold.append("temperature_range")
    if card.get("governing", {}).get("drainage", {}).get("needs") == "good":
        if s.drainage_verified is False:
            exclude.append("drainage")
        elif s.drainage_verified is not True:
            hold.append("verified_drainage")
    variety = load_variety_card(case.variety_id) if case.variety_id else None
    if not variety:
        hold.append("variety")
    elif variety["parent_crop_id"] != case.crop:
        conflicts.append("variety_parent")
    if case.risk_review != "clear":
        {"unknown": hold, "blocked": exclude, "conflict": conflicts}[case.risk_review].append(
            "stage_risk"
        )
    status, reason = _soil(
        card, conditions.ph, conditions.ec_dsm if s.root_zone_confirmed else None
    )
    if status == "UNKNOWN":
        hold.append("root_zone_measurements")
    elif status == "EXCLUDED":
        exclude.append("governing_soil")
    zones = []
    for zone in s.zones:
        zstate, label = (
            ("CONFLICT", "قياسات متعارضة") if zone.conflict else _soil(card, zone.ph, zone.ece_ds_m)
        )
        zones.append(
            dict(zone_id=zone.zone_id, polygon=zone.polygon, status=zstate, reason_ar=label)
        )
        if zstate != "CONDITIONAL":
            {"UNKNOWN": hold, "EXCLUDED": exclude, "CONFLICT": conflicts}[zstate].append(
                "zone:" + zone.zone_id
            )
    salinity = card.get("salinity") or {}
    germ = salinity.get("germination_ece_max")
    perennial = card.get("life_form") == "perennial"
    orchard = None
    if perennial:
        if case.crop == "alfalfa":
            hold.append("multi_cut_season")
        else:
            orchard = _orchard(s, case, card, hold, exclude, conflicts)
    else:
        if case.orchard:
            conflicts.append("annual_with_orchard")
        if germ is None or s.surface_ece_ds_m is None:
            hold.append("germination_limit_or_surface")
        elif s.surface_ece_ds_m > germ:
            exclude.append("germination")
        if calendar.get("status") not in {"acceptable", "optimal"}:
            hold.append("planting_window")
    curve = next(
        (
            r
            for r in records_from_crop_card(card, f"core/crop_cards/{case.crop}.yaml")
            if isinstance(r, YieldDeclineCurve)
        ),
        None,
    )
    reference = (
        expected_relative_yield_maas_hoffman(soil_ece(conditions.ec_dsm), curve)
        if curve and s.root_zone_confirmed
        else None
    )
    if reference is None:
        hold.append("yield_curve")
    elif not reference:
        exclude.append("salinity_zero_reference")
    water = _water(s, case, conditions.irrigated, hold, exclude)
    economics = None
    if (
        water
        # The verdict just given, not a second tolerance over the summed daily gaps.
        and not {"peak_water", "seasonal_water"} & set(exclude)
        and s.currency
        and None not in (case.sales_per_ha, case.costs_per_ha)
        and (not conditions.irrigated or s.energy_per_m3 is not None)
    ):
        volume = water["gross_m3"]
        pumping = (s.energy_per_m3 or 0) * volume
        margin = s.area_ha * (case.sales_per_ha - case.costs_per_ha) - pumping
        economics = dict(
            margin=margin,
            pumping_cost=pumping,
            return_per_m3=margin / volume if volume else None,
            currency=s.currency,
        )
    if s.goal in {"profit", "return_per_m3"} and (
        not s.currency
        or case.sales_per_ha is None
        or case.costs_per_ha is None
        or (conditions.irrigated and s.energy_per_m3 is None)
        or (s.goal == "return_per_m3" and (not economics or economics["return_per_m3"] is None))
    ):
        hold.append("comparable_economics")
    if s.goal == "npv" and not orchard:
        hold.append("orchard_cash_flow")
    if perennial and s.goal in {"profit", "return_per_m3"}:
        hold.append("compare_orchard_npv_separately")
    return dict(
        crop=case.crop,
        variety_id=case.variety_id,
        name_ar=card["name_ar"],
        status="CONFLICT"
        if conflicts
        else "EXCLUDED"
        if exclude
        else "UNKNOWN"
        if hold
        else "CONDITIONAL",
        missing=hold,
        limits=exclude,
        conflicts=conflicts,
        soil_reason_ar=reason,
        germination_max_ds_m=germ,
        relative_yield_salinity_only_pct=reference,
        yield_onset_ds_m=salinity.get("threshold_ece_ds_m"),
        slope_pct_per_ds_m=salinity.get("slope_pct_per_ds_m"),
        governing_max_ds_m=card.get("governing", {}).get("ece_ds_m", {}).get("max"),
        water=water,
        economics=economics,
        orchard=orchard,
        zones=zones,
        calendar=calendar,
        card_source=salinity.get("source"),
    )


def _profit_mix(s, rows):
    """Bounded exhaustive search over equal area blocks, including idle land.

    May reduce planted area to cure a volume or rate shortfall. No other
    exclusion, uncertainty, orchard or mixed spatial zone may be bypassed.
    Daily water is pooled only across crops on that same calendar day.
    """
    blocks = s.mix_blocks
    pump = s.supply
    if not pump or s.energy_per_m3 is None:
        raise ValueError("mix_requires_declared_irrigation_and_pumping_cost")
    rates = [
        min(pump.flow_m3_h, pump.network_m3_h)
        * (d.pumping_hours if d.pumping_hours is not None else pump.hours_per_day)
        for d in s.days
    ]
    candidates = []
    for i, row in enumerate(rows):
        if (
            row["water"]
            and not row["missing"]
            and not row["conflicts"]
            and not (set(row["limits"]) - {"peak_water", "seasonal_water"})
        ):
            candidates.append(i)
    if not candidates:
        return None
    best, split, volume = 0.0, [0] * len(rows), 0.0
    for counts in product(range(blocks + 1), repeat=len(candidates)):
        if sum(counts) > blocks:
            continue
        parts = [(i, n / blocks) for i, n in zip(candidates, counts, strict=True) if n]
        demand = sum(frac * rows[i]["water"]["gross_m3"] for i, frac in parts)
        if demand - pump.seasonal_m3 > 1e-8:
            continue
        margin = (
            sum(
                frac * s.area_ha * (s.cases[i].sales_per_ha - s.cases[i].costs_per_ha)
                for i, frac in parts
            )
            - demand * s.energy_per_m3
        )
        if margin <= best:
            continue
        daily = [0.0] * len(rates)
        for i, frac in parts:
            for day, need in enumerate(rows[i]["water"]["daily_m3"]):
                daily[day] += frac * need
        if any(need - cap > 1e-8 for need, cap in zip(daily, rates, strict=True)):
            continue
        best, volume = margin, demand
        split = [0] * len(rows)
        for i, frac in parts:
            split[i] = frac * s.area_ha
    return dict(
        case_ha=split,
        unplanted_ha=max(0, s.area_ha - sum(split)),
        gross_m3=volume,
        margin=best,
        currency=s.currency,
        blocks=blocks,
        method="equal_area_enumeration",
    )


def compare_planting(s, conditions, calendars, temperature_ranges):
    """Only rank comparable, complete scenarios; no field approval is issued here."""
    if conditions.irrigated is False and s.supply:
        raise ValueError("rainfed_with_supply")
    if conditions.season_rain_mm is not None:
        raise ValueError("use_daily_effective_rain_in_scenario")
    rows = [
        _evaluate(s, case, conditions, calendars[case.crop], temperature_ranges.get(case.crop))
        for case in s.cases
    ]

    def objective(i):
        row = rows[i]
        if s.goal == "water":
            return row["water"]["gross_m3"]
        if s.goal == "npv":
            return -row["orchard"]["npv"]
        return -row["economics"]["margin" if s.goal == "profit" else "return_per_m3"]

    eligible = [i for i, row in enumerate(rows) if row["status"] == "CONDITIONAL"]
    if (
        s.goal == "npv"
        and len(
            {(len(s.cases[i].orchard.years), s.cases[i].orchard.discount_rate) for i in eligible}
        )
        > 1
    ):
        raise ValueError("incomparable_npv_horizons_or_rates")
    mix = _profit_mix(s, rows) if s.mix_blocks else None
    for row in rows:
        if row["water"]:
            row["water"].pop("daily_m3")
    result = dict(
        display_only=True,
        decision="HOLD",
        ranked=[],
        comparison=rows,
        mix=mix,
        comparison_order=sorted(eligible, key=objective),
        zones=rows[0]["zones"] if len(rows) == 1 else [],
        scenario_only=True,
        calibrated=False,
        source_ref=s.source_ref,
        goal=s.goal,
        note_ar="محاكاة بمدخلات يدوية. العائد يفترض المبيعات المدخلة. لا تُجمع استجابتا الماء والملوحة. يلزم تحقق محلي قبل الزراعة.",
    )
    validate_finite_result(result)
    return result
