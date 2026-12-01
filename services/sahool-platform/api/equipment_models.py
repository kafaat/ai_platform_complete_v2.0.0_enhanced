"""api/equipment_models.py — نماذج المعدّات والصيانة (Equipment & Maintenance)
=============================================================================
كتلة مكتفية ذاتيّاً مُستخرَجة من ``api/main.py`` (تفكيك B1، نمط P0).

تحتوي على نموذجَي طلب المعدّات والصيانة. مكتفية ذاتيّاً: تعتمد فقط على
``pydantic`` + stdlib، بلا أيّ رمز آخر من ``api.main``. مستهلِكها الوحيد
``api/routers/equipment.py``. النماذج منسوخة حرفيّاً للحفاظ على السلوك/مخطّط
OpenAPI دون تغيير.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


# ─── المعدّات (Equipment) — الطبقة ١١ (v23) ──────────────────────
class EquipmentRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    type: str = Field(pattern="^(tractor|pump|harvester|sprayer|other)$")
    operating_hours: float = Field(default=0, ge=0)
    purchase_date: str | None = None
    notes: str | None = None


class InspectionMaintenanceReference(BaseModel):
    """Pointer to an immutable field-management review, not a maintenance approval."""

    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1, max_length=50)
    task_id: UUID
    evidence_version: int = Field(strict=True, gt=0, le=2147483647)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    approval_revision: int = Field(strict=True, gt=0, le=2147483647)


class MaintenanceRequest(BaseModel):
    kind: str = Field(pattern="^(scheduled|repair|breakdown|inspection)$")
    status: str = Field(default="planned", pattern="^(planned|done|cancelled)$")
    scheduled_date: str | None = None
    performed_date: str | None = None
    cost_usd: float | None = None
    notes: str | None = None

    inspection_reference: InspectionMaintenanceReference | None = None

    @model_validator(mode="after")
    def _inspection_creates_plan_only(self):
        if self.inspection_reference is not None and (
            self.status != "planned"
            or self.performed_date is not None
            or self.kind not in ("scheduled", "repair")
        ):
            raise ValueError(
                "inspection_reference only creates planned scheduled or repair maintenance"
            )
        return self
