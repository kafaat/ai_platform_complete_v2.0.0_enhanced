"""The farm's infrastructure register and its as-built records (v320, ADR-0057).

nginx maps ``/api/v1/field-tasks/farms/...`` here (fm_gateway.py). An asset is an identity: a well,
pump, pivot, valve, tank, main line, road or building of one farm. When the platform already
stores it (equipment v23, irrigation rows v168/v171) the asset names that row and the answer shows
the row's own values as they are now; nothing of it is copied. Name, parent, status and geometry
are append-only revisions, and the last one is current.

An as-built version records what was measured on an asset, from an approved inspection evidence
version, against a stored irrigation specification named by id and digest. The comparison is
computed here and stored with the version. If a value differs, the request is refused until it
carries a reason, so a difference is never accepted silently. A quantity nobody measured reads
``as_built_unknown``. ``design_comparison`` says how many measured quantities the design could be
compared on, and ``design_relation`` whether the design is of the asset's own field or nothing
links the two. Recording one changes neither the design nor the register.
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fm_as_built import (
    GEOMETRY_OF_KIND,
    NOT_A_QUANTITY,
    Geometry,
    Measurements,
    compare,
    differences,
    summary,
    unit_errors,
)
from fm_farm_scope import db_refusal, require_farm
from fm_gateway import (
    FIELD_EDIT,
    FIELD_VIEW,
    INSPECTION_REVIEW,
    Caller,
    caller_connection,
    caller_dependency,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

router = APIRouter(prefix="/internal/field-tasks")

# An answer holds the newest revisions and as-built versions up to this many, and says when it cut.
MAX_HISTORY = 100

Kind = Literal["well", "pump", "pivot", "valve", "tank", "main_line", "road", "building"]
Status = Literal["planned", "under_construction", "in_service", "out_of_service", "retired"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]

# A main line, road or building has no row with a writer to name (irrigation_mainlines is
# read and written by no code), so it is described here only. A tank may name a reservoir node.
# reference type -> (farm_assets column, what the owner's row says now).
REFERENCES = {
    "equipment": (
        "equipment_id",
        "SELECT name, type, status FROM equipment WHERE tenant_id=$1::uuid AND equipment_id=$2",
    ),
    "well": (
        "well_id",
        "SELECT name, total_depth_m, pump_setting_depth_m FROM irrigation_wells "
        "WHERE tenant_id=$1::uuid AND id=$2",
    ),
    "pump": (
        "pump_id",
        "SELECT name, pump_type, manufacturer, model FROM irrigation_pumps "
        "WHERE tenant_id=$1::uuid AND id=$2",
    ),
    "machine": (
        "machine_id",
        "SELECT name, machine_type, lifecycle_state FROM irrigation_machines "
        "WHERE tenant_id=$1::uuid AND id=$2",
    ),
    "hydraulic_node": (
        "hydraulic_node_id",
        "SELECT asset_ref, node_type, certification_status FROM irrigation_hydraulic_nodes "
        "WHERE tenant_id=$1::uuid AND id=$2",
    ),
}


# ── requests ────────────────────────────────────────────────────────────────


class Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["equipment", "well", "pump", "machine", "hydraulic_node"]
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,50}$")

    @model_validator(mode="after")
    def _uuid(self):
        if self.type != "equipment":
            UUID(self.id)  # ValueError: a 422, not a database cast error
        return self

    def stored(self):
        return self.id if self.type == "equipment" else UUID(self.id)


class AssetState(BaseModel):
    """The whole current description. Every field is named, so nothing is cleared by omission."""

    model_config = ConfigDict(extra="forbid")
    name: Name
    status: Status
    parent_asset_id: UUID | None
    geometry: Geometry | None  # null: the location is not known
    reason: Reason


class AssetRegister(AssetState):
    client_operation_id: UUID
    kind: Kind
    reference: Reference | None = None


class AssetRevision(AssetState):
    expected_revision: int = Field(ge=1, le=2147483646)


class DesignReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    specification_id: str = Field(min_length=1, max_length=200)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class EvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field_id: str = Field(min_length=1, max_length=50)
    task_id: UUID
    version: int = Field(gt=0, le=2147483647)


class AsBuilt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, le=2147483646)
    design: DesignReference | None  # null: no stored design is known for this asset
    measurements: Measurements = Field(default_factory=dict)
    geometry: Geometry | None = None
    difference_reason: Reason | None = None
    evidence: EvidenceReference

    @model_validator(mode="after")
    def _content(self):
        if not self.measurements and self.geometry is None:
            raise ValueError("an as-built record holds a measurement or a geometry")
        return self


def check_geometry_kind(kind: str, geometry: Geometry | None) -> None:
    if geometry is not None and geometry.type not in GEOMETRY_OF_KIND[kind]:
        raise HTTPException(422, "geometry_type_not_for_this_asset")


def request_digest(farm_id: str, caller: Caller, req: AssetRegister) -> str:
    body = req.model_dump(mode="json", exclude={"client_operation_id"})
    body |= {"farm_id": farm_id, "actor": caller.user_id}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


# ── store ───────────────────────────────────────────────────────────────────


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _dump(model: BaseModel | None) -> str | None:
    return None if model is None else json.dumps(model.model_dump(mode="json"))


async def _check_shape(conn, geometry: Geometry | None) -> None:
    """A polygon that crosses itself has no area to speak of; PostGIS decides."""
    if geometry is not None and not await conn.fetchval(
        "SELECT ST_IsValid(ST_GeomFromGeoJSON($1))", _dump(geometry)
    ):
        raise HTTPException(422, "geometry_not_valid")


def reference_of(row) -> tuple[str, object] | None:
    return next(
        ((name, row[col]) for name, (col, _) in REFERENCES.items() if row[col] is not None), None
    )


_ASSET = """SELECT asset_id, farm_id, kind, equipment_id, well_id, pump_id, machine_id,
                   hydraulic_node_id, registered_by, registered_at
              FROM farm_assets WHERE tenant_id=$1::uuid AND farm_id=$2 AND asset_id=$3"""


async def _load(conn, caller: Caller, farm_id: str, asset_id: UUID) -> dict:
    row = await conn.fetchrow(_ASSET, caller.tenant_id, farm_id, asset_id)
    if row is None:
        raise HTTPException(404, "asset_not_found")
    scope = (caller.tenant_id, farm_id, asset_id)
    revisions = await conn.fetch(
        "SELECT revision, name, parent_asset_id, status, geometry, reason, recorded_by, "
        "recorded_at FROM farm_asset_revisions "
        "WHERE tenant_id=$1::uuid AND farm_id=$2 AND asset_id=$3 ORDER BY revision DESC LIMIT $4",
        *scope,
        MAX_HISTORY + 1,
    )
    versions = await conn.fetch(
        """SELECT b.version, b.design_specification_id, b.design_digest, b.design_relation,
                  b.measurements, b.geometry, b.comparison, b.difference_reason, b.evidence_field_id,
                  b.evidence_task_id, b.evidence_version, b.evidence_digest, b.recorded_by,
                  b.recorded_at,
                  EXISTS (SELECT 1 FROM irrigation_system_specifications d
                            JOIN irrigation_system_specifications n
                              ON n.tenant_id=d.tenant_id AND n.system_id=d.system_id
                             AND n.created_at > d.created_at
                             -- a plan of a field may carry any system_id: it is no asset's design
                             AND (n.specification ? 'asset_id' OR NOT d.specification ? 'asset_id')
                           WHERE d.tenant_id=b.tenant_id
                             AND d.specification_id=b.design_specification_id)
                      AS newer_design_exists
             FROM asset_as_built_versions b
            WHERE b.tenant_id=$1::uuid AND b.farm_id=$2 AND b.asset_id=$3
            ORDER BY b.version DESC LIMIT $4""",
        *scope,
        MAX_HISTORY + 1,
    )
    designs = await conn.fetch(
        """SELECT s.specification_id, s.content_digest AS digest, s.field_id, s.created_at,
                  s.specification
             FROM irrigation_system_specifications s
             JOIN fields f ON f.tenant_id=s.tenant_id AND f.field_id=s.field_id AND f.farm_id=$2
            WHERE s.tenant_id=$1::uuid AND s.system_id=$3::text AND s.specification->>'asset_id'=$3
            ORDER BY s.created_at DESC, s.specification_id LIMIT $4""",
        caller.tenant_id,
        farm_id,
        str(asset_id),
        MAX_HISTORY + 1,
    )
    reference = reference_of(row)
    live = None
    if reference:
        live = await conn.fetchrow(REFERENCES[reference[0]][1], caller.tenant_id, reference[1])
    history = [dict(r) | {"geometry": _json(r["geometry"])} for r in _oldest_first(revisions)]
    current = history[-1]
    return {
        "asset_id": row["asset_id"],
        "farm_id": row["farm_id"],
        "kind": row["kind"],
        "registered_by": row["registered_by"],
        "registered_at": row["registered_at"],
        "reference": reference
        and {
            "type": reference[0],
            "id": str(reference[1]),
            "current": dict(live) if live else None,
        },
        **{k: current[k] for k in ("revision", "name", "parent_asset_id", "status", "geometry")},
        "revisions": history,
        "revisions_truncated": len(revisions) > MAX_HISTORY,
        "designs": [_design_of_asset(d) for d in _oldest_first(designs)],
        "designs_truncated": len(designs) > MAX_HISTORY,
        "as_built": [_version(v) for v in _oldest_first(versions)],
        "as_built_truncated": len(versions) > MAX_HISTORY,
    }


def _oldest_first(newest_first: list) -> list:
    return newest_first[:MAX_HISTORY][::-1]


def _design_of_asset(row) -> dict:
    """A design as the as-built names it, with what it states."""
    said = _json(row["specification"])
    return {
        "design": {"specification_id": row["specification_id"], "digest": row["digest"]},
        "field_id": row["field_id"],
        "quantities": {k: v for k, v in said.items() if k not in NOT_A_QUANTITY},
        "source_reference": said["source_reference"],
        "observed_at": said["observed_at"],
        "recorded_at": row["created_at"],
    }


def _version(row) -> dict:
    parsed = {k: _json(row[k]) for k in ("measurements", "geometry", "comparison")}
    has_design = row["design_specification_id"] is not None
    return (
        dict(row)
        | parsed
        | {"design_comparison": summary(parsed["comparison"], has_design=has_design)}
    )


def _numbered(history: list[dict], key: str, number: int) -> dict | None:
    """The entry with this number, or None when it is older than the answer goes back."""
    return next((entry for entry in history if entry[key] == number), None)


async def _insert_revision(conn, caller: Caller, farm_id: str, asset_id, revision: int, req):
    await conn.execute(
        """INSERT INTO farm_asset_revisions
            (tenant_id, farm_id, asset_id, revision, name, parent_asset_id, status, geometry,
             reason, recorded_by)
           VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10)""",
        caller.tenant_id,
        farm_id,
        asset_id,
        revision,
        req.name,
        req.parent_asset_id,
        req.status,
        _dump(req.geometry),
        req.reason,
        caller.user_id,
    )


async def _register(conn, caller: Caller, farm_id: str, req: AssetRegister) -> dict:
    await require_farm(conn, caller, farm_id, write=True)
    digest = request_digest(farm_id, caller, req)
    # The lock v320's guards take too: one register change at a time in the tenant.
    await _lock(conn, caller)
    prior = await conn.fetchrow(
        "SELECT asset_id, request_digest FROM farm_assets "
        "WHERE tenant_id=$1::uuid AND client_operation_id=$2",
        caller.tenant_id,
        req.client_operation_id,
    )
    if prior is not None:
        if str(prior["request_digest"]) != digest:
            raise HTTPException(409, "client_operation_id_reused_with_another_request")
        return await _load(conn, caller, farm_id, prior["asset_id"])
    check_geometry_kind(req.kind, req.geometry)
    await _check_shape(conn, req.geometry)
    refs = dict.fromkeys(REFERENCES)
    if req.reference is not None:
        refs[req.reference.type] = req.reference.stored()
    asset_id = await conn.fetchval(
        """INSERT INTO farm_assets
            (tenant_id, farm_id, kind, equipment_id, well_id, pump_id, machine_id,
             hydraulic_node_id, client_operation_id, request_digest, registered_by)
           VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) RETURNING asset_id""",
        caller.tenant_id,
        farm_id,
        req.kind,
        *refs.values(),
        req.client_operation_id,
        digest,
        caller.user_id,
    )
    await _insert_revision(conn, caller, farm_id, asset_id, 1, req)
    return await _load(conn, caller, farm_id, asset_id)


async def _lock(conn, caller: Caller) -> None:
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"farm-assets:{caller.tenant_id}"
    )


def same_revision(stored: dict | None, req: AssetRevision, caller: Caller) -> bool:
    return stored is not None and (
        stored["recorded_by"],
        stored["name"],
        stored["status"],
        stored["parent_asset_id"],
        stored["geometry"],
        stored["reason"],
    ) == (
        caller.user_id,
        req.name,
        req.status,
        req.parent_asset_id,
        req.geometry and req.geometry.model_dump(mode="json"),
        req.reason,
    )


async def _revise(conn, caller: Caller, farm_id: str, asset_id: UUID, req: AssetRevision) -> dict:
    await require_farm(conn, caller, farm_id, write=True)
    await _lock(conn, caller)
    asset = await _load(conn, caller, farm_id, asset_id)
    if req.expected_revision != asset["revision"]:
        if same_revision(
            _numbered(asset["revisions"], "revision", req.expected_revision + 1), req, caller
        ):
            return asset
        raise HTTPException(409, "asset_revision_conflict")
    check_geometry_kind(asset["kind"], req.geometry)
    await _check_shape(conn, req.geometry)
    await _insert_revision(conn, caller, farm_id, asset_id, asset["revision"] + 1, req)
    return await _load(conn, caller, farm_id, asset_id)


def same_as_built(stored: dict | None, req: AsBuilt, caller: Caller) -> bool:
    design = (req.design.specification_id, req.design.digest) if req.design else (None, None)
    return stored is not None and (
        stored["recorded_by"],
        (stored["design_specification_id"], stored["design_digest"]),
        stored["measurements"],
        stored["geometry"],
        stored["difference_reason"],
        (stored["evidence_field_id"], stored["evidence_task_id"], stored["evidence_version"]),
    ) == (
        caller.user_id,
        design,
        {k: m.model_dump(mode="json") for k, m in req.measurements.items()},
        req.geometry and req.geometry.model_dump(mode="json"),
        req.difference_reason,
        (req.evidence.field_id, req.evidence.task_id, req.evidence.version),
    )


async def _design(
    conn, caller: Caller, farm_id: str, asset_id: UUID, reference: DesignReference | None
):
    """The named specification, if it is for a field of this farm and not for another asset."""
    if reference is None:
        return None
    row = await conn.fetchrow(
        "SELECT s.specification, s.content_digest FROM irrigation_system_specifications s "
        "JOIN fields f ON f.tenant_id=s.tenant_id AND f.field_id=s.field_id "
        "WHERE s.tenant_id=$1::uuid AND s.specification_id=$2 AND f.farm_id=$3",
        caller.tenant_id,
        reference.specification_id,
        farm_id,
    )
    if row is None:
        raise HTTPException(404, "design_not_found")
    if row["content_digest"] != reference.digest:
        raise HTTPException(409, "design_reference_mismatch")
    design = _json(row["specification"])
    if design.get("asset_id") not in (None, str(asset_id)):
        raise HTTPException(422, "design_not_for_asset")
    return design


async def _record(conn, caller: Caller, farm_id: str, asset_id: UUID, req: AsBuilt) -> dict:
    await require_farm(conn, caller, farm_id, write=True)
    await _lock(conn, caller)
    asset = await _load(conn, caller, farm_id, asset_id)
    recorded = asset["as_built"]
    version = recorded[-1]["version"] if recorded else 0
    if req.expected_version != version:
        if same_as_built(_numbered(recorded, "version", req.expected_version + 1), req, caller):
            return asset
        raise HTTPException(409, "as_built_version_conflict")
    check_geometry_kind(asset["kind"], req.geometry)
    await _check_shape(conn, req.geometry)
    design = await _design(conn, caller, farm_id, asset_id, req.design)
    wrong_units = unit_errors(design, req.measurements)
    if wrong_units:
        raise HTTPException(422, {"code": "measurement_unit", "keys": wrong_units})
    geometry = req.geometry and req.geometry.model_dump(mode="json")
    comparison = compare(design, req.measurements, geometry, asset["geometry"])
    found = differences(comparison)
    if found and req.difference_reason is None:
        raise HTTPException(422, {"code": "difference_reason_required", "differences": found})
    digest = await conn.fetchval(
        "SELECT digest FROM inspection_evidence_versions "
        "WHERE tenant_id=$1::uuid AND field_id=$2 AND task_id=$3 AND version=$4",
        caller.tenant_id,
        req.evidence.field_id,
        req.evidence.task_id,
        req.evidence.version,
    )
    if digest is None:
        raise HTTPException(404, "inspection_evidence_not_found")
    await conn.execute(
        """INSERT INTO asset_as_built_versions
            (tenant_id, farm_id, asset_id, version, design_specification_id, design_digest,
             measurements, geometry, comparison, difference_reason, evidence_field_id,
             evidence_task_id, evidence_version, evidence_digest, recorded_by)
           VALUES ($1::uuid,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9::jsonb,$10,$11,$12,$13,$14,$15)""",
        caller.tenant_id,
        farm_id,
        asset_id,
        version + 1,
        req.design and req.design.specification_id,
        req.design and req.design.digest,
        json.dumps({k: m.model_dump(mode="json") for k, m in req.measurements.items()}),
        geometry and json.dumps(geometry),
        json.dumps(comparison),
        req.difference_reason,
        req.evidence.field_id,
        req.evidence.task_id,
        req.evidence.version,
        digest,
        caller.user_id,
    )
    return await _load(conn, caller, farm_id, asset_id)


# ── routes ──────────────────────────────────────────────────────────────────


@router.post("/farms/{farm_id}/assets")
async def register_asset(
    farm_id: str, req: AssetRegister, caller: Caller = Depends(caller_dependency(FIELD_EDIT))
):
    try:
        async with caller_connection(caller) as conn:
            return await _register(conn, caller, farm_id, req)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a named refusal, or the documented 503
        raise db_refusal(exc) from exc


@router.get("/farms/{farm_id}/assets")
async def list_assets(
    farm_id: str,
    kind: Kind | None = None,
    status: Status | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    caller: Caller = Depends(caller_dependency(FIELD_VIEW)),
):
    try:
        async with caller_connection(caller) as conn:
            await require_farm(conn, caller, farm_id)
            rows = await conn.fetch(
                """SELECT a.asset_id, a.kind, r.revision, r.name, r.parent_asset_id, r.status,
                          r.geometry,
                          (SELECT max(b.version) FROM asset_as_built_versions b
                            WHERE b.tenant_id=a.tenant_id AND b.farm_id=a.farm_id
                              AND b.asset_id=a.asset_id) AS as_built_version
                     FROM farm_assets a
                     JOIN LATERAL (
                         SELECT v.revision, v.name, v.parent_asset_id, v.status, v.geometry
                           FROM farm_asset_revisions v
                          WHERE v.tenant_id=a.tenant_id AND v.farm_id=a.farm_id
                            AND v.asset_id=a.asset_id
                          ORDER BY v.revision DESC LIMIT 1) r ON true
                    WHERE a.tenant_id=$1::uuid AND a.farm_id=$2
                      AND ($3::text IS NULL OR a.kind=$3) AND ($4::text IS NULL OR r.status=$4)
                    ORDER BY a.kind, r.name, a.asset_id LIMIT $5""",
                caller.tenant_id,
                farm_id,
                kind,
                status,
                limit + 1,
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise db_refusal(exc) from exc
    return {
        "assets": [dict(r) | {"geometry": _json(r["geometry"])} for r in rows[:limit]],
        "truncated": len(rows) > limit,
    }


@router.get("/farms/{farm_id}/assets/{asset_id}")
async def read_asset(
    farm_id: str, asset_id: UUID, caller: Caller = Depends(caller_dependency(FIELD_VIEW))
):
    """The asset, the referenced row as it is now, and its newest revisions and as-built versions."""
    try:
        async with caller_connection(caller) as conn:
            await require_farm(conn, caller, farm_id)
            return await _load(conn, caller, farm_id, asset_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise db_refusal(exc) from exc


@router.post("/farms/{farm_id}/assets/{asset_id}/revisions")
async def revise_asset(
    farm_id: str,
    asset_id: UUID,
    req: AssetRevision,
    caller: Caller = Depends(caller_dependency(FIELD_EDIT)),
):
    try:
        async with caller_connection(caller) as conn:
            return await _revise(conn, caller, farm_id, asset_id, req)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise db_refusal(exc) from exc


@router.post("/farms/{farm_id}/assets/{asset_id}/as-built")
async def record_as_built(
    farm_id: str,
    asset_id: UUID,
    req: AsBuilt,
    caller: Caller = Depends(caller_dependency(INSPECTION_REVIEW)),
):
    try:
        async with caller_connection(caller) as conn:
            return await _record(conn, caller, farm_id, asset_id, req)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise db_refusal(exc) from exc
