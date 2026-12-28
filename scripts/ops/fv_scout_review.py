"""Plan a wheat visit and match offline evidence without authorising treatment."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from api.scouting_pins import make_pin

if __package__:
    from .fv_geo import Boundary, _polygon
else:
    from fv_geo import Boundary, _polygon
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from shapely.geometry import Point

Name = Annotated[str, Field(min_length=1)]
Index = Annotated[float, Field(ge=-1, le=1, strict=True)]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Signal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    tenant_id: Name
    field_id: Name
    season_id: Name
    revision: Name
    crop: Literal["wheat"]
    calibration: Name
    scene: Name
    observed: AwareDatetime
    longitude: float = Field(strict=True, ge=-180, le=180)
    latitude: float = Field(strict=True, ge=-90, le=90)
    ndvi: Index
    field_median: Index
    reference_floor: Index
    reference_id: Name
    minimum_drop: float = Field(strict=True, gt=0, le=2)


class Visit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    task_id: Name
    recorded: AwareDatetime
    photo_sha256: Hash
    note: Name
    after: Signal


def review(
    boundary: Boundary, before: Signal, *, visit: Visit | None = None, photo: bytes | None = None
):
    """The owner provides the field snapshot and calibrated reference, not a crop default."""
    if any(
        getattr(before, k) != getattr(boundary, k)
        for k in ("tenant_id", "field_id", "season_id", "revision")
    ):
        raise ValueError("unbound signal")
    if not _polygon(boundary.geometry).covers(Point(before.longitude, before.latitude)):
        raise ValueError("outside field")
    now = datetime.now(UTC)
    if before.observed > now:
        raise ValueError("future observation")
    absolute = before.ndvi < before.reference_floor
    relative = Decimal(str(before.field_median)) - Decimal(str(before.ndvi)) >= Decimal(
        str(before.minimum_drop)
    )
    result = {
        "below_reference": absolute,
        "below_field": relative,
        "state": "no_trigger",
        "persisted": False,
        "verified": False,
    }
    if not absolute and not relative:
        if visit or photo is not None:
            raise ValueError("no open task")
        return result
    key = str(
        uuid5(
            NAMESPACE_URL,
            json.dumps(
                [boundary.model_dump(mode="json"), before.model_dump(mode="json")], sort_keys=True
            ),
        )
    )
    pin = make_pin(
        key,
        boundary.field_id,
        before.latitude,
        before.longitude,
        "other",
        crop="wheat",
        created_at=before.observed.isoformat(),
        note_ar="تحقق من التباين ميدانيًا قبل اعتماد أي تفسير.",
    )
    result.update(
        state="visit_proposed",
        task_id=key,
        pin=pin.to_dict(),
        season_id=before.season_id,
        scene=before.scene,
    )
    if visit is None:
        if photo is not None:
            raise ValueError("unbound photo")
        return result
    after = visit.after
    exclude = {"observed", "ndvi", "field_median", "scene"}
    if visit.task_id != key or before.model_dump(exclude=exclude) != after.model_dump(
        exclude=exclude
    ):
        raise ValueError("visit scope changed")
    if not before.observed <= visit.recorded < after.observed <= now or before.scene == after.scene:
        raise ValueError("invalid timeline")
    if not photo or hashlib.sha256(photo).hexdigest() != visit.photo_sha256:
        raise ValueError("missing or changed attachment")
    result.update(
        state="human_review_required",
        photo_sha256=visit.photo_sha256,
        recorded=visit.recorded.isoformat(),
        note=visit.note,
        after_scene=after.scene,
        ndvi_change=after.ndvi - before.ndvi,
        relative_change=(after.ndvi - after.field_median) - (before.ndvi - before.field_median),
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boundary", required=True, type=Path)
    parser.add_argument("--signal", required=True, type=Path)
    parser.add_argument("--visit", type=Path)
    parser.add_argument("--photo", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            review(
                Boundary.model_validate_json(args.boundary.read_bytes()),
                Signal.model_validate_json(args.signal.read_bytes()),
                visit=Visit.model_validate_json(args.visit.read_bytes()) if args.visit else None,
                photo=args.photo.read_bytes() if args.photo else None,
            ),
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
