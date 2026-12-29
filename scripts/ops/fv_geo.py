"""Offline PA-003 review. The field registry must come from the authorised owner.

Only the overlay is recorded locally. Original records remain immutable. A local
operator acknowledgement cannot authorise writes to the production field ledger.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import sqlite3
import uuid
from datetime import UTC, datetime
from statistics import fmean, median

from api.pivot_geometry import PivotSpec, generate_pivot_polygon
from api.yield_map_ingestion import YieldMapIngestRequest, parse_yield_map
from core.spatial.pipeline import polygon_area_ha
from pydantic import BaseModel, ConfigDict, Field
from shapely.geometry import Point, mapping, shape


class Boundary(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    tenant_id: str = Field(min_length=1)
    field_id: str = Field(min_length=1)
    season_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    geometry: dict


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _polygon(value):
    if set(value) != {"type", "coordinates"} or value["type"] not in ("Polygon", "MultiPolygon"):
        raise ValueError("EPSG:4326 polygon geometry required")
    polygons = [value["coordinates"]] if value["type"] == "Polygon" else value["coordinates"]
    for polygon in polygons:
        for ring in polygon:
            if len(ring) < 4 or ring[0] != ring[-1]:
                raise ValueError("open boundary")
            for lon, lat in ring:
                if (
                    isinstance(lon, bool)
                    or isinstance(lat, bool)
                    or not (-180 <= lon <= 180 and -90 <= lat <= 90)
                ):
                    raise ValueError("bad coordinates")
    geom = shape(value)
    if not geom.is_valid or geom.is_empty or geom.bounds[2] - geom.bounds[0] > 180:
        raise ValueError("invalid or antimeridian geometry")
    return geom


def _area(geom):
    if geom.geom_type == "Polygon":
        return polygon_area_ha(list(geom.exterior.coords)) - sum(
            polygon_area_ha(list(r.coords)) for r in geom.interiors
        )
    return sum(_area(part) for part in getattr(geom, "geoms", ()))


def _accuracy(source):
    raw = source.get("accuracy_m", 0)
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError("invalid GPS accuracy")
    radius = float(raw)
    if not math.isfinite(radius) or radius < 0:
        raise ValueError("invalid GPS accuracy")
    return radius


class HarvestReview:
    """One season group, one scoped authorised boundary snapshot, one harvest import."""

    def __init__(self, *, tenant_id: str, original_field: str, registry: list, request: dict):
        self.tenant = tenant_id
        self.original = original_field
        self.source = YieldMapIngestRequest.model_validate(copy.deepcopy(request))
        self.batch = parse_yield_map(self.source)
        expected = {
            "tenant_id": tenant_id,
            "field_id": original_field,
            "season_id": self.source.season_id,
        }
        if set(self.source.column_mapping.model_dump().values()).intersection(
            {*expected, "accuracy_m"}
        ):
            raise ValueError("reserved scope column")
        for attributes in [self.source.metadata, *(r.attributes for r in self.batch.records)]:
            if any(attributes.get(k, v) != v for k, v in expected.items()):
                raise ValueError("source scope mismatch")
        self.fields = {}
        self.shapes = {}
        for raw in registry:
            field = Boundary.model_validate(copy.deepcopy(raw))
            if field.tenant_id != tenant_id or field.field_id in self.fields:
                raise ValueError("foreign or duplicate registry entry")
            self.fields[field.field_id] = field
            self.shapes[field.field_id] = _polygon(field.geometry)
        if (
            original_field not in self.fields
            or self.fields[original_field].season_id != self.source.season_id
        ):
            raise ValueError("unknown source field or season")

    def assignments(self):
        batch_radius = _accuracy(self.source.metadata)
        for row in self.batch.records:
            point = Point(row.longitude, row.latitude)
            # Conservative angular envelope for a reported GPS radius. A fix
            # touching a boundary (including a hole) cannot select a field.
            radius = max(batch_radius, _accuracy(row.attributes))
            latitude = abs(row.latitude) + radius / 110000
            margin = (
                radius / (110000 * math.cos(math.radians(latitude))) if latitude < 90 else math.inf
            )
            hits = [key for key, geom in self.shapes.items() if geom.distance(point) <= margin]
            uncertain = abs(row.longitude) + margin >= 180 or any(
                self.shapes[k].boundary.distance(point) <= margin for k in hits
            )
            destination = hits[0] if len(hits) == 1 and not uncertain else None
            if destination is None:
                status = "ambiguous" if hits else "outside"
            else:
                status = "retain" if destination == self.original else "move"
            yield (
                row,
                {
                    "record_id": row.source_record_id,
                    "record_sha256": row.record_sha256,
                    "destination": destination,
                    "status": status,
                },
            )

    def _summary(self, assignments=None):
        values = {key: [] for key in self.fields}
        pending = dict.fromkeys(self.fields, 0)
        for i, row in enumerate(self.batch.records):
            key = self.original if assignments is None else assignments[i]["destination"]
            if row.yield_kg_ha:
                values[key].append(row.yield_kg_ha)
            else:
                pending[key] += 1
        return {
            key: {
                "measured_points": len(points),
                "pending_zero": pending[key],
                "point_mean_kg_ha": fmean(points) if points else None,
            }
            for key, points in values.items()
        }

    def preview(self):
        plan = {
            "version": 2,
            "status": "preview_only",
            "tenant_id": self.tenant,
            "original_field": self.original,
            "source_sha256": self.batch.source_sha256,
            "parser": self.batch.parser_version,
            "request_sha256": _digest(self.source.model_dump(mode="json")),
            "fields": {
                key: {
                    "revision": f.revision,
                    "season_id": f.season_id,
                    "geometry_sha256": _digest(f.geometry),
                }
                for key, f in self.fields.items()
            },
            "assignments": [decision for _, decision in self.assignments()],
        }
        plan["blocked"] = any(not d["destination"] for d in plan["assignments"])
        plan["before"] = self._summary()
        plan["proposed"] = None if plan["blocked"] else self._summary(plan["assignments"])
        plan["preview_sha256"] = _digest(plan)
        return plan

    def review(self, db: sqlite3.Connection, *, expected: str, operator: str, reason: str):
        """Recheck snapshot at confirmation. Serialize concurrent attempts on one batch."""
        plan = self.preview()
        if expected != plan["preview_sha256"] or plan["blocked"]:
            raise ValueError("stale or unresolved preview")
        if (
            not operator.strip()
            or not reason.strip()
            or not any(d["status"] == "move" for d in plan["assignments"])
        ):
            raise ValueError("a move, reviewer and reason are required")
        audit = {"plan": plan, "operator": operator, "reason": reason, "production_applied": False}
        key = _digest([self.tenant, self.batch.source_sha256])
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS fv_reviews (batch TEXT PRIMARY KEY, receipt TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS fv_withdrawals (batch TEXT PRIMARY KEY, receipt TEXT NOT NULL)"
            )
            if db.execute("SELECT 1 FROM fv_withdrawals WHERE batch=?", (key,)).fetchone():
                raise ValueError("review already withdrawn")
            prior = db.execute("SELECT receipt FROM fv_reviews WHERE batch=?", (key,)).fetchone()
            if prior:
                receipt = json.loads(prior[0])
                if receipt["audit"] != audit:
                    raise ValueError("batch already reviewed differently")
                return {**receipt, "replayed": True}
            receipt = {"audit": audit, "at": datetime.now(UTC).isoformat()}
            db.execute("INSERT INTO fv_reviews VALUES (?,?)", (key, _json(receipt)))
            return {**receipt, "replayed": False}

    def withdraw(self, db: sqlite3.Connection, *, expected: str, operator: str, reason: str):
        """Append a compensating local receipt. Never erase or reactivate a review."""
        plan = self.preview()
        if expected != plan["preview_sha256"] or not operator.strip() or not reason.strip():
            raise ValueError("current preview, operator and reason required")
        key = _digest([self.tenant, self.batch.source_sha256])
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fv_reviews'"
            ).fetchone():
                raise ValueError("no matching review")
            row = db.execute("SELECT receipt FROM fv_reviews WHERE batch=?", (key,)).fetchone()
            if not row or json.loads(row[0])["audit"]["plan"] != plan:
                raise ValueError("no matching review")
            audit = {
                "operator": operator,
                "reason": reason,
                "preview_sha256": expected,
                "review_sha256": _digest(json.loads(row[0])),
                "restored": plan["before"],
                "original_field": self.original,
                "production_applied": False,
            }
            prior = db.execute(
                "SELECT receipt FROM fv_withdrawals WHERE batch=?", (key,)
            ).fetchone()
            if prior:
                receipt = json.loads(prior[0])
                if receipt["audit"] != audit:
                    raise ValueError("already withdrawn differently")
                return {**receipt, "replayed": True}
            receipt = {"audit": audit, "at": datetime.now(UTC).isoformat()}
            db.execute("INSERT INTO fv_withdrawals VALUES (?,?)", (key, _json(receipt)))
            return {**receipt, "replayed": False}

    def report(self, field_id: str, *, region=None, pivot=None, scout_below=None):
        """Preview only. Samples have no swath footprint, so no yield total or area weighting."""
        if field_id not in self.fields or (region is None) == (pivot is None):
            raise ValueError("authorised field and exactly one geometry required")
        if pivot is not None:
            region = generate_pivot_polygon(PivotSpec(**pivot))
        clipped = self.shapes[field_id].intersection(_polygon(region))
        if clipped.area <= 0:
            raise ValueError("no field overlap")
        if scout_below is not None and (
            isinstance(scout_below, bool) or not math.isfinite(scout_below) or scout_below <= 0
        ):
            raise ValueError("positive scouting threshold required")
        measurements = []
        weakest = None
        pending = unresolved = 0
        for row, decision in self.assignments():
            if not clipped.covers(Point(row.longitude, row.latitude)):
                continue
            if decision["destination"] != field_id:
                unresolved += 1
            elif row.yield_kg_ha == 0:
                pending += 1
            else:
                measurements.append(row.yield_kg_ha)
                if (
                    scout_below is not None
                    and row.yield_kg_ha < scout_below
                    and (weakest is None or row.yield_kg_ha < weakest.yield_kg_ha)
                ):
                    weakest = row
        plan = self.preview()
        draft = None
        if weakest is not None and not plan["blocked"] and field_id == self.original:
            from api.scouting_pins import make_pin

            key = _digest([plan["preview_sha256"], weakest.record_sha256, scout_below])
            pin = make_pin(
                str(uuid.uuid5(uuid.NAMESPACE_URL, "urn:sahool:fv-scout:" + key)),
                field_id,
                weakest.latitude,
                weakest.longitude,
                "other",
                note_ar=f"راجع قياس الحصاد الأدنى {weakest.yield_kg_ha:g} كجم/هكتار ومعايرة المعدة قبل التشخيص.",
            )
            draft = {
                "pin": pin.to_dict(),
                "persisted": False,
                "threshold_kg_ha": scout_below,
                "source_record_id": weakest.source_record_id,
            }
        return {
            "status": "preview_only",
            "preview_sha256": plan["preview_sha256"],
            "scout_draft": draft,
            "field_id": field_id,
            "season_id": self.fields[field_id].season_id,
            "boundary_revision": self.fields[field_id].revision,
            "geometry": mapping(clipped),
            "approx_area_ha": round(_area(clipped), 2),
            "excluded_ambiguous": unresolved,
            "pending_zero": pending,
            "measured_points": len(measurements),
            "point_mean_kg_ha": fmean(measurements) if measurements else None,
            "point_median_kg_ha": median(measurements) if measurements else None,
            "measured_area_ha": None,
        }
