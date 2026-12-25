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
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal
from uuid import UUID

from core.engines.water_cost import WaterCostInputs, seasonal_water_cost
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from api.equipment_models import InspectionMaintenanceReference, MaintenanceRequest
from api.feasibility_models import (
    MPC_SOURCE,
    NETWORK_PLAN_SOURCE,
    DesignSpecification,
    EarthworksCostScenario,
    EarthworksSurvey,
    FertilizerCostScenario,
    LevellingDesign,
    LifecycleScenario,
    QuantityItem,
    WaterCostScenario,
    _network_plan_field_id,
    canonical_digest,
    price_quantity_items,
    validate_budget,
)
from api.nutrient_4r import evaluate_fertilizer_scenario
from api.unified_decision import unified_decision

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
        total = validate_budget(area_ha, yield_t_per_ha, price_per_t, costs, total_cost)
    except ValueError:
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


def _earthworks_inputs(scenario: EarthworksSurvey, boundary):
    """Apply the same HTTP work limits to both uses of the RTK engine."""
    import csv

    from api.earthworks import TargetPlane
    from shared.precision_agriculture.rtk_survey import import_survey_file

    if len(scenario.survey_csv.splitlines()) > 5002:
        raise ValueError("survey exceeds quote row limit")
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
    try:
        survey = import_survey_file(scenario.survey_csv, "csv")
    except csv.Error as exc:
        raise ValueError("malformed survey") from exc
    if not survey.ok:
        raise ValueError("survey intake refused")
    if cells * len(survey.accepted) > 5_000_000:
        raise ValueError("design exceeds quote interpolation work limit")
    return survey, plane, extent


def design_field_levelling(
    scenario: LevellingDesign, *, tenant_id: str, geometry_version: int, polygon: dict
) -> dict:
    """Preview a caller's survey against a server-resolved, projected field polygon."""
    import hashlib

    from api.earthworks import FieldBoundary, compute_earthworks_from_rtk

    rings = polygon.get("coordinates")
    if (
        polygon.get("type") != "Polygon"
        or not rings
        or len(rings) > 17
        or sum(map(len, rings)) > 512
    ):
        raise ValueError("a bounded field polygon is required")
    boundary = FieldBoundary(rings[0], scenario.plane.crs, rings[1:])
    survey, plane, extent = _earthworks_inputs(scenario, boundary)
    # A rejected fix or a nearby survey must not silently become field evidence.
    if survey.rejected or any(
        not boundary.covers_mark(p.x, p.y, p.horizontal_accuracy_m) for p in survey.accepted
    ):
        raise ValueError("survey contains invalid or off-field points")
    design = compute_earthworks_from_rtk(
        survey,
        boundary,
        plane,
        extent=extent,
        cell_size_m=scenario.cell_size_m,
        search_radius_m=scenario.search_radius_m,
        min_points_per_cell=scenario.min_points_per_cell,
        exclude_flagged_outliers=scenario.exclude_flagged_outliers,
        on_grade_tolerance_m=scenario.on_grade_tolerance_m,
        swell_pct=scenario.swell_pct,
        shrink_pct=scenario.shrink_pct,
        topsoil_strip_depth_m=scenario.topsoil_strip_depth_m,
        topsoil_scope=scenario.topsoil_scope,
        section=scenario.section.model_dump() if scenario.section else None,
        report_point_distance=True,
    )
    if design["coverage"]["measured_area_m2"] <= 0:
        raise ValueError("the survey supports no cells in this field")
    inputs = scenario.model_dump(mode="json", exclude={"survey_csv", "expected_geometry_version"})
    inputs["survey_csv_sha256"] = hashlib.sha256(scenario.survey_csv.encode()).hexdigest()
    result = {
        "schema": "field_levelling.v1",
        "field_id": scenario.field_id,
        "geometry_version": geometry_version,
        "boundary_source": "fields.geometry",
        "survey_ref": scenario.survey_ref,
        "input_basis": scenario.input_basis,
        "plane": scenario.plane.model_dump(),
        "status": design["status"],
        "design": design,
        "review_only": True,
        "execution_authorized": False,
        "survey_accuracy_verified": False,
        "local_compliance_evaluated": False,
    }
    result["design_digest"] = canonical_digest(
        {"tenant": tenant_id, "inputs": inputs, "result": result}
    )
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
        compute_earthworks_from_rtk,
    )

    if len(scenario.outer) + sum(map(len, scenario.holes)) > 512:
        raise ValueError("boundary exceeds quote vertex limit")
    boundary = FieldBoundary(scenario.outer, scenario.boundary_crs, scenario.holes)
    survey, plane, extent = _earthworks_inputs(scenario, boundary)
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


# Offline, read-only reconstruction from owner exports. Never confers approval.
Id = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Number = Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=18, decimal_places=6)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Scope(Record):
    tenant: Id
    project: Id
    field: Id
    season: Id
    evaluation: Digest


class Event(Record):
    scope: Scope
    task: UUID
    revision: int = Field(strict=True, gt=0)
    at: AwareDatetime
    actor: Id
    evidence: Digest
    stage: Literal[
        "approved",
        "assigned",
        "failed",
        "corrected",
        "inspected",
        "accepted",
        "asset",
        "maintenance",
        "cost",
    ]


class Delivery(Record):
    scope: Scope
    item: Id
    unit: Id
    inspection_reference: InspectionMaintenanceReference
    specification: Id  # Inspection plan ID, separate from the design document below.
    design_specification: DesignSpecification | None = None
    quantity_source_digest: Digest | None = None
    tolerance: Number
    measured: Number
    asset: Id
    invoice: Id
    actual_unit_price: Number
    currency: Id
    events: tuple[Event, ...] = Field(min_length=7, max_length=255)


def handover(scenario: LifecycleScenario, delivery: Delivery, current: Scope):
    """Check one BOQ line. Events are ordered, immutable owner references, not signatures."""
    scenario.require_caller_tenant(current.tenant)
    for option in scenario.options:
        if option.derived_from:
            for period in option.derived_from.periods:
                if period.source_kind == NETWORK_PLAN_SOURCE:
                    if not period.result or _network_plan_field_id(period.result) != current.field:
                        raise ValueError("network has no matching review field")
                elif period.source_kind == MPC_SOURCE:
                    if (
                        not period.result
                        or period.result.get("field_id") != current.field
                        or period.result.get("season_id") != current.season
                    ):
                        raise ValueError("MPC outside review field or season")
    if scenario.expected_mpc_field_id not in (None, current.field):
        raise ValueError("field mismatch")
    report = scenario.evaluate()
    if (
        current != delivery.scope
        or current.evaluation != report["evaluation_digest"]
        or delivery.currency != report["currency"]
    ):
        raise ValueError("scope or currency changed")
    lines = [
        x
        for x in report["shared_boq_lines"]
        if x.get("item_code") == delivery.item and x["unit"] == delivery.unit
    ]
    if delivery.quantity_source_digest is not None:
        lines = [
            x for x in lines if x.get("quantity_source_digest") == delivery.quantity_source_digest
        ]
    if len(lines) != 1 or not lines[0].get("quantity_source_digest"):
        raise ValueError("unresolved quantity")
    line = lines[0]
    spec = delivery.design_specification
    if line.get("specification") != (spec.model_dump() if spec else None):
        raise ValueError("design specification missing or changed")
    events = delivery.events
    stages = [e.stage for e in events]
    expected = ["approved", "assigned", "inspected", "accepted", "asset", "maintenance", "cost"]
    cycles = (len(stages) - len(expected)) // 2
    if stages != expected[:2] + ["failed", "corrected"] * cycles + expected[2:]:
        raise ValueError("incomplete inspection or open NCR")
    if any(
        e.scope != current or e.task != events[0].task or e.revision != i + 1
        for i, e in enumerate(events)
    ) or any(a.at >= b.at for a, b in zip(events, events[1:], strict=False)):
        raise ValueError("event sequence or identity mismatch")
    if len({e.evidence for e in events}) != len(events):
        raise ValueError("duplicate evidence")
    inspection = events[-5]
    crew = {events[1].actor, *(event.actor for event in events if event.stage == "corrected")}
    if inspection.actor in crew or events[-4].actor in crew | {inspection.actor}:
        raise ValueError("independent review required")
    qty = Decimal(str(line["quantity"]))
    price = Decimal(str(line["unit_price"]))
    with localcontext() as ctx:
        # Keep both products and their difference precise even under callers' rounding contexts.
        ctx.prec = 64
        if delivery.measured <= 0 or abs(delivery.measured - qty) > delivery.tolerance:
            raise ValueError("as-built outside tolerance")
        planned = qty * price
        actual = delivery.measured * delivery.actual_unit_price
        quantity_variance = (delivery.measured - qty) * price
        price_variance = delivery.measured * (delivery.actual_unit_price - price)
    ref = delivery.inspection_reference
    if (
        ref.field_id != current.field
        or ref.task_id != inspection.task
        or ref.digest != inspection.evidence
    ):
        raise ValueError("maintenance reference does not identify this inspection")
    maintenance = MaintenanceRequest(kind="scheduled", inspection_reference=ref)
    return dict(
        quantity_source_digest=line["quantity_source_digest"],
        item=delivery.item,
        unit=delivery.unit,
        design_specification=line.get("specification"),
        nonconformities=cycles,
        acceptance_evidence=events[-4].evidence,
        asset_evidence=events[-3].evidence,
        planned_maintenance_evidence=events[-2].evidence,
        cost_evidence=events[-1].evidence,
        delivery_digest=canonical_digest(delivery.model_dump(mode="json")),
        asset=delivery.asset,
        plan=maintenance.model_dump(mode="json"),
        currency=delivery.currency,
        invoice=delivery.invoice,
        planned=str(planned),
        actual=str(actual),
        quantity_variance=str(quantity_variance),
        price_variance=str(price_variance),
        production_accepted=False,
    )


class TaskExport(Record):
    """One completed BOQ task, with separate owner references for billing and maintenance."""

    delivery: Delivery
    invoice_line: Id
    resource: Id
    due_at: AwareDatetime
    maintenance_due: AwareDatetime
    predecessors: tuple[UUID, ...] = ()
    stock_movements: tuple[Id, ...] = ()


def review_work_package(
    scenario: LifecycleScenario, current: Scope, exports: list[TaskExport], *, as_of: datetime
):
    """Replay full-line task exports. Never post expenses, move stock or execute work."""
    if not exports or as_of.utcoffset() is None:
        raise ValueError("dated work package required")
    by_task = {}
    for entry in exports:
        task = entry.delivery.events[0].task
        if task in by_task and by_task[task] != entry:
            raise ValueError("conflicting offline replay")
        by_task[task] = entry
    used_lines = set()
    billed = set()
    movements = set()
    rows = []
    for task, entry in sorted(by_task.items()):
        delivery = entry.delivery
        events = delivery.events
        if events[-1].at > as_of or entry.maintenance_due <= events[-2].at:
            raise ValueError("invalid work or maintenance date")
        for prior in entry.predecessors:
            if prior not in by_task or by_task[prior].delivery.events[-4].at >= events[1].at:
                raise ValueError("predecessor not accepted before assignment")
        receipt = handover(scenario, delivery, current)
        # One full task per measured line. Partial quantities need a separate allocation model.
        line = (delivery.item, receipt["quantity_source_digest"])
        charge = (delivery.invoice, entry.invoice_line)
        if line in used_lines or charge in billed:
            raise ValueError("duplicate BOQ or invoice line")
        used_lines.add(line)
        billed.add(charge)
        for move in entry.stock_movements:
            if move in movements:
                raise ValueError("duplicate stock movement")
            movements.add(move)
        rows.append(
            dict(
                task=str(task),
                receipt=receipt,
                resource=entry.resource,
                source=canonical_digest(entry.model_dump(mode="json")),
                acceptance_delay_seconds=(events[-4].at - entry.due_at).total_seconds(),
                maintenance_due=entry.maintenance_due.isoformat(),
                stock_movements=list(entry.stock_movements),
            )
        )
    with localcontext() as ctx:
        ctx.prec = 64
        totals = {
            k: str(sum(Decimal(r["receipt"][k]) for r in rows))
            for k in ("planned", "actual", "quantity_variance", "price_variance")
        }
    package = dict(
        scope=current.model_dump(),
        as_of=as_of.isoformat(),
        currency=scenario.currency,
        tasks=rows,
        totals=totals,
        production_accepted=False,
        direct_execution_permitted=False,
    )
    return dict(package, package_digest=canonical_digest(package))


class Observation(Record):
    scope: Scope
    source: Id
    synthetic: bool = Field(strict=True)
    kind: Literal["measured", "estimated", "assumed"]
    observed: AwareDatetime
    expires: AwareDatetime
    capacity_m3_per_year: Number
    uncertainty_m3_per_year: Number


class LocalContext(Record):
    crop: Id
    region: Id


class KnowledgeTerms(Record):
    """Owner export covering this exact GeoRAG bundle. Never grants access on its own."""

    scope: Scope
    context: LocalContext
    evidence_digest: Digest
    license_ref: Id
    revision: Id
    valid_from: AwareDatetime
    valid_until: AwareDatetime


def compare(
    scenario: LifecycleScenario,
    delivery: Delivery,
    current: Scope,
    observation: Observation | None,
    *,
    at: datetime,
    geometry: dict,
    annotations: dict | None,
    context: LocalContext | None = None,
    terms: KnowledgeTerms | None = None,
):
    """Screen annual water service against the supplied lower bound. No agronomic ranking."""
    if at.utcoffset() is None or at < delivery.events[-1].at:
        raise ValueError("invalid review time")
    receipt = handover(scenario, delivery, current)
    result = unified_decision(
        {},
        {},
        {},
        tenant_id=current.tenant,
        field_id=current.field,
        field_geometry=geometry,
        georag_evidence=annotations,
    )
    reasons = []
    knowledge = result["decision_scope"]
    if not knowledge["georag_grounded"]:
        reasons.append("missing_scoped_knowledge")
    if observation is None:
        reasons.append("missing_capacity")
    elif observation.scope != current:
        # Never echo rejected owner data in the caller's receipt, even as a digest.
        observation = None
        reasons.append("stale_or_wrong_scope")
    elif not observation.observed <= at < observation.expires:
        reasons.append("stale_or_wrong_scope")
    elif observation.kind != "measured":
        reasons.append("unconfirmed_capacity")
    # Synthetic scenarios can exercise the cost calculation without commissioned
    # knowledge. Real observations need current, scoped terms from the owner.
    if terms is None:
        if observation and not observation.synthetic:
            reasons.append("missing_knowledge_terms")
    elif (
        terms.scope != current
        or terms.context != context
        or not knowledge["georag_grounded"]
        or terms.evidence_digest != knowledge["georag_evidence_digest"]
        or not terms.valid_from <= at < terms.valid_until
    ):
        terms = None
        reasons.append("invalid_knowledge_terms")
    options = []
    capacity = None
    if not reasons and observation is not None:
        with localcontext() as ctx:
            # Keep micro-unit deficits visible regardless of caller rounding.
            ctx.prec = 32
            capacity = observation.capacity_m3_per_year - observation.uncertainty_m3_per_year
        for opt, row in zip(scenario.options, scenario.evaluate()["options"], strict=True):
            why = "comparable"
            derivation = row["quantity_provenance"].get("derivation") or {}
            limitations = derivation.get("limitations", [])
            if "source_plan_unmet_demand" in limitations:
                why = "source_plan_unmet_demand"
            elif "source_network_result_degraded" in limitations:
                why = "source_network_result_degraded"
            elif not row["comparable_water_service"]:
                why = "different_service"
            elif row["energy_scope_comparison"] == "different_or_mixed_scope":
                why = "energy_scope_conflict"
            elif Decimal(str(opt.delivered_m3)) > capacity:
                why = "capacity_conflict"
            options.append(
                dict(
                    source=row["source"],
                    cost=row["discounted_cost"],
                    reason=why,
                    limitations=limitations,
                    required_m3_per_year=opt.delivered_m3,
                    energy_scope=row["energy_scope_comparison"],
                    trace=row["traceability_digest"],
                )
            )
        if sum(o["reason"] == "comparable" for o in options) < 2:
            reasons.append("insufficient_alternatives")
    review = dict(
        schema="farmland.review.v2",
        capacity_lower_m3_per_year=str(capacity) if capacity is not None else None,
        context=context.model_dump(mode="json") if context else None,
        knowledge_terms=terms.model_dump(mode="json") if terms else None,
        owner_verification_required=True,
        synthetic=observation.synthetic if observation else None,
        horizon_years=scenario.horizon_years,
        production_accepted=False,
        at=at.isoformat(),
        handover=receipt,
        evidence=observation.model_dump(mode="json") if observation else None,
        scope=current.model_dump(),
        knowledge=knowledge,
        options=options,
        reasons=reasons,
        status="refer" if reasons else "compare_only",
        direct_execution_permitted=False,
    )
    return dict(review, review_digest=canonical_digest(review))
