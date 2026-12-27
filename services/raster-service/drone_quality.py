"""The recorded inspection that may stand in place of a cloud mask for a drone image (ADR-0061).

A drone camera has no cloud mask, so its image is refused as evidence. An officer who holds the
``geospatial_quality`` specialty may record an inspection of ONE stored image, and another person
reviews it for the lab under the lab's own ``geospatial_lab_review`` (``drone_quality_events``, v336).
Such a record replaces the proof of the mask and nothing else: the share of the field is raster's own
measurement and keeps its 60 %.

The verdict is asked of the database on every read, so that a withdrawal takes effect at once, and
is never kept with the layer in memory (DOC_ONLY: that cache is of layers, not of verdicts). Not
being able to ask is a refusal with its own reason.
The pixels are read after the verdict, so every reader then asks whether the file is still the one
that was hashed (:func:`after_read`).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections import OrderedDict
from hashlib import sha256
from threading import Lock
from typing import Any
from uuid import UUID

import object_store

DRONE = "drone_orthomosaic"
MISSING = "drone_quality_record_missing"
NOT_READ = "drone_quality_record_not_read"
IMAGE_UNREADABLE = "drone_quality_image_unreadable"
BYTES_DIFFER = "drone_quality_image_bytes_differ"
SIDE_FILES = "drone_quality_image_has_side_files"
UPLOADED_AS_DRONE = "drone_upload_declared_as_another_source"

# The newest record of the image decides; an older one never answers in its place.
_RECORDS = """
SELECT DISTINCT ON (r.product_uri, r.field_id, r.index_name, r.capture_date)
       r.event_id::text AS record_id, r.product_uri, r.field_id, r.index_name,
       r.capture_date::text AS capture_date, r.scene_id, r.geometry_revision,
       r.field_geometry_hash, r.product_sha256, r.passed,
       (SELECT h.revision FROM field_geometry_history h
          JOIN fields f ON f.tenant_id = h.tenant_id AND f.field_id = h.field_id
         WHERE h.tenant_id = r.tenant_id AND h.field_id = r.field_id
           AND h.geometry = f.geometry::jsonb
         ORDER BY h.revision DESC LIMIT 1) AS current_revision,
       v.passed AS review, w.event_id IS NOT NULL AS withdrawn
FROM unnest($2::text[], $3::text[], $4::text[], $5::text[]) AS image(uri, field, index_name, day)
JOIN drone_quality_events r
  ON r.tenant_id = $1::uuid AND r.record_event = 'recorded' AND r.product_uri = image.uri
 AND r.field_id = image.field AND r.index_name = image.index_name
 AND r.capture_date::text = image.day
LEFT JOIN drone_quality_events v
  ON v.tenant_id = r.tenant_id AND v.record_id = r.event_id AND v.record_event = 'reviewed'
LEFT JOIN drone_quality_events w
  ON w.tenant_id = r.tenant_id AND w.record_id = r.event_id AND w.record_event = 'withdrawn'
ORDER BY r.product_uri, r.field_id, r.index_name, r.capture_date, r.event_seq DESC
"""
_INSTALLED = "SELECT to_regclass('public.drone_quality_events') IS NOT NULL"
_BOUND = ("scene_id", "geometry_revision", "field_geometry_hash")


def is_drone(layer: dict[str, Any]) -> bool:
    """Whether raster itself stored this layer as cut from a drone orthomosaic."""
    return layer.get("drone_image") is True or layer.get("source_format") == DRONE


_UPLOAD_NAME = re.compile(r"drone_[0-9a-f]{12}\.tif")


def _marks(storage: str, tenant: str | None) -> str:
    """Where the marks of one tenant's uploads are: no tenant's upload says anything to another.

    A hash, so that no text of a caller becomes a path."""
    text = str(tenant or "").strip()
    try:
        text = str(UUID(text))  # the same tenant however its id is written
    except ValueError:
        pass
    return os.path.join(storage, "drone_uploads", sha256(text.encode()).hexdigest())


def remember_upload(path: str, storage: str, tenant: str | None) -> None:
    """Keep the digest of a mosaic this tenant sent as a drone's. Blocking."""
    folder = _marks(storage, tenant)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, _upload_mark(path)), "wb"):
        pass


def withdraw_upload(path: str, storage: str, tenant: str) -> bool:
    """This tenant says that these bytes, sent as a drone's before, are none. What it withdrew stays
    there under another name. Blocking."""
    mark = os.path.join(_marks(storage, tenant), _upload_mark(path))
    try:
        os.replace(mark, f"{mark}.withdrawn.{time.time_ns()}")  # an earlier one keeps its trace
    except FileNotFoundError:
        return False
    return True


def was_uploaded(url: str, storage: str, tenant: str | None) -> bool:
    """Whether this tenant sent this source file as a drone's: by its bytes, whatever name or folder
    they have now, or by the name raster gave it (uploads older than the marks). Blocking.

    Only what was uploaded there is known: not a remote file, nor a mosaic saved again."""
    if not url.startswith(("file://", "/")):
        return False
    path = os.path.realpath(url.removeprefix("file://"))
    if _UPLOAD_NAME.fullmatch(os.path.basename(path)):
        return True
    try:
        kept = os.listdir(_marks(storage, tenant))
    except FileNotFoundError:
        return False
    size = f"{os.path.getsize(path)}-"  # a satellite scene is hashed only if a mosaic is as long
    return any(name.startswith(size) for name in kept) and _upload_mark(path) in kept


def _upload_mark(path: str) -> str:
    return f"{os.path.getsize(path)}-{object_store.sha256(path, ())}"


def _key(uri, field, index, day) -> tuple:
    return uri, field, index, day


def _layer_key(layer: dict[str, Any]) -> tuple:
    return _key(
        layer.get("cog_url"), layer.get("field_id"), layer.get("index"), layer["acquisition_date"]
    )


async def fetch(conn, tenant: str, layers: list[dict[str, Any]]) -> dict[tuple, dict] | None:
    """The newest record of each drone image in ``layers``; None where v336 is not applied.

    ``conn`` has the tenant set. A failed query raises: the caller could not look."""
    keys = [_layer_key(layer) for layer in layers if is_drone(layer)]
    if not keys:
        return {}
    if await conn.fetchval(_INSTALLED) is not True:
        return None
    rows = await conn.fetch(_RECORDS, tenant, *(list(column) for column in zip(*keys, strict=True)))
    return {
        _key(r["product_uri"], r["field_id"], r["index_name"], r["capture_date"]): dict(r)
        for r in rows
    }


def _refusal(record: dict[str, Any] | None, layer: dict[str, Any], seen: dict) -> str | None:
    """Why the image is refused. ``seen`` takes the version of the file whose bytes were hashed."""
    if record is None:
        return MISSING
    if any(layer.get(name) is None or record[name] != layer[name] for name in _BOUND):
        return "drone_quality_record_of_another_image"
    # The invalidation worker may not yet have marked this old asset stale.
    if record["current_revision"] != record["geometry_revision"]:
        return "drone_quality_record_of_another_image"
    if record["withdrawn"]:
        return "drone_quality_record_withdrawn"
    if record["passed"] is not True:
        return "drone_quality_inspection_failed"
    if record["review"] is None:
        return "drone_quality_record_not_reviewed"
    if record["review"] is not True:
        return "drone_quality_review_failed"
    try:
        found, seen["_drone_version"] = _hashed(record["product_uri"])
        if found != record["product_sha256"]:
            return BYTES_DIFFER
    except Exception as exc:  # noqa: BLE001 - bytes that cannot be read prove nothing
        return _unread(exc)
    return None


async def judged(records: dict[tuple, dict] | None, layer: dict[str, Any]) -> dict[str, Any]:
    """``layer`` with its verdict, as a copy. Any layer but a drone image is returned as it is."""
    if not is_drone(layer):
        return layer
    if records is None:
        return {**layer, "drone_quality": {"accepted": False, "reasons": [NOT_READ]}}
    record = records.get(_layer_key(layer))
    # Reading the bytes blocks; the loop does not wait for it.
    seen: dict[str, Any] = {}
    reason = await asyncio.to_thread(_refusal, record, layer, seen)
    verdict = {"accepted": reason is None, "reasons": [reason] if reason else []}
    if record is not None:
        verdict["record_id"] = record["record_id"]
    return {**layer, "drone_quality": verdict, **seen}


def after_read(layer: dict[str, Any]) -> dict[str, Any]:
    """``layer`` once its pixels were read: no longer accepted if its file was replaced since the
    inspected bytes were hashed. Blocking. Every reader of pixels calls it before it answers.

    A withdrawal or a new boundary in that moment is not asked for: the answer is that of a read
    just before it, and nothing here keeps it for the next one."""
    verdict = layer.get("drone_quality") or {}
    if not is_drone(layer) or verdict.get("accepted") is not True:
        return layer
    try:
        reason = None if _version(layer["cog_url"]) == layer["_drone_version"] else BYTES_DIFFER
    except Exception as exc:  # noqa: BLE001 - a file nobody can ask for is not known to be the same
        reason = _unread(exc)
    if reason is None:
        return layer
    return {**layer, "drone_quality": {**verdict, "accepted": False, "reasons": [reason]}}


def carried(layer: dict[str, Any]) -> dict[str, Any]:
    """What an answer read from ``layer`` says about its inspection; nothing unless it is a drone's."""
    if not is_drone(layer):
        return {}
    unread = {"accepted": False, "reasons": [NOT_READ]}
    return {"drone_quality": layer.get("drone_quality") or unread}


def proof(layer: dict[str, Any]) -> str | None:
    """What stands in place of the mask in the provenance of an accepted drone image."""
    verdict = carried(layer).get("drone_quality") or {}
    return f"drone-quality-record/{verdict['record_id']}" if verdict.get("accepted") else None


_digests: OrderedDict[tuple, str] = OrderedDict()
_digest_lock = Lock()


class SideFiles(OSError):
    """GDAL reads more than the image itself, and the digest covers only the image."""


def _unread(exc: Exception) -> str:
    return SIDE_FILES if isinstance(exc, SideFiles) else IMAGE_UNREADABLE


def _version(uri: str) -> tuple:
    """The version of an image that is one file. A mask, overview or .aux.xml beside it changes what
    is read and not the digest, so such an image has none. From S3 GDAL is set to read none."""
    seen = object_store.version(uri)
    if not uri.startswith("s3://"):
        import rasterio

        with rasterio.open(object_store.to_gdal_path(uri)) as image:
            if len(image.files) != 1:
                raise SideFiles(uri)
    return seen


def _hashed(uri: str) -> tuple[str, tuple]:
    """The digest and the version it is of. Kept while the store names the same version."""
    key = (uri, _version(uri))
    with _digest_lock:
        if key in _digests:
            _digests.move_to_end(key)
            return _digests[key], key[1]
    value = object_store.sha256(uri, key[1])
    if _version(uri) != key[1]:
        raise OSError("image replaced while it was read")
    with _digest_lock:
        _digests[key] = value
        while len(_digests) > 1024:
            _digests.popitem(last=False)
    return value, key[1]
