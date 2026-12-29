"""Typed adapters turning external soil evidence into canonical SoilObservation records."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

from shared.contracts.soil import (
    SoilObservation,
    SoilObservationQuality,
    SoilObservationSource,
    require_soil_moisture_measurement,
)
from shared.contracts.soil.observation import lab_ec_property

UNITS = {
    "ph": "pH",
    "ec": "dS/m",
    # Lab EC by extraction method (shared.contracts.soil.observation.LAB_EC_PROPERTIES_BY_METHOD).
    "ec_1_1": "dS/m",
    "ec_1_2_5": "dS/m",
    "ec_1_5": "dS/m",
    "ec_unspecified": "dS/m",
    "organic_matter": "%",
    "nitrogen": "mg/kg",
    "phosphorus": "mg/kg",
    "potassium": "mg/kg",
    "cec": "cmol/kg",
    "calcium_carbonate": "%",
    "clay": "%",
    "sand": "%",
    "silt": "%",
    "texture": None,
    # SOIL-MOISTURE-UNIT-IDENTITY-01: `%` العارية **غيرُ مُعلَنة** — لا تقول أهي رطوبةٌ
    # حجميّة (VWC) أم نسبةُ ماءٍ متاح. المُنتِجُ الذي يعرف ما يُخرِجه حسّاسُه يمرّر
    # `units={"soil_moisture": "vwc_pct"}` (أو `available_pct`)، ولا يُخمَّن عنه هنا.
    "soil_moisture": "%",
    "soil_temperature": "degC",
}

#: الوحداتُ التي يقبلها المستهلكُ (`sahool-platform/api/soil_telemetry.py`) مُعلَنةً.
DECLARED_SOIL_MOISTURE_UNITS = frozenset({"vwc_pct", "available_pct", "m3/m3"})


#: تحقّقُ الرطوبة يعيش في **العقد** (`shared/contracts/soil/observation.py`) فيبلغه كلُّ
#: بابٍ يبني `SoilObservation` — لا نسخةَ ثانية هنا. يُستدعى مبكّراً ليُسمّى الخطأُ قبل
#: بناء الكائن، والعقدُ يكرّره عند البناء فلا يُتجاوَز من بابٍ لا يمرّ بهذا الملفّ.
_require_soil_moisture_measurement = require_soil_moisture_measurement


def _ec_property(
    prop: str, source_type: SoilObservationSource, method_by_property: dict[str, str]
) -> str:
    """The property an EC value is stored under; for laboratory evidence ``ec`` is ECe.

    - ``ec_dsm`` is routed by its declared extraction method, and with no method it is
      ``ec_unspecified`` (as the platform's lab bridge does);
    - ``ec`` keeps its ECe meaning unless a different extraction method is declared;
    - a sensor's ``ec`` keeps its stored name, like ``/v1/soil/ingest`` (retry keys and
      the compatibility readings view use it); the profile reads it as bulk EC.
    """
    if source_type == SoilObservationSource.SENSOR:
        return "ec"
    method = method_by_property.get("ec") or method_by_property.get(prop)
    if prop == "ec_dsm" or method is not None:
        return lab_ec_property(method)
    return "ec"


def with_depth_claim(provenance: dict[str, Any] | None, *, named: bool) -> dict[str, Any]:
    """Say so when the request named no depth: the band it is stored in is only the default.

    The service saw the request, so its answer replaces a caller's claim to the contrary. A band
    the caller did name is left as they described it. Provenance is no part of a retry's identity.
    """
    return dict(provenance or {}) | ({} if named else {"depth_declared": False})


def observations_from_properties(
    *,
    tenant_id: str,
    field_id: str,
    source_type: SoilObservationSource,
    source_id: str,
    properties: dict[str, Any],
    observed_at: datetime | None = None,
    observed_at_by_property: dict[str, datetime] | None = None,
    depth_from_cm: float = 0,
    depth_to_cm: float = 30,
    approved: bool = False,
    procedure_id: str | None = None,
    provenance: dict[str, Any] | None = None,
    supersedes_observation_ids: dict[str, str] | None = None,
    supersession_reason: str | None = None,
    units: dict[str, str] | None = None,
    method_by_property: dict[str, str] | None = None,
) -> list[SoilObservation]:
    """يحوّل خصائصَ شاهدٍ إلى سجلّات قانونيّة. ``units`` وحدةٌ **يُعلنها المصدر** لخاصّيّة
    بعينها فتغلب الافتراضيّ في ``UNITS``؛ ما لم يُعلَن يبقى على افتراضيّه (ولـ`soil_moisture`
    الافتراضيُّ `%` أي غيرُ مُعلَن — انظر التعليق على ``UNITS``)."""
    observed_at = observed_at or datetime.now(UTC)
    units = units or {}
    quality = (
        SoilObservationQuality.ACCEPTED
        if approved
        or source_type not in {SoilObservationSource.LABORATORY, SoilObservationSource.SENSOR}
        else SoilObservationQuality.UNCALIBRATED
    )
    confidence_default = {
        SoilObservationSource.LABORATORY: 0.98 if approved else 0.55,
        SoilObservationSource.FIELD: 0.85,
        SoilObservationSource.SENSOR: 0.9 if approved else 0.6,
        SoilObservationSource.ANALOG_FIELDS: 0.6,
        SoilObservationSource.SOILGRIDS: 0.45,
        SoilObservationSource.SMARTPHONE: 0.4,
        SoilObservationSource.REMOTE_SENSING: 0.45,
        SoilObservationSource.MODEL: 0.5,
    }[source_type]
    out: list[SoilObservation] = []
    for prop, value in properties.items():
        if value is None:
            continue
        if prop == "soil_moisture":
            _require_soil_moisture_measurement(value)
        canonical = {
            "ec_dsm": "ec",
            "organic_matter_pct": "organic_matter",
            "nitrogen_mg_kg": "nitrogen",
            "phosphorus_mg_kg": "phosphorus",
            "potassium_mg_kg": "potassium",
            "cec_cmol_kg": "cec",
            "calcium_carbonate_pct": "calcium_carbonate",
        }.get(prop, prop)
        if canonical == "ec":
            canonical = _ec_property(prop, source_type, method_by_property or {})
        identity = f"{source_type.value}:{source_id}:{canonical}:{depth_from_cm}:{depth_to_cm}"
        prior_id = (supersedes_observation_ids or {}).get(canonical)
        # Keyed like observed_at_by_property: by the canonical name, the raw name as fallback.
        method = (method_by_property or {}).get(canonical) or (method_by_property or {}).get(prop)
        if method is None and prop in {"ec", "ec_dsm"}:
            method = (method_by_property or {}).get("ec")
        if prior_id:
            identity = "correction:" + hashlib.sha256(f"{identity}:{prior_id}".encode()).hexdigest()
        out.append(
            SoilObservation(
                tenant_id=tenant_id,
                field_id=field_id,
                property=canonical,
                value=value,
                unit=units.get(canonical, units.get(prop, UNITS.get(canonical))),
                depth_from_cm=depth_from_cm,
                depth_to_cm=depth_to_cm,
                observed_at=(observed_at_by_property or {}).get(canonical, observed_at),
                source_type=source_type,
                source_id=source_id,
                procedure_id=procedure_id,
                quality_status=quality,
                confidence=confidence_default,
                idempotency_key=identity,
                provenance={
                    **(provenance or {}),
                    "adapter_version": "soil-evidence-adapters.v1",
                    **({"method_code": method} if method else {}),
                },
                supersedes_observation_id=(supersedes_observation_ids or {}).get(canonical),
                supersession_reason=supersession_reason,
            )
        )
    return out
