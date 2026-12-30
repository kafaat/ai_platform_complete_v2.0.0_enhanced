"""Independent orchard examples require an explicit area in hectares."""

from __future__ import annotations

from fastapi import APIRouter

from api.orchard_planner import mixed_orchard_plan, orchard_economics_note

router = APIRouter()


@router.get("/api/v1/orchard/plan")
def orchard_plan_endpoint(area_ha: float | None = None):
    """مثال حسابي مشروط بإدخال المساحة. لا يقيّم ملاءمة الموقع."""
    return mixed_orchard_plan(area_ha)


@router.get("/api/v1/orchard/economics")
def orchard_economics_endpoint(area_ha: float | None = None):
    """ملاحظات اقتصاديّة تقديريّة للبستان المختلط (سيناريو لا وعد)."""
    return orchard_economics_note(area_ha)
