"""Reconcile local, untrusted meter records with an already computed recommendation."""

from math import fsum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^\S+$")]
Number = Annotated[float, Field(strict=True, ge=0, le=1e10, allow_inf_nan=False)]


class SectorReading(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zone_id: Name
    measurement_id: Name
    meter_id: Name
    calibration_id: Name
    start_angle_deg: Number
    end_angle_deg: Number
    inner_radius_m: Number
    outer_radius_m: Number
    volume_m3: Number


class SectorReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prescription_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    measurements: list[SectorReading] = Field(min_length=1)


def compare_sectors(plan: dict, data: dict) -> dict:
    receipt = SectorReceipt.model_validate(data)
    if (
        plan["status"] != "verified"
        or plan["decision"] != "prescribe"
        or plan["prescription_digest"] != receipt.prescription_digest
    ):
        raise ValueError("unbound or incomplete recommendation")
    readings = {m.zone_id: m for m in receipt.measurements}
    if not (
        len(readings)
        == len(receipt.measurements)
        == len(plan["zones"])
        == len({m.measurement_id for m in receipt.measurements})
    ):
        raise ValueError("missing or duplicate measurement")
    rows = []
    geometry = ("start_angle_deg", "end_angle_deg", "inner_radius_m", "outer_radius_m")
    for zone in plan["zones"]:
        reading = readings.pop(zone["zone_id"], None)
        if reading is None or any(getattr(reading, k) != zone[k] for k in geometry):
            raise ValueError("sector mismatch")
        rows.append(
            {
                **reading.model_dump(),
                "target_m3": zone["target_volume_m3"],
                "difference_m3": reading.volume_m3 - zone["target_volume_m3"],
            }
        )
    measured = fsum(m.volume_m3 for m in receipt.measurements)
    return {
        "verified": False,
        "prescription_digest": receipt.prescription_digest,
        "sectors": rows,
        "volume_m3": measured,
        "difference_m3": measured - plan["prescribed_volume_m3"],
    }
