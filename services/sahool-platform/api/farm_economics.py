"""
api/farm_economics.py — دراسة الجدوى الاقتصاديّة للمحصول

جانب جديد جوهري: المنصّة تقرّر "ماذا يُزرع" (الملاءمة) و"كيف" (الإدارة)، لكن
لا تجيب السؤال الأهمّ للمزارع: **هل سأربح؟** دليل "كيف تكون مزارعاً ناجحاً"
(Wikifarmer) يصرّ أنّ تقدير الجدوى أهمّ قرار، وأنّ إهماله "كارثة اقتصاديّة".

المعادلة (من المقال):
  الإيراد المتوقّع = المساحة (هكتار) × متوسّط الغلّة (طن/هكتار) × سعر السوق (/طن)
  صافي الربح = الإيراد − إجمالي التكاليف
  هامش الربح % = (صافي الربح / الإيراد) × 100

⚠ تقدير إرشادي بمدخلات المزارع المحلّيّة. الأسعار والغلّات تتغيّر — استشر
السوق المحلّي والمزارعين الناجحين والجمعيّات الزراعيّة. توجّه لا يفرض.
مبدأ صريح من المقال: لا تبدأ زراعةً دون معرفة **من سيشتري** و**بأيّ سعر**.
السياق اليمني: ضعف البنية التسويقيّة تحدٍّ — تقدير الجدوى يحمي من خسارة موسم.
"""

from __future__ import annotations

import math

from core.engines.water_cost import WaterCostInputs, seasonal_water_cost

from api.feasibility_models import (
    EarthworksCostScenario,
    FertilizerCostScenario,
    QuantityItem,
    WaterCostScenario,
    canonical_digest,
    price_quantity_items,
    resolve_budget,
)
from api.nutrient_4r import evaluate_fertilizer_scenario

# بنود التكلفة القياسيّة (من المقال) — للإرشاد عند بناء التقدير
_COST_CATEGORIES = [
    {"key": "land_prep", "name_ar": "إعداد التربة (حرث/تسوية/تسميد أساسي)"},
    {"key": "seeds", "name_ar": "البذور/الشتلات"},
    {"key": "irrigation", "name_ar": "الريّ (نظام + ماء + طاقة)"},
    {"key": "fertilizer", "name_ar": "الأسمدة والسماد العضوي"},
    {"key": "protection", "name_ar": "حماية المحصول (مبيدات/شِباك)"},
    {"key": "labor", "name_ar": "العمالة (خاصّةً الحصاد)"},
    {"key": "machinery", "name_ar": "الآلات (بذر/حصاد/إيجار)"},
    {"key": "storage", "name_ar": "التخزين"},
    {"key": "transport", "name_ar": "النقل للسوق"},
    {"key": "insurance", "name_ar": "تأمين المحصول"},
    {"key": "consulting", "name_ar": "استشارات فنّيّة"},
]


def cost_categories() -> dict:
    """بنود التكلفة القياسيّة لبناء تقدير الجدوى."""
    return {
        "categories": _COST_CATEGORIES,
        "supports_well_pumping_scenario": True,
        "supports_fertilizer_cost_scenario": True,
        "supports_energy_lifecycle": True,
        # derived_from: annual water/energy from an hourly MPC schedule or booster plan;
        # quantity_items: design quantities (e.g. earthworks cut/fill) priced by unit rates.
        "supports_simulation_derived_quantities": True,
        "supports_quantity_item_boq": True,
        "note_ar": ("قدّر كلّ بند بأسعار منطقتك. ليست كلّها تنطبق على كلّ محصول — املأ ما يخصّ حالتك."),
    }


def feasibility(
    area_ha: float,
    yield_t_per_ha: float,
    price_per_t: float,
    costs: dict[str, float] | None = None,
    total_cost: float | None = None,
) -> dict:
    """يحسب جدوى المحصول: الإيراد المتوقّع وصافي الربح والهامش.

    مرّر تكاليف مفصّلة أو إجماليّاً. إذا مرّرت الاثنين، يجب أن يتطابق المجموع.
    """
    try:
        total = resolve_budget(costs, total_cost)
    except ValueError:
        return {"supported": False, "message_ar": "تحقّق من بنود التكلفة وتطابق الإجمالي."}
    if not (
        area_ha > 0
        and yield_t_per_ha >= 0
        and price_per_t >= 0
        and math.isfinite(area_ha * yield_t_per_ha * price_per_t)
    ):
        return {"supported": False, "message_ar": "أدخل مساحة وغلّة وسعراً صحيحة."}

    revenue = area_ha * yield_t_per_ha * price_per_t

    breakdown = {key: float(value) for key, value in costs.items()} if costs else None
    if total is None:
        # بلا تكاليف → إيراد فقط (غير مكتمل، نوضّح ذلك)
        return {
            "supported": True,
            "complete": False,
            "area_ha": area_ha,
            "expected_yield_t": round(area_ha * yield_t_per_ha, 2),
            "expected_revenue": round(revenue, 2),
            "message_ar": (
                "حُسب الإيراد المتوقّع فقط. أضف التكاليف لمعرفة صافي الربح — "
                "الإيراد وحده لا يكفي للقرار."
            ),
        }

    net = revenue - total
    margin = (net / revenue * 100) if revenue > 0 else 0.0

    if not math.isfinite(margin):
        return {"supported": False, "message_ar": "هامش الربح خارج نطاق الحساب."}

    if net > 0 and margin >= 30:
        verdict_ar = "✓ مجدٍ بهامش جيّد — لكن تحقّق من واقعيّة الأسعار والغلّة."
    elif net > 0:
        verdict_ar = "مجدٍ بهامش محدود — الهامش الضيّق يخاطر بأيّ تقلّب في السعر/التكلفة."
    elif net == 0:
        verdict_ar = "⚠ نقطة تعادل — لا ربح ولا خسارة؛ أيّ خطأ يقلب النتيجة لخسارة."
    else:
        verdict_ar = "✗ خسارة متوقّعة — راجع التكاليف أو الغلّة أو السعر أو غيّر المحصول."

    return {
        "supported": True,
        "complete": True,
        "area_ha": area_ha,
        "expected_yield_t": round(area_ha * yield_t_per_ha, 2),
        "expected_revenue": round(revenue, 2),
        "total_cost": round(total, 2),
        "cost_breakdown": breakdown,
        "net_profit": round(net, 2),
        "profit_margin_pct": round(margin, 1),
        "verdict_ar": verdict_ar,
        "principle_ar": (
            "اخترْ أدنى غلّة متوقّعة لا المتوسّط (المبتدئ نادراً يبلغ المتوسّط). "
            "وأهمّ من الربح الورقي: من سيشتري وبأيّ سعر فعليّاً؟"
        ),
        "market_check_ar": (
            "قبل الزراعة: حدّد المشتري، عدد المشترين المحتملين، سعرهم الفعلي، "
            "ووقت شرائهم. لا تزرع دون طلب مؤكّد."
        ),
        "yemen_note_ar": (
            "ضعف البنية التسويقيّة في اليمن تحدٍّ — الجمعيّات الزراعيّة قد تساعد "
            "في التسويق الجماعي. تقدير الجدوى يحمي من خسارة موسم كامل."
        ),
        "disclaimer_ar": (
            "تقدير إرشادي بمدخلاتك. الأسعار والغلّات تتغيّر — استشر السوق "
            "المحلّي والمزارعين الناجحين. توجّه لا يفرض."
        ),
    }


def break_even_price(area_ha: float, yield_t_per_ha: float, total_cost: float) -> dict:
    """سعر التعادل: أدنى سعر/طن يغطّي التكاليف (لا ربح لا خسارة)."""
    total_yield = area_ha * yield_t_per_ha
    if not (
        area_ha > 0
        and yield_t_per_ha > 0
        and 0 < total_yield < math.inf
        and total_cost >= 0
        and math.isfinite(total_cost / total_yield)
    ):
        return {"supported": False, "message_ar": "تحقق من المساحة والغلّة والتكلفة."}
    bep = total_cost / total_yield
    return {
        "supported": True,
        "total_yield_t": round(total_yield, 2),
        "break_even_price_per_t": round(bep, 2),
        "advice_ar": (
            f"سعر التعادل ~{round(bep, 2)} للطن. إن كان سعر السوق أعلى منه تربح، "
            "وإن كان أقلّ تخسر. قارنه بالسعر الفعلي قبل الزراعة."
        ),
        "disclaimer_ar": "تقدير إرشادي — السعر الفعلي من السوق المحلّي.",
    }


def estimate_pumping_cost(scenario: WaterCostScenario, area_ha: float) -> dict:
    """Expose a separate USD seasonal estimate, never book or silently mix currencies."""
    inputs = scenario.model_dump(
        exclude={"input_basis", "source_ref", "pumped_m3_per_ha"}, exclude_none=True
    )
    result = seasonal_water_cost(WaterCostInputs(**inputs), scenario.pumped_m3_per_ha, area_ha)
    envelope = {
        "status": "not_evaluated" if "error" in result else "estimated",
        "currency": "USD",
        "input_basis": scenario.input_basis,
        "source_ref": scenario.source_ref,
        "inputs": scenario.model_dump(exclude_none=True),
        "included_in_feasibility": False,
        "scope": "well_pumping_only",
        "limitations": [
            "depth_proxy_not_measured_total_dynamic_head",
            "not_hourly_energy_or_pump_curve_simulation",
            "excludes_reservoir_booster_and_distribution_cost",
            "not_verified_or_booked; no currency conversion",
        ],
    }
    if "error" in result:
        return {**envelope, "reason": result["error"]}
    return {**envelope, "estimate": result}


def estimate_fertilizer_cost(scenario: FertilizerCostScenario, area_ha: float) -> dict:
    """Consume the existing 4R planning engine's product rate in a separate seasonal quote.

    Area and prices are caller-supplied. Do not add to legacy crop profit or energy
    lifecycle cash flows: their currency, coverage and existing fertilizer costs may differ.
    """
    if not math.isfinite(area_ha) or area_ha <= 0:
        raise ValueError("fertilizer costing requires a positive finite area")
    # Use the same explicit planning inputs and regional resolver as the 4R endpoint.
    # Omitting an absent district preserves the legacy input and digest contract.
    inputs = scenario.model_dump(mode="json", exclude_none=True)
    estimate, calibration = evaluate_fertilizer_scenario(inputs["planning"])
    product_kg = estimate["product_kg_ha"] * area_ha
    cost = product_kg * scenario.unit_price_per_kg
    if not math.isfinite(product_kg) or not math.isfinite(cost):
        raise ValueError("fertilizer quantity or quoted cost is not finite")
    source = {"area_ha": area_ha, **inputs}
    digest_basis = (
        source if calibration is None else {"inputs": source, "district_calibration": calibration}
    )
    result = {
        "status": "estimated",
        "scope": "one_commercial_fertilizer_product",
        "quantity_basis": "rounded_4r_product_kg_ha_times_caller_area",
        "inputs": source,
        "source_digest": canonical_digest(digest_basis),
        "source_ref_verified": False,
        "quote_verified": False,
        "lab_supported": False,
        "local_compliance_evaluated": False,
        "execution_authorized": False,
        "included_in_feasibility": False,
        "included_in_lifecycle": False,
        "currency": scenario.currency,
        "estimate": estimate,
        "product_kg": product_kg,
        "quoted_cost": cost,
    }
    if calibration is not None:
        result["district_calibration"] = calibration
        result["source_digest_scope"] = "inputs_and_district_calibration"
    return result


def estimate_earthworks_cost(scenario: EarthworksCostScenario) -> dict:
    """Connect RTK intake -> earthworks -> existing BOQ pricing, without booking costs.

    Inputs are explicit caller data, not a read of a stored field or a local standard.
    Resource caps bound the synchronous, pure-Python design computation.
    """
    import hashlib

    from api.earthworks import (
        QUANTITY_UNIT,
        FieldBoundary,
        TargetPlane,
        compute_earthworks_from_rtk,
    )
    from shared.precision_agriculture.rtk_survey import import_survey_file

    if len(scenario.survey_csv.splitlines()) > 5002:
        raise ValueError("survey exceeds quote row limit")
    if len(scenario.outer) + sum(map(len, scenario.holes)) > 512:
        raise ValueError("boundary exceeds quote vertex limit")
    boundary = FieldBoundary(scenario.outer, scenario.boundary_crs, scenario.holes)
    plane = TargetPlane(**scenario.plane.model_dump())
    xs, ys = zip(*boundary.outer, strict=True)
    extent = (min(xs), min(ys), max(xs), max(ys))
    # Conservative bound including grid alignment cells. The engine's own grid
    # and lattice limits remain in force; this is a smaller HTTP work limit.
    cols = math.ceil((extent[2] - extent[0]) / scenario.cell_size_m) + 2
    rows = math.ceil((extent[3] - extent[1]) / scenario.cell_size_m) + 2
    cells = rows * cols
    if cells > 10_000:
        raise ValueError("design exceeds quote grid limit")
    survey = import_survey_file(scenario.survey_csv, "csv")
    if not survey.ok:
        raise ValueError("survey intake refused")
    if cells * len(survey.accepted) > 5_000_000:
        raise ValueError("design exceeds quote interpolation work limit")
    result = compute_earthworks_from_rtk(
        survey,
        boundary,
        plane,
        cell_size_m=scenario.cell_size_m,
        search_radius_m=scenario.search_radius_m,
        extent=extent,
        min_points_per_cell=scenario.min_points_per_cell,
        exclude_flagged_outliers=scenario.exclude_flagged_outliers,
        on_grade_tolerance_m=scenario.on_grade_tolerance_m,
    )
    # Keep raw survey coordinates out of the response, but bind the exact CSV and
    # the explicit design/rate assumptions to the quote digest.
    inputs = scenario.model_dump(mode="json", exclude={"survey_csv"})
    inputs["survey_csv_sha256"] = hashlib.sha256(scenario.survey_csv.encode()).hexdigest()
    envelope = {
        "scope": "caller_design_estimate_only",
        "currency": scenario.currency,
        "input_basis": scenario.input_basis,
        "survey_ref": scenario.survey_ref,
        "quote_digest": canonical_digest(
            {"inputs": inputs, "design_digest": result["source_digest"]}
        ),
        "design": result,
        "field_owner_verified": False,
        "quote_verified": False,
        "survey_accuracy_verified": False,
        "local_compliance_evaluated": False,
        "execution_authorized": False,
        "included_in_feasibility": False,
        "included_in_lifecycle": False,
    }
    if result["status"] != "complete":
        return {**envelope, "status": "not_evaluated", "reason": "incomplete_survey_coverage"}
    items = [QuantityItem.model_validate(item) for item in result["costing_quantity_items"]]
    # A cut-only or fill-only design is computed here, not known by the caller in advance.
    # Only a rate for work the engine itself reported as zero volume is set aside, and the
    # quote names it. The whole card is still validated first: a duplicate code or a rate
    # not per m3 fails closed even when its quantity is zero (price_quantity_items checks
    # the remaining, priced rates).
    codes = [rate.item_code for rate in scenario.unit_rates]
    duplicated = sorted({code for code in codes if codes.count(code) > 1})
    if duplicated:
        raise ValueError(f"unit_rates: duplicate rate for {duplicated[0]}")
    zero = set(result.get("quantities_omitted_zero") or ())
    for rate in scenario.unit_rates:
        if rate.item_code in zero and rate.unit != QUANTITY_UNIT:
            raise ValueError(
                f"unit_rates: {rate.item_code} is earthworks work in {QUANTITY_UNIT!r} but its "
                f"rate is per {rate.unit!r}; no unit conversion is assumed"
            )
    unused = sorted(set(codes) & zero)
    rates = [rate for rate in scenario.unit_rates if rate.item_code not in zero]
    lines = price_quantity_items(items, rates, scope="scenario")
    return {
        **envelope,
        "status": "estimated",
        "boq_lines": lines,
        "quoted_cost": math.fsum(line["amount"] for line in lines),
        "rates_for_zero_quantities": unused,
    }
