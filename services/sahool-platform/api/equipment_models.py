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

from pydantic import BaseModel, Field, model_validator


# ─── المعدّات (Equipment) — الطبقة ١١ (v23) ──────────────────────
class EquipmentRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    type: str = Field(pattern="^(tractor|pump|harvester|sprayer|other)$")
    operating_hours: float = Field(default=0, ge=0)
    purchase_date: str | None = None
    notes: str | None = None


class InspectionWorkOrderRef(BaseModel):
    """النسخة المعتمدة من دليل التفتيش (v274/v292) التي يُفتَح منها أمر الصيانة (v294).

    يسمّي المُرسِل الحقل والمهمّة ورقم النسخة وبصمتها كما رآها؛ لا يقرأ المنصّة جداول التفتيش،
    بل يتحقّق مُشغِّل v294 تحت دور المُنادي ومستأجره من أنّها النسخة الحاليّة المعتمدة وأنّ
    معدّتها المصرَّح بها هي معدّة المسار.
    """

    field_id: str = Field(min_length=1, max_length=50)
    task_id: UUID
    evidence_version: int = Field(gt=0, le=2147483647)
    evidence_digest: str = Field(pattern="^[0-9a-f]{64}$")


class MaintenanceRequest(BaseModel):
    kind: str = Field(pattern="^(scheduled|repair|breakdown|inspection)$")
    status: str = Field(default="planned", pattern="^(planned|done|cancelled)$")
    scheduled_date: str | None = None
    performed_date: str | None = None
    cost_usd: float | None = None
    notes: str | None = None
    # اختياريّ (Madar #321): أمر صيانة من تفتيشٍ معتمد — أمرُ عملٍ مخطَّط لا سجلُّ صيانةٍ منجزة.
    inspection: InspectionWorkOrderRef | None = None

    @model_validator(mode="after")
    def _inspection_opens_a_planned_work_order(self):
        if self.inspection is not None and (
            self.status != "planned" or self.performed_date is not None
        ):
            raise ValueError("أمر الصيانة من تفتيشٍ معتمد يُفتَح مخطَّطاً (planned) بلا تاريخ تنفيذ")
        return self
