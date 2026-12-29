"""Plan a wheat visit and match offline evidence without authorising treatment."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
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
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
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


def _comparison_basis(signal: Signal) -> dict:
    """Expose the actual scene and both references even when no task is opened."""
    return {
        "metric": "NDVI",
        "unit": "1",
        "scene": signal.scene,
        "observed": signal.observed.isoformat(),
        "season_id": signal.season_id,
        "boundary_revision": signal.revision,
        "calibration": signal.calibration,
        "ndvi": signal.ndvi,
        "reference_id": signal.reference_id,
        "reference_floor": signal.reference_floor,
        "field_median": signal.field_median,
        "minimum_drop": signal.minimum_drop,
        "below_reference": signal.ndvi < signal.reference_floor,
        "below_field": Decimal(str(signal.field_median)) - Decimal(str(signal.ndvi))
        >= Decimal(str(signal.minimum_drop)),
        "diagnosis": None,
    }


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
    basis = _comparison_basis(before)
    absolute, relative = basis["below_reference"], basis["below_field"]
    result = {
        "comparison_basis": basis,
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
        follow_up_basis=_comparison_basis(after),
        ndvi_change=after.ndvi - before.ndvi,
        relative_change=(after.ndvi - after.field_median) - (before.ndvi - before.field_median),
    )
    return result


class Observation(BaseModel):
    """Instrument observation at the task point, with explicit units and depth."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    quantity: Literal["soil_water", "soil_ec", "soil_temperature"]
    unit: Literal["%VWC", "dS/m", "degC"]
    value: float = Field(strict=True)
    depth_cm: float = Field(strict=True, gt=0, le=1000)
    instrument: Name
    calibration: Name

    @model_validator(mode="after")
    def check_units(self):
        if (
            self.unit
            != {"soil_water": "%VWC", "soil_ec": "dS/m", "soil_temperature": "degC"}[self.quantity]
        ):
            raise ValueError("measurement unit mismatch")
        # What no soil can be, not what a field should be: a slipped decimal or a wrong channel.
        least, most = {"soil_water": (0, 100), "soil_ec": (0, 300), "soil_temperature": (-60, 80)}[
            self.quantity
        ]
        if not least <= self.value <= most:
            raise ValueError("invalid measurement")
        return self


class Capture(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    task_id: Name
    recorded: AwareDatetime
    photo_sha256: Hash
    note: Name
    observations: list[Observation] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct(self):
        if len({(o.quantity, o.depth_cm, o.instrument) for o in self.observations}) != len(
            self.observations
        ):
            raise ValueError("duplicate observation")
        return self


def offline_visit(
    db: sqlite3.Connection,
    boundary: Boundary,
    before: Signal,
    *,
    capture: Capture | None = None,
    photo: bytes | None = None,
    after: Signal | None = None,
):
    """Dedicated, operator-local SQLite. Never uploads or approves a visit.

    Capture is immutable per task. Retry with the identical payload or re-open
    by supplying the original boundary and signal. An after-scene is reviewed
    on demand. A changed input can never reuse an old comparison.
    """
    proposal = review(boundary, before)
    if "task_id" not in proposal or (capture is None) != (photo is None):
        raise ValueError("expected an open task and a complete capture")
    task = proposal["task_id"]

    def validate(c, image):
        if c.task_id != task or not before.observed <= c.recorded <= datetime.now(UTC):
            raise ValueError("wrong task or capture time")
        if not image or hashlib.sha256(image).hexdigest() != c.photo_sha256:
            raise ValueError("changed attachment")
        return json.dumps(c.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)

    if db.in_transaction or getattr(db, "autocommit", None) is True:
        raise ValueError("dedicated connection required")
    if capture is not None:
        payload = validate(capture, photo)
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS fv_scout_capture(task TEXT PRIMARY KEY, payload TEXT NOT NULL, image BLOB NOT NULL, digest TEXT NOT NULL)"
        )
        if capture is not None:
            digest = hashlib.sha256(payload.encode()).hexdigest()
            db.execute(
                "INSERT INTO fv_scout_capture VALUES (?,?,?,?) ON CONFLICT(task) DO NOTHING",
                (task, payload, photo, digest),
            )
        row = db.execute(
            "SELECT payload,image,digest FROM fv_scout_capture WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            raise ValueError("no local capture for task")
        saved, image, fingerprint = row
        if capture is not None and saved != payload:
            raise ValueError("conflicting capture")
        restored = Capture.model_validate_json(saved)
        if (
            validate(restored, image) != saved
            or hashlib.sha256(saved.encode()).hexdigest() != fingerprint
        ):
            raise ValueError("corrupt capture")
        if after is None:
            result = dict(proposal, state="awaiting_follow_up")
        else:
            visit = Visit(**restored.model_dump(exclude={"observations"}), after=after)
            result = review(boundary, before, visit=visit, photo=image)
            result["comparison_sha256"] = hashlib.sha256(
                json.dumps([fingerprint, after.model_dump(mode="json")], sort_keys=True).encode()
            ).hexdigest()
        result.update(
            capture=restored.model_dump(mode="json"),
            capture_sha256=fingerprint,
            local_capture_saved=True,
            uploaded=False,
        )
        return result


def _private_journal(path: Path):
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise ValueError("journal requires a private directory")
    try:
        info = path.lstat()
    except FileNotFoundError:
        path.touch(mode=0o600, exist_ok=False)
    else:
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise ValueError("expected a private journal file")
    return sqlite3.connect(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boundary", required=True, type=Path)
    parser.add_argument("--signal", required=True, type=Path)
    parser.add_argument("--visit", type=Path)
    parser.add_argument("--photo", type=Path)
    parser.add_argument(
        "--journal", type=Path, help="Private local SQLite journal, not a server sync"
    )
    parser.add_argument(
        "--capture", type=Path, help="Visit with instrument readings, before a second scene exists"
    )
    parser.add_argument("--after", type=Path, help="Follow-up signal for the stored task")
    args = parser.parse_args()
    if args.journal:
        if args.visit or bool(args.capture) != bool(args.photo):
            parser.error("journal requires --capture and --photo together, or neither")
        os.umask(0o077)
        with closing(_private_journal(args.journal)) as db:
            result = offline_visit(
                db,
                Boundary.model_validate_json(args.boundary.read_bytes()),
                Signal.model_validate_json(args.signal.read_bytes()),
                capture=Capture.model_validate_json(args.capture.read_bytes())
                if args.capture
                else None,
                photo=args.photo.read_bytes() if args.photo else None,
                after=Signal.model_validate_json(args.after.read_bytes()) if args.after else None,
            )
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.capture or args.after:
        parser.error("--journal required")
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
