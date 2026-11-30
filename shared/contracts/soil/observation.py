"""Canonical SoilObservation.v1 contract."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

SOIL_OBSERVATION_CONTRACT_VERSION = "soil-observation.v1"

# Extraction changes the interpretation of a laboratory conductivity reading.
# All methods retain the measurement unit, but each has its own profile property.
LAB_EC_PROPERTIES_BY_METHOD = {
    "saturated_paste": "ec",
    "soil_water_1_1": "ec_1_1",
    "soil_water_1_2_5": "ec_1_2_5",
    "soil_water_1_5": "ec_1_5",
    "unspecified": "ec_unspecified",
}
#: An in-situ sensor's conductivity is bulk (apparent) soil EC: it moves with water
#: content and temperature and is not a saturated-paste ECe, whatever its unit. A
#: soil profile reads it into this property, never into ``ec`` (ECe), so no ECe
#: threshold is applied to it. (Raw sensor rows keep their stored name ``ec``.)
SENSOR_EC_PROPERTY = "bulk_ec"


def lab_ec_property(method: str | None) -> str:
    """Profile property for a laboratory EC by extraction method (missing ⇒ unspecified)."""
    return LAB_EC_PROPERTIES_BY_METHOD.get(method or "unspecified", "ec_unspecified")


PLATFORM_LAB_PROCEDURE = "platform-lab-workflow.v1"

#: How far ``observed_at`` may lead ``received_at`` before the observation is refused.
#: A device clock running ~1 s fast used to turn a valid reading into a 422 here while the
#: platform had already stored the raw row. Small drifts are clock error, not time travel;
#: anything beyond this bound is still refused. The platform edge rejects at half of it
#: (``api/device_models.DEVICE_CLOCK_SKEW_TOLERANCE_S``) so the remainder absorbs
#: differences between the platform's and soil-service's own clocks.
OBSERVATION_CLOCK_SKEW_TOLERANCE_S = 120


class SoilObservationSource(StrEnum):
    SENSOR = "sensor"
    LABORATORY = "laboratory"
    FIELD = "field"
    SMARTPHONE = "smartphone"
    SOILGRIDS = "soilgrids"
    REMOTE_SENSING = "remote_sensing"
    ANALOG_FIELDS = "analog_fields"
    MODEL = "model"


class SoilObservationQuality(StrEnum):
    ACCEPTED = "accepted"
    SUSPECT = "suspect"
    REJECTED = "rejected"
    UNCALIBRATED = "uncalibrated"


#: خصائصُ لا يكون فيها `bool` أو NaN/inf قياساً. العقدُ العامّ يُبقي `bool` لخصائصَ
#: أخرى عمداً؛ التشديدُ هنا **على الخاصّيّة** لا على النوع — وعند العقد نفسِه لا عند
#: بابٍ واحد من أبواب الابتلاع (مراجعة `b9c5aceb`: `/soil/evidence` كان يرفض
#: و`/soil/observations` يقبل القيمةَ نفسَها).
MEASUREMENT_ONLY_PROPERTIES = frozenset({"soil_moisture"})


def require_soil_moisture_measurement(value: Any) -> None:
    """رطوبةُ التربة قياسٌ عدديّ محدود — `float(True) == 1.0` كان يصير قراءةً ثمّ بذرةً."""
    if isinstance(value, bool):
        raise ValueError("soil_moisture_value_boolean_not_a_measurement")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("soil_moisture_value_not_numeric") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError("soil_moisture_value_not_finite")


class SoilObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_version: str = SOIL_OBSERVATION_CONTRACT_VERSION
    observation_id: str = Field(default_factory=lambda: f"sob_{uuid4().hex}")
    tenant_id: str = Field(min_length=1)
    field_id: str = Field(min_length=1, max_length=128)
    zone_id: str | None = None
    property: str = Field(min_length=1, max_length=96)
    value: float | str | bool | None
    unit: str | None = None
    depth_from_cm: float = Field(default=0, ge=0)
    depth_to_cm: float = Field(default=30, gt=0)
    observed_at: datetime
    received_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    source_type: SoilObservationSource
    source_id: str | None = None
    procedure_id: str | None = None
    calibration_id: str | None = None
    quality_status: SoilObservationQuality = SoilObservationQuality.ACCEPTED
    quality_flags: list[str] = Field(default_factory=list)
    confidence: float = Field(default=1.0, ge=0, le=1)
    idempotency_key: str = Field(min_length=1, max_length=256)
    supersedes_observation_id: str | None = Field(default=None, max_length=80)
    supersession_reason: str | None = Field(default=None, max_length=160)
    provenance: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _integrity(self) -> SoilObservation:
        if self.contract_version != SOIL_OBSERVATION_CONTRACT_VERSION:
            raise ValueError("soil_observation_contract_version_unsupported")
        if self.depth_to_cm <= self.depth_from_cm:
            raise ValueError("soil_observation_depth_invalid")
        if self.observed_at - self.received_at > timedelta(
            seconds=OBSERVATION_CLOCK_SKEW_TOLERANCE_S
        ):
            raise ValueError("soil_observation_received_before_observed")
        if self.supersedes_observation_id == self.observation_id:
            raise ValueError("soil_observation_cannot_supersede_itself")
        if self.property in MEASUREMENT_ONLY_PROPERTIES and self.value is not None:
            require_soil_moisture_measurement(self.value)
        # غيابُ إعلان الجودة من حسّاسٍ ليس قبولاً. كان الافتراضُ `accepted` يجعل قراءةَ
        # `/v1/soil/observations` بلا `quality_status` مؤهّلةً لتهيئة التوأم بينما البابُ
        # المجمِّع يصنّف الحالةَ نفسَها `uncalibrated` (مراجعة `703607bf`). يُحسَم هنا — عند
        # الحدّ المشترك — للحالة `sensor` + خاصّيّة قياسٍ فقط؛ الخصائصُ والمصادرُ الأخرى كما هي.
        if (
            self.property in MEASUREMENT_ONLY_PROPERTIES
            and self.source_type == SoilObservationSource.SENSOR
            and "quality_status" not in self.model_fields_set
        ):
            self.quality_status = SoilObservationQuality.UNCALIBRATED
        return self
