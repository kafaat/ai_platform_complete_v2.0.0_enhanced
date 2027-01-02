"""api/device_models.py — نماذج أجهزة IoT والقياسات (Devices & Telemetry)
=========================================================================
كتلة نماذج «الأجهزة» المستخرَجة من ``api/main.py`` (تفكيك B1، نمط P0).

مكتفية ذاتيّاً: ``pydantic`` + المكتبة القياسيّة فقط، بلا أيّ اعتماد على رموز
أخرى من ``api.main``. مستهلِكها الوحيد ``api/routers/devices.py``. النماذج
تقبل القراءة المنفردة والدفعات ذات التوقيت المعلن على المسار نفسه.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SensorReference = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")]


# ─── أجهزة IoT (سجلّ + صحّة + telemetry) — الطبقة ٤ (v24) ─────────
class DeviceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    type: str = Field(pattern="^(soil_moisture|weather_station|water_meter|camera|actuator|other)$")
    field_id: str | None = None
    firmware_version: str | None = None
    # Field-local labels installed by a device manager. A reading cannot reassign a probe.
    outlet_id: SensorReference | None = None
    channel_max_cm: float | None = Field(default=None, strict=True, gt=0, lt=10**12)
    tree_id: SensorReference | None = None

    @model_validator(mode="after")
    def _binding(self) -> DeviceRequest:
        if (self.outlet_id or self.tree_id) and not self.field_id:
            raise ValueError("outlet and tree probes require a field")
        if self.outlet_id and self.tree_id:
            raise ValueError("one device must have one installation")
        if self.channel_max_cm is not None and not self.outlet_id:
            raise ValueError("channel_max_cm requires an outlet")
        return self


class TelemetryRequest(BaseModel):
    sensor_type: str = Field(min_length=1, max_length=40, pattern=r"^[^|]+$")
    # قياسٌ عدديّ محدود: NaN/±inf و`true`/`false` ليست قراءات (`float(True) == 1.0` كانت
    # تصير قراءةَ رطوبة 1٪). الأعدادُ الصحيحة تبقى مقبولة (`21` ⇒ `21.0`).
    value: float = Field(allow_inf_nan=False)
    unit: str | None = Field(default=None, max_length=20)
    channel_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[^\s|]+$")
    recorded_at: str | None = None  # ISO datetime اختياري (افتراض: الآن)
    # عمقُ القياس ومعايرتُه **كما يعلنها الجهاز** (اختياريّة): تُمرَّر إلى شاهد التربة
    # القانونيّ حين تُعلَن، ولا تُخمَّن حين تغيب.
    depth_from_cm: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    depth_to_cm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    calibration_id: str | None = Field(default=None, min_length=1, max_length=160)
    # معرّفُ رسالةٍ يُولّده الجهاز (اختياريّ): يجعل إعادةَ إرسالِ قراءةٍ **بلا** `recorded_at`
    # مُتطابقةَ المفتاح عند المالك بدل أن يصكّ كلُّ إعادةٍ مفتاحاً من وقت وصولها.
    message_id: str | None = Field(default=None, min_length=1, max_length=128)

    outlet_id: SensorReference | None = None
    tree_id: SensorReference | None = None
    fruit_id: SensorReference | None = None
    stage: SensorReference | None = None

    @model_validator(mode="before")
    @classmethod
    def _single_or_batch(cls, value):
        if isinstance(value, dict) and "readings" in value:
            raise ValueError("use a single reading or a batch, never both")
        return value

    @field_validator("value", "depth_from_cm", "depth_to_cm", mode="before")
    @classmethod
    def _reject_boolean(cls, v):
        if isinstance(v, bool):
            raise ValueError("boolean is not a measurement")
        return v

    @model_validator(mode="after")
    def _depth_pair(self) -> TelemetryRequest:
        # The soil owner keeps depths as NUMERIC(8,2). Round once here, so that the reading, its
        # key and the owner's row say the same: six inches in a device's 32-bit float arrive as
        # 15.239999771, and a tenth of a millimetre of depth is no reason to lose a measurement.
        for name in ("depth_from_cm", "depth_to_cm"):
            depth = getattr(self, name)
            if depth is None:
                continue
            if round(depth, 2) >= 1_000_000:
                raise ValueError("depth must fit numeric(8,2) centimetres")
            setattr(self, name, abs(round(depth, 2)))  # abs: -0.0 is the surface too
        if (self.depth_from_cm is None) != (self.depth_to_cm is None):
            raise ValueError("depth_from_cm and depth_to_cm must be given together")
        if self.depth_from_cm is not None and self.depth_to_cm <= self.depth_from_cm:
            raise ValueError("depth_to_cm must be greater than depth_from_cm")
        return self


class BatchReading(TelemetryRequest):
    # Reject nested tenant, device or field overrides. A batch requires stable device clocks.
    model_config = ConfigDict(extra="forbid")
    recorded_at: str = Field(min_length=1, max_length=64)


class TelemetryBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    readings: list[BatchReading] = Field(min_length=1, max_length=1000)


_DEVICE_ONLINE_WINDOW_MIN = 15  # جهاز يُعتبر online إن ظهر خلال هذه المدّة

#: أقصى تقدّمٍ لـ`recorded_at` على ساعة الخادم يُقبَل انحرافَ ساعةِ جهاز. نصفُ تسامح العقد
#: (`shared/contracts/soil/observation.py::OBSERVATION_CLOCK_SKEW_TOLERANCE_S`) عمداً: الباقي
#: يمتصّ فرقَ ساعتَي المنصّة و`soil-service`، فلا تُقبَل قراءةٌ هنا ثمّ تُرفَض عند المالك.
DEVICE_CLOCK_SKEW_TOLERANCE_S = 60


class TelemetryTimeRejected(ValueError):
    """`recorded_at` لا يُقبَل — يحمل رمزَ HTTP ورسالتَه لتُرفَع عند الحدّ."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def resolve_recorded_at(
    raw: str | None, now: datetime, *, require_offset: bool = False
) -> tuple[datetime, bool, float]:
    """وقتُ القراءة الوحيد: ``(recorded, declared, skew_s)`` — يُحسَم **مرّةً** للصفّ والملاحظة.

    كان الصفُّ الخامُ يأخذ ``NOW()`` من القاعدة والملاحظةُ المُحوَّلة ``datetime.now`` من
    بايثون، فيفترق الوقتان. غيابُ ``recorded_at`` ⇒ ``now`` نفسُه للاثنين و``declared=False``.
    وقتٌ يسبق الخادمَ بأكثر من ``DEVICE_CLOCK_SKEW_TOLERANCE_S`` ⇒ 422 (كان الخامُ يُقبَل
    والمالكُ يرفض فيصير ``201`` نصفَ صادق)؛ ودون ذلك يُقبَل كما أعلنه الجهاز و``skew_s > 0``
    يُعلَم به ولا يُصحَّح (التصحيحُ بـ``now`` يجعل كلَّ إعادةٍ ملاحظةً مختلفة).
    """
    if not raw:
        if require_offset:
            raise TelemetryTimeRejected(422, "يلزم طابع زمني يتضمن المنطقة الزمنية")
        return now, False, 0.0
    # ندعم لاحقة "Z" (Zulu/UTC) الشائعة، ونطبّع الـnaive إلى UTC قبل إدخاله في عمود
    # TIMESTAMPTZ (لئلّا يُرفَض مدخل صحيح أو يُخزَّن توقيت ملتبس).
    text = raw.strip().replace("Z", "+00:00").replace("z", "+00:00")
    try:
        recorded = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        raise TelemetryTimeRejected(400, "recorded_at غير صالح — استخدم ISO 8601") from None
    if recorded.tzinfo is None:
        if require_offset:
            raise TelemetryTimeRejected(422, "يلزم طابع زمني يتضمن المنطقة الزمنية")
        recorded = recorded.replace(tzinfo=UTC)
    try:
        recorded.astimezone(UTC)
    except OverflowError:
        raise TelemetryTimeRejected(422, "وقت القياس خارج النطاق") from None
    skew_s = (recorded - now).total_seconds()
    if skew_s > DEVICE_CLOCK_SKEW_TOLERANCE_S:
        raise TelemetryTimeRejected(
            422,
            f"recorded_at يسبق ساعة الخادم بـ{int(skew_s)}ث (الحدّ "
            f"{DEVICE_CLOCK_SKEW_TOLERANCE_S}ث) — ساعة الجهاز منحرفة",
        )
    return recorded, True, max(0.0, skew_s)


def telemetry_freshness(recorded_at, now, window_min: int = _DEVICE_ONLINE_WINDOW_MIN) -> dict:
    """عمر القراءة وكونها قديمة — يُحسَب في الخادم بالنافذة نفسها التي تحكم «online».

    العطلُ الذي وُجد هذا لأجله (2026-11-02): ``GET /devices/{id}/telemetry`` كان يعيد القيمة
    ووقتها فقط، والواجهة تعرضها «قراءات حيّة»؛ فقراءةٌ عمرها يومان تُقرأ كأنّها الآن.
    بلا وقت قراءة ⇒ ``stale: True`` و``age_sec: None`` (لا نفترض حداثةً لا نعرفها). وقتٌ في
    المستقبل (انحراف ساعة الجهاز) ⇒ عمرٌ صفر، لا عمرٌ سالب.
    """
    if recorded_at is None:
        return {"age_sec": None, "stale": True, "stale_after_sec": window_min * 60}
    age = max(0, int((now - recorded_at).total_seconds()))
    return {"age_sec": age, "stale": age > window_min * 60, "stale_after_sec": window_min * 60}
