"""NUR-04..08. Batch measurements, instrument evidence, hygiene and tray custody.

The caller supplies authenticated people, a transaction clock and an append-only
command history. Only the current projection is kept here. Trays are serialized
per farm by the caller. A substrate observation never becomes a soil lab result,
and an instrument certificate never becomes a field moisture calibration.
"""

from __future__ import annotations

import calendar
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from shared.agronomy.numeric_validation import FiniteNumber, FiniteNumericInput
from shared.nursery.lifecycle import trays_in_transit

# This is a freshness check on evidence, not an agronomic safety threshold.
FRESHNESS = timedelta(hours=24)
DAILY_CHECKS = frozenset({"floor", "door", "cover", "box", "irrigation", "shade"})
REQUIRED_CHECKS = DAILY_CHECKS | {"net", "dibbler"}
Identifier = Annotated[
    str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Evidence = Annotated[
    str, StringConstraints(min_length=1, max_length=512, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Number = Annotated[FiniteNumber, Field(strict=True)]
Count = Annotated[int, Field(strict=True, gt=0)]


def _timestamp(value):
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, str) and "T" in value:
        return _utc(datetime.fromisoformat(value))
    raise ValueError("timestamp_expected")


Timestamp = Annotated[AwareDatetime, BeforeValidator(_timestamp)]


class _Body(FiniteNumericInput):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class Certificate(_Body):
    certificate_id: Identifier


class Calibrate(Certificate):
    device_id: Identifier  # serial of the physical instrument
    channel_id: Identifier | None = None
    parameter: Literal["ec", "ph", "lux", "temperature", "humidity"]
    valid_until: Timestamp
    evidence_ref: Evidence
    standard_ref: Evidence | None = None
    unit: Literal["mS/cm", "pH", "lux", "°C", "%"] | None = None
    reference_value: Number | None = None
    observed_value: Number | None = None
    tolerance: Number | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_reference(self):
        points = self.reference_value, self.observed_value
        details = self.standard_ref, self.unit, self.tolerance, *points
        if all(v is None for v in details):
            return self
        if any(v is None for v in details):
            raise ValueError("calibration_details_incomplete")
        unit, _, low, high = _CHANNELS[self.parameter]
        if self.unit != unit:
            raise ValueError("calibration_unit_mismatch")
        if any(v < low or (high is not None and v > high) for v in points):
            raise ValueError("calibration_out_of_range")
        return self


class Revoke(Certificate):
    evidence_ref: Evidence


class Measure(Certificate):
    sample_id: Identifier
    location: Identifier
    observed_at: Timestamp
    matrix: Literal["coco_peat", "irrigation_water", "canopy", "air"]
    unit: Literal["mS/cm", "pH", "lux", "°C", "%"]
    value: Number
    blank_ec: Number | None = None
    water_parts: Count | None = None  # per one part of substrate
    wait_seconds: Count | None = None
    height_cm: Number | None = Field(default=None, ge=0)
    shade: Literal["none", "white", "black", "reflective", "other"] | None = None
    evidence_ref: Evidence | None = None


class Maintenance(_Body):
    task: Literal["floor", "net", "dibbler", "door", "cover", "box", "shade", "irrigation"]
    action: Literal["plan", "complete", "damage", "repair"]
    evidence_ref: Evidence
    # Declared conditions, not inferences from the calendar or lux value.
    season: Literal["winter", "other"] | None = None
    black_net_under_roof: bool | None = None
    overwatered: bool | None = None
    interval_hours: int | None = Field(default=None, ge=1, le=24)
    interval_months: int | None = Field(default=None, ge=1, le=3)


class Tray(_Body):
    tray_id: Identifier


class TrayUse(Tray):
    max_uses: int = Field(strict=True, ge=1, le=4)
    capacity_cells: Count | None = None


class TrayEvidence(Tray):
    evidence_ref: Evidence


class TrayReturn(TrayEvidence):
    condition: Literal["intact", "damaged"]


class TraySanitize(TrayEvidence):
    method: Identifier


COMMANDS: dict[str, type[BaseModel]] = {
    "calibrate": Calibrate,
    "approve_calibration": Certificate,
    "revoke_calibration": Revoke,
    "measure": Measure,
    "maintenance": Maintenance,
    "tray_use": TrayUse,
    "tray_return": TrayReturn,
    "tray_sanitize": TraySanitize,
    "tray_retire": TrayEvidence,
}


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timezone_required")
    try:
        return value.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("timestamp_out_of_range") from exc


def _instant(value: str) -> datetime:
    return _utc(datetime.fromisoformat(value))


def _calibration(state, kind, body, actor, at):
    records = state.get("calibrations", {})
    cert = records.get(body.certificate_id)
    if kind == "calibrate":
        if cert:
            raise ValueError("certificate_id_used")
        if body.valid_until <= at:
            raise ValueError("invalid_certificate_validity")
        state.setdefault("calibrations", {})[body.certificate_id] = {
            **body.model_dump(mode="json"),
            "status": "pending",
            "created_by": actor,
            "created_at": at.isoformat(),
        }
        return
    if not cert:
        raise ValueError("certificate_unknown")
    if kind == "revoke_calibration":
        if cert["status"] not in ("approved", "pending"):
            raise ValueError("certificate_inactive")
        cert.update(
            status="revoked",
            revoked_by=actor,
            revoked_at=at.isoformat(),
            revocation_ref=body.evidence_ref,
        )
        return
    if cert["status"] != "pending" or not _instant(cert["created_at"]) <= at < _instant(
        cert["valid_until"]
    ):
        raise ValueError("certificate_not_approvable")
    if cert["created_by"].casefold() == actor.casefold():
        raise ValueError("independent_calibration_approval_required")
    # Keep failed checks for review without promoting them. The tolerance is
    # absolute, in the same unit as both values. Decimal preserves the boundary.
    if cert.get("standard_ref") is not None:
        error = abs(Decimal(str(cert["observed_value"])) - Decimal(str(cert["reference_value"])))
        if error > Decimal(str(cert["tolerance"])):
            raise ValueError("calibration_out_of_tolerance")
    for previous in records.values():
        if previous["status"] == "approved" and all(
            previous[key] == cert[key] for key in ("parameter", "device_id", "channel_id")
        ):
            previous.update(status="superseded", superseded_by=cert["certificate_id"])
    cert.update(status="approved", approved_by=actor, approved_at=at.isoformat())


def _valid(cert, moment):
    return bool(
        cert
        and cert["status"] == "approved"
        and _instant(cert["approved_at"]) <= moment < _instant(cert["valid_until"])
    )


# Unit and observation medium are part of the quantity. No solar energy to lux
# conversion. Temperature/humidity use the bounds in core.sensor_intake, without
# importing a platform service into shared or pretending the batch is a field.
_CHANNELS = {
    "ec": ("mS/cm", ("coco_peat", "irrigation_water"), 0, None),
    "ph": ("pH", ("coco_peat", "irrigation_water"), 0, 14),
    "lux": ("lux", ("canopy",), 0, None),
    "temperature": ("°C", ("air",), -20, 60),
    "humidity": ("%", ("air",), 0, 100),
}


def _validated_values(body: Measure, parameter: str) -> dict:
    unit, matrices, low, high = _CHANNELS[parameter]
    if body.unit != unit or body.matrix not in matrices:
        raise ValueError("parameter_matrix_unit_mismatch")
    if body.value < low or (high is not None and body.value > high):
        raise ValueError("measurement_out_of_range")
    if parameter != "lux" and (body.height_cm is not None or body.shade is not None):
        raise ValueError("unexpected_lighting_metadata")
    if body.matrix != "coco_peat":
        if any(v is not None for v in (body.water_parts, body.wait_seconds, body.blank_ec)):
            raise ValueError("unexpected_preparation")
        return {}
    # WorldVeg 18-829 p.31. The blank is the water used for this extraction,
    # measured in the same unit, not an irrigation-water reading.
    if parameter == "ec":
        if body.water_parts != 3 or body.wait_seconds != 900:
            raise ValueError("ec_protocol_required")
        if body.blank_ec is None or not 0 <= body.blank_ec <= body.value:
            raise ValueError("invalid_extraction_blank")
        corrected = Decimal(str(body.value)) - Decimal(str(body.blank_ec))
        return {"corrected_ec": float(corrected), "method": "coco_peat_1_3"}
    if (
        body.blank_ec is not None
        or body.water_parts != 2
        or body.wait_seconds is None
        or not 60 <= body.wait_seconds <= 120
    ):
        raise ValueError("ph_protocol_required")
    return {"method": "coco_peat_1_2"}


def _measure(state, body, actor, at):
    cert = state.get("calibrations", {}).get(body.certificate_id)
    observed = _utc(body.observed_at)
    sown = _instant(state["sown_at"])
    if not sown <= observed <= at:
        raise ValueError("invalid_observation_time")
    if not _valid(cert, observed) or not _valid(cert, at):
        raise ValueError("certificate_not_valid")
    parameter = cert["parameter"]
    values = _validated_values(body, parameter)
    key = "water_" + parameter if body.matrix == "irrigation_water" else parameter
    # The same sweep may record several positions at exactly the same instant.
    # Ordering is per position, not across the entire nursery.
    points = state.get("lux_by_location", {})
    previous = points.get(body.location) if key == "lux" else state.get("measurements", {}).get(key)
    if previous and observed <= _instant(previous["observed_at"]):
        raise ValueError("reading_out_of_order")
    reading = {
        **body.model_dump(mode="json"),
        **values,
        "parameter": parameter,
        "observed_at": observed.isoformat(),
        "age_days": (observed - sown).days,
        "device_id": cert["device_id"],
        "channel_id": cert["channel_id"],
        "actor": actor,
        "at": at.isoformat(),
    }
    readings = state.setdefault("measurements", {})
    if key == "lux":
        points[body.location] = reading
        state["lux_by_location"] = points
    else:
        readings[key] = reading
    if key in ("ec", "ph", "lux") and points:
        sample = readings.get("ec") or readings.get("ph")
        # No fallback to a different bench if the substrate location changes.
        location = sample["location"] if sample else body.location
        if location in points:
            readings["lux"] = points[location]
        else:
            readings.pop("lux", None)


def _maintenance(state, body, actor, at):
    if (body.interval_hours is not None and (body.task, body.action) != ("floor", "complete")) or (
        body.interval_months is not None and (body.task, body.action) != ("net", "complete")
    ):
        raise ValueError("maintenance_interval_mismatch")
    shade_check = body.task == "shade" and body.action == "complete"
    irrigation_check = body.task == "irrigation" and body.action == "complete"
    if (
        shade_check != (body.season is not None)
        or shade_check != (body.black_net_under_roof is not None)
        or irrigation_check != (body.overwatered is not None)
    ):
        raise ValueError("maintenance_condition_mismatch")
    item = dict(state.get("maintenance", {}).get(body.task, {}))
    if body.action == "damage":
        item["damaged"] = True
        item.pop("complete", None)
    if body.action == "repair":
        if not item.get("damaged"):
            raise ValueError("damage_not_recorded")
        item["damaged"] = False
    if body.action == "complete" and item.get("damaged"):
        raise ValueError("repair_required")
    # A plan or repair does not count as a completed hygiene/condition check.
    item[body.action] = {
        "actor": actor,
        "at": at.isoformat(),
        **body.model_dump(mode="json", exclude={"action", "task"}, exclude_none=True),
    }
    state.setdefault("maintenance", {})[body.task] = item


def _tray(state, kind, body, actor, at):
    batch_id = state["batch_id"]
    if body.tray_id in trays_in_transit(state):
        raise ValueError("tray_in_transit")
    item = dict(state.get("trays", {}).get(body.tray_id, {}))
    if kind == "tray_use":
        if item and (item["status"] != "clean" or item["uses"] >= item["max_uses"]):
            raise ValueError("tray_unavailable")
        if item and item["max_uses"] != body.max_uses:
            raise ValueError("tray_lifetime_immutable")
        if body.capacity_cells is not None:
            if item and item.get("capacity_cells") != body.capacity_cells:
                raise ValueError("tray_capacity_immutable")
            item["capacity_cells"] = body.capacity_cells
        item.update(
            status="active", batch_id=batch_id, uses=item.get("uses", 0) + 1, max_uses=body.max_uses
        )
    else:
        if not item or item["batch_id"] != batch_id or item["status"] == "retired":
            raise ValueError("tray_not_controlled")
        if kind == "tray_return":
            if item["status"] != "active":
                raise ValueError("tray_not_active")
            retired = body.condition == "damaged" or item["uses"] >= item["max_uses"]
            item.update(status="retired" if retired else "dirty", condition=body.condition)
        elif kind == "tray_sanitize":
            if item["status"] != "dirty":
                raise ValueError("dirty_return_required")
            item.update(status="clean", method=body.method)
        else:
            item["status"] = "retired"
    item[kind] = {"actor": actor, "at": at.isoformat(), **body.model_dump(mode="json")}
    state.setdefault("trays", {})[body.tray_id] = item


def apply(state: dict, kind: str, body: BaseModel, actor: str, at: datetime) -> None:
    """Apply one validated event within the caller's batch/farm transaction."""
    if type(body) is not COMMANDS.get(kind):
        raise ValueError("invalid_measurement_command")
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("actor_required")
    actor = actor.strip()
    at = _utc(at)
    if not state.get("batch_id") or not state.get("sown_at") or at < _instant(state["sown_at"]):
        raise ValueError("batch_not_sown")
    if kind.startswith("tray_"):
        _tray(state, kind, body, actor, at)
    elif kind == "maintenance":
        _maintenance(state, body, actor, at)
    elif kind == "measure":
        _measure(state, body, actor, at)
    else:
        _calibration(state, kind, body, actor, at)

    # Replacing a revoked reading, repairing a defect or changing trays cannot
    # reinstate a previous QC release. New evidence requires a new review.
    if (
        state.get("released")
        and kind != "calibrate"
        and not (kind == "maintenance" and body.action == "plan")
    ):
        state["released"] = 0


def _net_due(cleaned: datetime, months: int = 3) -> datetime:
    # Calendar months, clipped to month end.
    year, month = divmod(cleaned.month - 1 + months, 12)
    year += cleaned.year
    return cleaned.replace(
        year=year, month=month + 1, day=min(cleaned.day, calendar.monthrange(year, month + 1)[1])
    )


def release_gaps(state: dict, at: datetime) -> list[str]:
    """Recheck at release *and* dispatch, including revocations and elapsed time."""
    at = _utc(at)
    gaps = []
    readings = state.get("measurements", {})
    for key in ("ec", "ph", "lux"):
        row = readings.get(key)
        if not row:
            gaps.append(f"{key}_missing")
            continue
        observed = _instant(row["observed_at"])
        if not timedelta(0) <= at - observed < FRESHNESS:
            gaps.append(f"{key}_stale")
        cert = state.get("calibrations", {}).get(row["certificate_id"])
        if not _valid(cert, observed) or not _valid(cert, at):
            gaps.append(f"{key}_certificate_invalid")
    if (
        "ec" in readings
        and "ph" in readings
        and readings["ec"]["sample_id"] != readings["ph"]["sample_id"]
    ):
        gaps.append("substrate_sample_mismatch")
    if len({readings[k]["location"] for k in ("ec", "ph", "lux") if k in readings}) > 1:
        gaps.append("measurement_location_mismatch")
    checks = state.get("maintenance", {})
    for task in sorted(REQUIRED_CHECKS | checks.keys()):
        item = checks.get(task, {})
        if item.get("damaged"):
            gaps.append(f"{task}_damaged")
        done = item.get("complete")
        if not done:
            gaps.append(f"{task}_unchecked")
            continue
        if task == "irrigation" and done.get("overwatered") is not False:
            gaps.append("irrigation_review_required")
        if task == "shade" and (
            done.get("season") not in {"winter", "other"}
            or type(done.get("black_net_under_roof")) is not bool
            or (done["season"] == "winter" and done["black_net_under_roof"])
        ):
            gaps.append("shade_review_required")
        cleaned = _instant(done["at"])
        if (
            at < cleaned
            or (task in DAILY_CHECKS and at - cleaned >= FRESHNESS)
            or (task == "floor" and at - cleaned >= timedelta(hours=done.get("interval_hours", 24)))
            or (task == "net" and at >= _net_due(cleaned, done.get("interval_months", 3)))
        ):
            gaps.append(f"{task}_overdue")
    capacities = [
        t.get("capacity_cells")
        for t in state.get("trays", {}).values()
        if t["batch_id"] == state.get("batch_id") and t["status"] == "active"
    ]
    if not capacities:
        gaps.append("active_tray_required")
    elif all(capacities) and sum(capacities) < state.get("available", 0):
        gaps.append("tray_capacity_insufficient")
    return gaps
