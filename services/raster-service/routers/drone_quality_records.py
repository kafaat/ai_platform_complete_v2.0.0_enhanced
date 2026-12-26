"""Quality records of drone images (ADR-0061): record, review, withdraw, read.

A person's routes. The author is the verified JWT and nothing else; whether that person holds the
inspector's specialty (``geospatial_quality``), or for a review the lab's (``geospatial_lab_review``),
is decided by the database (v336) from the platform's grants. The image is chosen by its digest, and
everything said about it is copied from what raster stored.

An accepted image is offered to the canonical observation store again, in the transaction that
makes it accepted, as a new revision of the same observation; what ends the acceptance, a
withdrawal or a newer record of the image, offers a further one that says so (``_offer``, ``_end``).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date
from typing import Annotated
from uuid import UUID

import asyncpg
import drone_quality
import follow_up_runtime as runtime
import object_store
import observation_transaction as outbox
import rasterio
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator
from raster_available_dates import utc_day
from raster_indices_evidence import refusal_reasons
from raster_pixel_processing import _ground_pixel_size_m

from routers.follow_up import FieldId, authorize_follow_up_field
from shared.security.gateway_deps import VerifiedIdentity, signed_identity

router = APIRouter()
logger = logging.getLogger("raster-service")


def _text(shortest: int, longest: int):
    """Text PostgreSQL can hold: it has no NUL character."""
    return StringConstraints(
        strip_whitespace=True, min_length=shortest, max_length=longest, pattern=r"^[^\x00]*$"
    )


Text = Annotated[str, _text(10, 2000)]
Reference = Annotated[str, _text(5, 2000)]
Name = Annotated[str, _text(1, 200)]


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passed: StrictBool
    finding: Annotated[str, _text(3, 500)]


class Checks(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cloud_and_shadow: Finding
    spatial_resolution: Finding
    calibration: Finding
    georeferencing: Finding
    spectral_bands: Finding


class Inspection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: Name
    capture_date: date
    scene_id: Name
    # What the inspector looked at; compared with the stored bytes, never stored as claimed.
    product_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    checks: Checks
    passed: StrictBool
    justification: Text
    evidence: Reference

    @model_validator(mode="after")
    def _a_failed_check_fails_the_image(self):
        if self.passed and not all(finding.passed for _, finding in self.checks):
            raise ValueError("a failed check cannot be recorded as a passed image")
        return self


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passed: StrictBool
    justification: Text
    evidence: Reference


class Withdrawal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    justification: Text


def verified_person(request: Request) -> VerifiedIdentity:
    """The signed caller. The gateway's headers never stand in for it, in any environment."""
    person = signed_identity(request)
    if person is None:
        raise HTTPException(401, "verified_person_required")
    try:
        tenant = str(UUID(person.tenant_id))
    except ValueError as exc:
        raise HTTPException(401, "verified_person_required") from exc
    if not person.user_id:
        raise HTTPException(401, "verified_person_required")
    if (request.headers.get("x-tenant-id") or tenant).strip().lower() != tenant:
        raise HTTPException(403, "tenant_header_mismatch")
    return VerifiedIdentity(person.user_id, person.role, tenant, True)


Person = Annotated[VerifiedIdentity, Depends(verified_person)]

# The drone images stored for one field, index and day, with what raster measured of each.
_IMAGES = """
SELECT a.id, a.cog_uri, a.scene_id, a.geometry_revision, a.field_geometry_hash,
       a.provenance #>> '{field_coverage,valid_pixel_ratio}' AS field_valid_ratio,
       ST_Area(ST_SetSRID(ST_GeomFromGeoJSON(h.geometry::text), 4326)::geography) AS field_area_m2
  FROM raster_assets a
  LEFT JOIN field_geometry_history h
    ON h.tenant_id = a.tenant_id AND h.field_id = a.field_id AND h.revision = a.geometry_revision
 WHERE a.tenant_id = $1::uuid AND a.field_id = $2 AND a.index_name = $3
   AND a.acquisition_date = $4 AND a.scene_id = $5 AND a.asset_status = 'ready'
   AND a.satellite = 'drone_orthomosaic' AND NULLIF(a.cog_uri, '') IS NOT NULL
 ORDER BY a.id DESC LIMIT 10
"""
_RECORD = """
INSERT INTO drone_quality_events
    (tenant_id, field_id, record_event, actor_user_id, recorded_at, passed, justification, evidence,
     checks, image_source, scene_id, index_name, capture_date, geometry_revision,
     field_geometry_hash, product_uri, product_sha256, field_area_m2, field_valid_ratio,
     pixel_width_m, pixel_height_m, reference_system)
SELECT a.tenant_id, a.field_id, 'recorded', $2, now(), $3, $4, $5, $6::jsonb,
       a.satellite, a.scene_id, a.index_name, a.acquisition_date, a.geometry_revision,
       a.field_geometry_hash, a.cog_uri, $7, $8, $9, $12, $13, $14
  FROM raster_assets a
 WHERE a.id = $10 AND a.tenant_id = $1::uuid AND a.cog_uri = $11 AND a.asset_status = 'ready'
RETURNING event_id::text AS record_id, recorded_at, actor_user_id
"""
_FOLLOWING = """
INSERT INTO drone_quality_events (tenant_id, field_id, record_event, record_id, actor_user_id,
                                  recorded_at, passed, justification, evidence)
VALUES ($1::uuid, $2, $3, $4::uuid, $5, now(), $6, $7, $8)
RETURNING record_id::text AS record_id, recorded_at, actor_user_id
"""
_EVENTS = """
SELECT e.event_id::text AS event_id, e.record_event, e.record_id::text AS record_id, e.actor_user_id,
       e.authority_event_seq, e.recorded_at, e.passed, e.justification, e.evidence,
       e.checks::text AS checks, e.image_source, e.scene_id, e.geometry_revision, e.product_sha256,
       e.field_area_m2, e.field_valid_ratio, e.pixel_width_m, e.pixel_height_m, e.reference_system
  FROM drone_quality_events r
  JOIN drone_quality_events e ON e.tenant_id = r.tenant_id
   AND (e.event_id = r.event_id OR e.record_id = r.event_id)
 WHERE r.tenant_id = $1::uuid AND r.field_id = $2 AND r.record_event = 'recorded'
   AND r.index_name = $3 AND r.capture_date = $4 AND r.scene_id = $5
 ORDER BY e.event_seq
"""


# The image a record is of, and the stored product it was published as.
_RECORDED = """
SELECT product_uri, index_name, capture_date::text AS day FROM drone_quality_events
 WHERE tenant_id = $1::uuid AND field_id = $2 AND event_id = $3::uuid AND record_event = 'recorded'
"""
_PRODUCT = """
SELECT cog_uri AS cog_url, field_id, index_name AS index, acquisition_date::text AS acquisition_date,
       scene_id, geometry_revision, field_geometry_hash, product_identity_key,
       satellite AS source_format,
       provenance::text AS provenance
  FROM raster_assets
 WHERE tenant_id = $1::uuid AND field_id = $2 AND cog_uri = $3 AND index_name = $4
   AND acquisition_date::text = $5 AND asset_status = 'ready'
 ORDER BY id DESC LIMIT 1
"""
# What was offered for accepted records and not ended yet: of one record, or of all an image has.
_OFFERED = """
SELECT o.payload::text FROM raster_observation_outbox o
  JOIN drone_quality_events r
    ON r.tenant_id = o.tenant_id AND r.field_id = o.field_id AND r.record_event = 'recorded'
   AND o.payload ->> 'qa_mask_version' = 'drone-quality-record/' || r.event_id
 WHERE o.tenant_id = $1::uuid AND o.field_id = $2 AND NOT EXISTS (
       SELECT 1 FROM raster_observation_outbox e
        WHERE e.tenant_id = o.tenant_id AND e.product_identity_key = o.product_identity_key
          AND starts_with(e.payload ->> 'qa_mask_version', o.payload ->> 'qa_mask_version' || '/'))
"""
_OF_RECORD = _OFFERED + " AND r.event_id = $3::uuid"
_OF_OLDER = (
    _OFFERED
    + """ AND r.product_uri = $3 AND r.index_name = $4 AND r.capture_date::text = $5
 ORDER BY o.id"""
)


async def _hold(conn, field_id, uri, index, day) -> None:
    """One event at a time decides which record of an image is the newest."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        json.dumps(["drone_quality_image", field_id, uri, index, day]),
    )


def _is_of(payload, layer, tenant: str, field_id: str) -> bool:
    """Whether a stored observation is of this very product. Its digest covers what it says, not
    which image it is of: one copied from another field or flight has a good digest too."""
    if not isinstance(payload, dict) or not (layer["product_identity_key"] or "").strip():
        return False
    try:
        day = utc_day(payload.get("acquired_at"))
    except OverflowError:
        return False
    return (
        str(payload.get("tenant_id")).lower() == tenant
        and payload.get("field_id") == field_id
        and payload.get("indicator") == layer["index"]
        and payload.get("scene_id") == layer["scene_id"]
        and day == layer["acquisition_date"]
        and type(payload.get("geometry_revision")) is int
        and payload["geometry_revision"] == layer["geometry_revision"]
        and payload.get("cog_uri") == layer["cog_url"]
        and payload.get("product_identity_key") == layer["product_identity_key"]
    )


def _said(stored: str | None) -> tuple:
    """A product's provenance, and the observation it was published with if that is intact.

    The column holds any JSON. What cannot be read is no reason to lose a person's review."""
    try:
        provenance = json.loads(stored or "{}")
        payload = provenance[outbox.PROVENANCE_PAYLOAD_KEY]
        digest = provenance[outbox.PROVENANCE_DIGEST_KEY]
        if outbox.payload_sha256(payload) == digest:
            return provenance, payload
    except (KeyError, TypeError, ValueError, RecursionError):
        pass  # not an object, without these keys, too deep, or with a number no digest is made of
    return {}, None


async def _offer(conn, tenant, field_id, image) -> str | None:
    """Offer the product again if its image is accepted now, by the rule every reader applies.

    The payload is the one the product was published with; only the inspection and the verdict it
    leads to are new. The revision names the record, as raster's own answers about the image do,
    and it is what this returns; None when nothing was offered."""
    product = await conn.fetchrow(_PRODUCT, tenant, field_id, *image)
    if product is None:
        return None
    layer = dict(product)
    provenance, payload = _said(layer.pop("provenance"))
    if payload is None or not _is_of(payload, layer, tenant, field_id):
        why = "is of another product or day" if payload is not None else "is missing or altered"
        logger.warning("observation of an accepted drone image %s field_id=%s", why, field_id)
        return None
    layer = await drone_quality.judged(await drone_quality.fetch(conn, tenant, [layer]), layer)
    mask = drone_quality.proof(layer)
    if mask is None:
        verdict = drone_quality.carried(layer).get("drone_quality") or {}
        if drone_quality.IMAGE_UNREADABLE in (verdict.get("reasons") or ()):
            # Kept, the review could not be offered later: nobody can give it twice.
            raise HTTPException(503, {"error": drone_quality.IMAGE_UNREADABLE})
        return None
    seen = {
        "index": layer["index"],
        "valid_pixel_ratio": payload.get("valid_pixel_ratio"),
        "field_coverage": provenance.get("field_coverage"),
        "drone_quality": layer["drone_quality"],
    }
    passed = not refusal_reasons(seen, mask)
    accepted = {**payload, "qa_mask_version": mask, "quality_gate_passed": passed}
    await outbox.enqueue_in_transaction(conn, accepted)
    return mask


async def _end(conn, how: str, query: str, *of) -> dict:
    """Offer a last revision of what was offered as accepted: it is no longer.

    What ends an acceptance is kept even when this cannot be written: raster's readers refuse the
    image by it at once, and holding it back would leave the image accepted everywhere. A newer
    record of the image offers what is still missing."""
    try:
        async with conn.transaction():
            for row in await conn.fetch(query, *of):
                payload = json.loads(row["payload"])
                payload["qa_mask_version"] += f"/{how}"
                await outbox.enqueue_in_transaction(conn, {**payload, "quality_gate_passed": False})
    except Exception as exc:  # noqa: BLE001 - a lost connection still fails the event's commit
        logger.error("drone image %s, its end not offered: %s", how, type(exc).__name__)
        return {"observation_end_pending": True}
    return {"observation_end_pending": False}


async def _run(person: VerifiedIdentity, work):
    """One transaction as this person. What the database refuses keeps its name; the rest is 503."""
    try:
        async with runtime.store.transaction(person.tenant_id) as conn:
            await conn.execute("SELECT set_config('app.current_user_id', $1, true)", person.user_id)
            return await work(conn)
    except HTTPException:
        raise
    except asyncpg.InsufficientPrivilegeError as exc:
        # The guard's own refusals start with the table's name; a missing GRANT does not.
        if exc.message.startswith("drone_quality_"):
            raise HTTPException(403, {"error": exc.message}) from exc
        cause = exc
    except asyncpg.NoDataFoundError as exc:
        raise HTTPException(404, {"error": exc.message}) from exc
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(409, {"error": "drone_quality_event_already_recorded"}) from exc
    except asyncpg.CheckViolationError as exc:
        name = exc.constraint_name or exc.message
        raise HTTPException(409, {"error": name}) from exc
    except Exception as exc:  # noqa: BLE001 - no answer from the store is not an answer
        cause = exc
    logger.warning("drone quality store failed: %s", type(cause).__name__)
    raise HTTPException(503, "drone_quality_store_unavailable") from cause


def measured(uri: str) -> dict:
    """What raster itself finds in the stored image now: digest, pixel size, reference system.

    An image without a georeference has no pixel size on the ground. Blocking."""
    found, version = drone_quality._hashed(uri)
    with rasterio.open(object_store.to_gdal_path(uri)) as image:
        placed = image.crs is not None and not image.transform.is_identity
        size = placed and _ground_pixel_size_m(image.crs, image.transform, image.shape)
        system = image.crs.to_string() if size else None
    if drone_quality._version(uri) != version:
        raise OSError("image replaced while it was read")
    width, height = size or (None, None)
    return {
        "product_sha256": found,
        "pixel_width_m": width,
        "pixel_height_m": height,
        "reference_system": system,
    }


async def _images(person, field_id, index, day, scene_id):
    """The stored images with what their bytes are now: digest, pixel size, reference system."""

    async def work(conn):
        return await conn.fetch(_IMAGES, person.tenant_id, field_id, index, day, scene_id)

    seen = []
    for row in await _run(person, work):
        try:
            found = await asyncio.to_thread(measured, row["cog_uri"])
        except Exception as exc:  # noqa: BLE001 - shown as unread; it can match no digest
            found = dict.fromkeys(_MEASURED) | {"unreadable": drone_quality._unread(exc)}
        seen.append({"unreadable": None} | dict(row) | found)
    return seen


_MEASURED = ("product_sha256", "pixel_width_m", "pixel_height_m", "reference_system")


def _ratio(image) -> float | None:
    return float(image["field_valid_ratio"]) if image["field_valid_ratio"] is not None else None


@router.get("/v1/fields/{field_id}/drone-quality-records")
async def read_records(
    field_id: FieldId, index: Name, capture_date: date, scene_id: Name, person: Person
):
    """The stored image or images, the digest to inspect against, and every event recorded."""
    await authorize_follow_up_field(field_id, person.tenant_id)
    images = await _images(person, field_id, index, capture_date, scene_id)

    async def work(conn):
        return await conn.fetch(_EVENTS, person.tenant_id, field_id, index, capture_date, scene_id)

    events = [dict(row) for row in await _run(person, work)]
    for event in events:
        event["checks"] = json.loads(event["checks"]) if event["checks"] else None
    shown = ("scene_id", "geometry_revision", *_MEASURED, "unreadable", "field_area_m2")
    return {
        "images": [{k: i[k] for k in shown} | {"field_valid_ratio": _ratio(i)} for i in images],
        "events": events,
    }


@router.post("/v1/fields/{field_id}/drone-quality-records", status_code=201)
async def record_inspection(field_id: FieldId, body: Inspection, person: Person):
    await authorize_follow_up_field(field_id, person.tenant_id)
    images = await _images(person, field_id, body.index, body.capture_date, body.scene_id)
    if not images:
        raise HTTPException(404, {"error": "drone_image_not_found"})
    image = next((i for i in images if i["product_sha256"] == body.product_sha256), None)
    if image is None:
        unread = next((i["unreadable"] for i in images if i["unreadable"]), None)
        raise HTTPException(409, {"error": unread or drone_quality.BYTES_DIFFER})
    if image["reference_system"] is None:
        raise HTTPException(409, {"error": "drone_image_not_georeferenced"})
    if image["field_area_m2"] is None:
        raise HTTPException(409, {"error": "drone_image_boundary_unknown"})
    if _ratio(image) is None:
        raise HTTPException(409, {"error": "valid_pixel_share_not_measured"})

    async def work(conn):
        same = (image["cog_uri"], body.index, body.capture_date.isoformat())
        await _hold(conn, field_id, *same)
        row = await conn.fetchrow(
            _RECORD,
            person.tenant_id,
            person.user_id,
            body.passed,
            body.justification,
            body.evidence,
            body.checks.model_dump_json(),
            image["product_sha256"],
            image["field_area_m2"],
            _ratio(image),
            image["id"],
            image["cog_uri"],
            image["pixel_width_m"],
            image["pixel_height_m"],
            image["reference_system"],
        )
        if row is None:
            return None
        ended = await _end(conn, "superseded", _OF_OLDER, person.tenant_id, field_id, *same)
        return dict(row) | ended

    row = await _run(person, work)
    if row is None:
        raise HTTPException(409, {"error": "drone_image_replaced"})
    return row


async def _following(field_id, record_id, person, event, body):
    await authorize_follow_up_field(field_id, person.tenant_id)
    of = (person.tenant_id, field_id, str(record_id))
    accepts = event == "reviewed" and body.passed
    image = await _run(person, lambda conn: conn.fetchrow(_RECORDED, *of)) if accepts else None
    if image is not None:
        try:  # hashed before the transaction: inside it the digest is then known
            await asyncio.to_thread(drone_quality._hashed, image["product_uri"])
        except Exception as exc:  # noqa: BLE001 - asked again inside, where it decides
            logger.warning("drone image not read before its review: %s", type(exc).__name__)

    async def work(conn):
        if image is not None:
            await _hold(conn, field_id, *image)
        row = await conn.fetchrow(
            _FOLLOWING,
            person.tenant_id,
            field_id,
            event,
            str(record_id),
            person.user_id,
            getattr(body, "passed", None),
            body.justification,
            getattr(body, "evidence", None),
        )
        answer = dict(row)
        if event == "reviewed":
            mask = image and await _offer(conn, person.tenant_id, field_id, image)
            return answer | {"observation_offered": bool(mask) and mask.endswith(of[-1])}
        return answer | await _end(conn, "withdrawn", _OF_RECORD, *of)

    return await _run(person, work)


@router.post("/v1/fields/{field_id}/drone-quality-records/{record_id}/review", status_code=201)
async def review_record(field_id: FieldId, record_id: UUID, body: Review, person: Person):
    return await _following(field_id, record_id, person, "reviewed", body)


@router.post("/v1/fields/{field_id}/drone-quality-records/{record_id}/withdrawal", status_code=201)
async def withdraw_record(field_id: FieldId, record_id: UUID, body: Withdrawal, person: Person):
    return await _following(field_id, record_id, person, "withdrawn", body)
