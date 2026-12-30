"""api/routers/field_portfolio.py — نقطة تحسين محفظة الحقول (#381)

تكشف الطبقة النقيّة optimize_field_portfolio: توزيع ماء/ميزانيّة المزرعة المحدودة
عبر حقول متعدّدة لتعظيم العائد الكلّيّ. الهامش والاحتياج لكلّ حقل **يمرّرهما المستدعي**
(يُحسبان من /crop-twin/decision/profit-aware لكلّ حقل) — لا تُلفَّق هنا.

محفوظ النمط: POST، `Depends(get_current_user)` (يمرّ حارس المصادقة)، نموذج self-contained.
"""

from __future__ import annotations

from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.field_portfolio import FieldInput, optimize_field_portfolio
from api.platform_runtime import get_current_user
from api.portfolio_allocation import PortfolioField, WaterSource, allocate_portfolio
from shared.agronomy.numeric_validation import FiniteNumber

router = APIRouter()


class PortfolioFieldModel(BaseModel):
    field_id: str
    expected_margin: FiniteNumber  # هامش الحقل عند الريّ الكامل (من economic_state)
    water_demand_m3: FiniteNumber = Field(ge=0)  # احتياجه المائيّ الكلّيّ (م³)
    area_ha: FiniteNumber = Field(default=1, gt=0)


class FieldPortfolioRequest(BaseModel):
    fields: list[PortfolioFieldModel] = Field(default_factory=list)
    total_water_m3: FiniteNumber = Field(default=0, ge=0)


@router.post("/api/v1/field-portfolio/optimize")
def optimize_portfolio(
    req: FieldPortfolioRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يوزّع ماء المزرعة المحدود عبر الحقول لتعظيم العائد الكلّيّ — جشِع بالإنتاجيّة.

    صدق: الهوامش/الاحتياجات مُمرَّرة (لا مُختلقة)؛ التوزيع الجزئيّ خطّيّ تقريبيّ موسوم
    calibrated=False؛ الحقول غير المموّلة تظهر unmet.
    """
    fields = [
        FieldInput(
            field_id=f.field_id,
            expected_margin=f.expected_margin,
            water_demand_m3=f.water_demand_m3,
            area_ha=f.area_ha,
        )
        for f in req.fields
    ]
    try:
        return optimize_field_portfolio(fields, total_water_m3=req.total_water_m3)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc


class AllocFieldModel(BaseModel):
    field_id: str
    expected_margin: FiniteNumber
    water_demand_m3: FiniteNumber = Field(ge=0)
    priority: int = Field(default=1, strict=True, ge=0, le=2147483647)
    min_water_fraction: FiniteNumber = Field(default=0, ge=0, le=1)
    source_ids: list[str] = Field(default_factory=list)


class WaterSourceModel(BaseModel):
    source_id: str
    capacity_m3: FiniteNumber = Field(ge=0)


class PortfolioAllocationRequest(BaseModel):
    fields: list[AllocFieldModel] = Field(default_factory=list)
    sources: list[WaterSourceModel] = Field(default_factory=list)


@router.post("/api/v1/field-portfolio/allocate")
def allocate_portfolio_endpoint(
    req: PortfolioAllocationRequest,
    user: UserSchema = Depends(get_current_user),
):
    """توزيع ماء المزرعة متعدّد المصادر مع أولويّات وأرضيّات (#386): إجهاد مقبول في حقل
    لحماية أعلى أولويّة. صدق: الهوامش/الطلبات/السعات مُمرَّرة؛ الجزئيّ خطّيّ تقريبيّ موسوم.
    """
    fields = [
        PortfolioField(
            field_id=f.field_id,
            expected_margin=f.expected_margin,
            water_demand_m3=f.water_demand_m3,
            priority=f.priority,
            min_water_fraction=f.min_water_fraction,
            source_ids=f.source_ids,
        )
        for f in req.fields
    ]
    sources = [WaterSource(source_id=s.source_id, capacity_m3=s.capacity_m3) for s in req.sources]
    try:
        return allocate_portfolio(fields, sources)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
