"""core/engines/input_traceability.py — تتبّع مدخلات الإنتاج من البذرة للحصاد.

السؤال (المستخدم): هل نستفيد من مشروع warehouse لتتبّع مدخلات الإنتاج (بذور/
أسمدة/مبيدات…) انتهاءً بالحصاد؟

الجواب الصادق (لا نقل WareMap):
  • WareMap نظام Java/MySQL عامّ للمستودعات — تعارض مكدّس + ERPNext (نظامنا
    الأساسي) فيه Stock/Batch/Supplier/PO أنضج، وموصول عبر odoo-bridge.
  • الحاجة الزراعيّة الحقيقيّة ليست «مخزون عامّ» بل **نَسَب per حقل+موسم**: أيّ
    مدخل طُبّق على أيّ حقل/موسم → كلفته → ناتج الحصاد. هذا **يركّب القائم**:
      - `activities` (v35): يسجّل بذر/تسميد/رشّ/حصاد بتفاصيل JSONB ✓
      - `seasons` + `harvest_lots` (v331/v333): الحصاد المُصالح بوزن فعلي ومساحة مثبتة ✓
      - أحداث FERTILIZER_APPLIED/PESTICIDE_APPLIED/HARVEST ✓
  • المخزون نفسه (كمّيّات/موردون/شراء) يبقى في **ERPNext** — هذا يجمع النَسَب
    والاقتصاد per حقل، لا يستبدل الـERP.

ما يضيفه (الفجوة المسدودة): دفتر مدخلات يربط تطبيقات المدخل بالحقل+الموسم+الحصاد،
ويحسب كلفة/هكتار وكلفة/طنّ — النسخة الزراعيّة الصادقة من «warehouse».

⚠ المبدأ:
  • صدق: كلفة غائبة ⇒ تُستثنى من الإجمالي + يُعلَن نقص التغطية (لا تأليف رقم).
  • لا حصاد بعد ⇒ كلفة/طنّ غير متاحة (لا اختراع إنتاجيّة).
  • مساحة مجهولة ⇒ كلفة/هكتار غير متاحة.
  • حتميّ شفّاف: يُظهر النَسَب المرتّب (بذرة→مدخلات→حصاد) ومدى اكتمال التتبّع.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum

# تصنيف نوع المدخل من نوع العمليّة (activities.activity_type).
ACTIVITY_TO_INPUT = {
    "planting": "seed",  # بذور/شتلات
    "fertilization": "fertilizer",  # أسمدة
    "spraying": "pesticide",  # مبيدات
    "irrigation": "water",  # ريّ (مدخل اقتصادي)
}
# ترتيب النَسَب من البذرة للحصاد (للعرض الزمنيّ المنطقيّ).
_INPUT_ORDER = {"seed": 0, "fertilizer": 1, "pesticide": 2, "water": 3, "other": 4}


class TraceabilityState(str, Enum):
    NO_INPUTS = "no_inputs"  # لا مدخلات مسجّلة بعد
    PARTIAL = "partial"  # مدخلات بلا حصاد/كلفة كاملة
    COMPLETE = "complete"  # بذرة→مدخلات→حصاد، كلفة مغطّاة


@dataclass
class InputApplication:
    """تطبيق مدخل إنتاج على حقل (مشتقّ من activities + تفاصيلها، أو من ERPNext)."""

    activity_type: str  # planting/fertilization/spraying/irrigation
    product_name: str | None = None  # اسم المنتج (سماد NPK، مبيد…)
    quantity: float | None = None
    unit: str | None = None  # kg/L/...
    cost: float | None = None  # كلفة المدخل (عملة موحّدة للمستأجِر)
    applied_on: str | None = None  # ISO date
    source: str = "sahool"  # sahool (activities) أو erpnext (procurement)

    @property
    def input_type(self) -> str:
        return ACTIVITY_TO_INPUT.get(self.activity_type, "other")


def _amount(raw) -> float | None:
    if type(raw) not in (float, int):
        return None
    try:
        return float(raw) if raw >= 0 and math.isfinite(raw) else None
    except OverflowError:
        return None


def _cost_ratio(total, denominator):
    if not denominator or not math.isfinite(denominator):
        return None
    ratio = total / denominator
    return round(ratio, 2) if math.isfinite(ratio) else None


def _aggregate_quantities(applications: list[InputApplication]) -> list[dict]:
    """الكمّيّة الفعليّة المطبَّقة مجمّعةً per (نوع المدخل، المنتج، الوحدة).

    لا جمع عبر وحدات مختلفة (kg مع L) ولا تحويل ضمنيّ: كلّ وحدة سطرٌ مستقلّ. تطبيقٌ
    بلا كمّيّة يُعدّ في ``n_without_quantity`` لا صفراً — الغائب يُعلَن لا يُؤلَّف.
    """
    groups: dict[tuple[str, str | None, str | None], dict] = {}
    for app in applications:
        unit = app.unit.strip() if isinstance(app.unit, str) and app.unit.strip() else None
        key = (app.input_type, app.product_name, unit)
        grp = groups.setdefault(
            key,
            {
                "input_type": key[0],
                "product_name": key[1],
                "unit": key[2],
                "quantity": None,
                "n_applications": 0,
                "n_without_quantity": 0,
            },
        )
        grp["n_applications"] += 1
        qty = _amount(app.quantity)
        if qty is None:
            grp["n_without_quantity"] += 1
            continue
        grp["quantity"] = (grp["quantity"] or 0.0) + qty
    for grp in groups.values():
        if grp["quantity"] is not None:
            grp["quantity"] = round(grp["quantity"], 3)
    return sorted(
        groups.values(),
        key=lambda g: (
            _INPUT_ORDER.get(g["input_type"], 9),
            g["product_name"] or "",
            g["unit"] or "",
        ),
    )


def build_input_ledger(
    applications: list[InputApplication],
    *,
    field_id: str,
    season_id: str | None = None,
    area_ha: float | None = None,
    harvest_yield_t_ha: float | None = None,
    currency: str = "YER",
    harvest_quantity_t: float | None = None,
) -> dict:
    """يبني دفتر المدخلات (بذرة→حصاد) + الاقتصاد per حقل/موسم — حتميّ صادق.

    كلفة غائبة تُستثنى من الإجمالي (تُعدّ في نقص التغطية، لا تُؤلَّف). كلفة/هكتار
    تتطلّب area_ha؛ كلفة/طنّ تتطلّب area_ha + إنتاجيّة الحصاد.
    """
    if not applications:
        return {
            "field_id": field_id,
            "season_id": season_id,
            "state": TraceabilityState.NO_INPUTS.value,
            "by_input_type": {},
            "total_cost": 0.0,
            "cost_coverage": 0.0,
            "currency": currency,
            "quantities": [],
            "reason_ar": "لا مدخلات مسجّلة لهذا الحقل/الموسم بعد.",
        }

    # تجميع حسب نوع المدخل + جمع الكلفة المعروفة فقط.
    by_type: dict[str, dict] = {}
    n_with_cost = 0
    total_cost = 0.0
    for app in applications:
        t = app.input_type
        grp = by_type.setdefault(t, {"count": 0, "cost": 0.0, "n_with_cost": 0, "products": []})
        grp["count"] += 1
        if app.product_name and app.product_name not in grp["products"]:
            grp["products"].append(app.product_name)
        cost = _amount(app.cost)
        if cost is not None:  # كلفة معروفة فقط — لا تأليف للغائب.
            grp["cost"] += cost
            grp["n_with_cost"] += 1
            n_with_cost += 1
            total_cost += cost
    for grp in by_type.values():
        grp["cost"] = round(grp["cost"], 2)
    quantities = _aggregate_quantities(applications)
    # ترتيب النَسَب من البذرة للحصاد.
    ordered = dict(sorted(by_type.items(), key=lambda kv: _INPUT_ORDER.get(kv[0], 9)))

    n_total = len(applications)
    # A rounded fraction must never promote a partial ledger to complete.
    cost_coverage = n_with_cost / n_total
    area_ha = _amount(area_ha)
    harvest_yield_t_ha = _amount(harvest_yield_t_ha)
    if harvest_quantity_t is not None:
        # Invalid or zero weighed mass cannot fall back to a whole-field estimate.
        mass = _amount(harvest_quantity_t)
        has_harvest = bool(mass)
    else:
        has_harvest = bool(harvest_yield_t_ha)
        mass = area_ha * harvest_yield_t_ha if area_ha and has_harvest else None

    cost_per_ha = _cost_ratio(total_cost, area_ha) if n_with_cost else None
    cost_per_ton = _cost_ratio(total_cost, mass) if n_with_cost else None
    has_seed = "seed" in by_type
    if has_seed and has_harvest and n_with_cost == n_total:
        state = TraceabilityState.COMPLETE
    else:
        state = TraceabilityState.PARTIAL

    gaps: list[str] = []
    if not has_seed:
        gaps.append("لا عمليّة بذر مسجّلة — النَسَب يبدأ ناقصاً")
    if not has_harvest:
        gaps.append(
            "لا حصاد موزون مُصالَح متاح لك لهذا الموسم في مزرعة الحقل الحاليّة — كلفة/طنّ غير متاحة"
        )
    if area_ha is None or area_ha <= 0:
        gaps.append("مساحة الحقل مجهولة — كلفة/هكتار غير متاحة")
    if cost_coverage < 1.0:
        gaps.append(
            f"كلفة {n_with_cost}/{n_total} مدخل فقط معروفة "
            f"(تغطية {math.floor(cost_coverage * 100)}%) — الإجمالي جزئيّ"
        )

    return {
        "field_id": field_id,
        "season_id": season_id,
        "state": state.value,
        "by_input_type": ordered,
        "total_cost": round(total_cost, 2),
        "cost_coverage": cost_coverage,
        "cost_per_ha": cost_per_ha,
        "cost_per_ton": cost_per_ton,
        "harvest_yield_t_ha": harvest_yield_t_ha,
        "area_ha": area_ha,
        "currency": currency,
        "quantities": quantities,
        "gaps_ar": gaps,
        "honesty_note_ar": (
            "نَسَب المدخلات من البذرة للحصاد per حقل/موسم. الكلفة الغائبة تُستثنى "
            "من الإجمالي (تُعلَن لا تُؤلَّف). كلفة/طنّ تتطلّب وزن الحصاد أو المساحة وإنتاجيّة الحصاد. "
            "المخزون والشراء يبقيان في ERPNext — هذا يجمع النَسَب الزراعي، لا يستبدله."
        ),
    }


# A regional cell must represent at least three distinct fields. Neither the
# raw field list nor a subtotal for the suppressed cells leaves this module.
_MIN_FIELDS = 3


def distribution_cells(entries, regions: dict, *, as_of: date | None = None) -> dict:
    """Group completed, retained deductions by region, month and unit without unit conversion."""
    as_of = as_of or datetime.now(UTC).date()
    cells = defaultdict(lambda: [set(), set(), 0, Decimal(0)])
    incomplete = False
    for entry in entries:
        field = entry["field_id"]
        region = (regions.get(field) or "").strip()
        unit = (entry["deducted_unit"] or "").strip()
        try:
            quantity = Decimal(str(entry["deducted"]))
            operation_date = date.fromisoformat(entry["operation_date"])
        except (InvalidOperation, TypeError, ValueError):
            incomplete = True
            continue
        if (
            entry["status"] != "completed"
            # Match ACTUAL_OPERATION_SQL even when a next-day entry was
            # accepted by the ledger to tolerate a client's time zone.
            or operation_date > as_of
            or not field
            or not region
            or not unit
            or not quantity.is_finite()
            or quantity <= 0
            or quantity >= 10**11
            or quantity.as_tuple().exponent < -3
        ):
            incomplete = True
            continue
        cell = cells[region, operation_date.isoformat()[:7], unit]
        cell[0].add(field)
        if entry["season_id"]:
            cell[1].add(entry["season_id"])
        else:
            incomplete = True
        cell[2] += 1
        cell[3] += quantity
    visible = [
        {
            "region": region,
            "month": month,
            "unit": unit,
            "fields": len(fields),
            "seasons": len(seasons),
            "operations": count,
            "quantity": str(total),
        }
        for (region, month, unit), (fields, seasons, count, total) in sorted(cells.items())
        if len(fields) >= _MIN_FIELDS
    ]
    return {"cells": visible, "suppressed": len(visible) < len(cells), "incomplete": incomplete}
