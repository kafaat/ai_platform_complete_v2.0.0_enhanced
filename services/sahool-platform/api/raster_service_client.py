"""Thin sahool-platform client for raster-service boundary calls.

P2 Raster Facade Cleanup:
- sahool-platform may verify tenant/RBAC and aggregate raster facts;
- raster-service owns raster computation/state;
- platform talks to raster-service through this small HTTP facade instead of
  open-coded ``httpx`` blocks in domain routers.

The helpers intentionally return raster JSON unchanged and do not fabricate
fallback values. HTTP errors are surfaced as FastAPI HTTPException with either
raster's JSON detail or a 502 service-unavailable envelope.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from datetime import date as date_type
from typing import TYPE_CHECKING, Any
from uuid import UUID

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    from asyncpg import Connection

# NOTE: fastapi is imported lazily inside the functions that raise/catch HTTPException.
# This module is reachable from the pure-logic `pytest -m unit` tier (imagery_automation ->
# raster_service_client import chain) which runs WITHOUT fastapi installed, so a module-level
# fastapi import would break test collection. Keep fastapi out of module import time.

DEFAULT_RASTER_SERVICE_URL = "http://sahool-raster-service:8001"


def raster_service_url() -> str:
    return os.getenv("RASTER_SERVICE_URL", DEFAULT_RASTER_SERVICE_URL).rstrip("/")


def raster_service_headers(
    *, tenant_id: str | None = None, service_token: bool = True
) -> dict[str, str]:
    """ترويسات نداء raster-service. ``service_token=False`` لطلبات يقودها مستخدم (T4):
    رمز الخدمة يفتح مسارات خدميّة فقط، فلا يُرفَق بطلب يختار مستخدمٌ مساره."""
    headers: dict[str, str] = {}
    if service_token:
        headers["X-Agent-Token"] = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if tenant_id:
        headers["X-Tenant-Id"] = str(tenant_id)
    return headers


def _detail_from_response(resp: Any) -> Any:
    try:
        return resp.json()
    except Exception:  # noqa: BLE001 - response may not be JSON
        return getattr(resp, "text", "raster-service returned an error")


async def raster_get_json(
    path: str,
    *,
    tenant_id: str | None = None,
    params: dict[str, Any] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """GET JSON from raster-service with service token + optional tenant header."""
    import httpx
    from fastapi import HTTPException

    url = f"{raster_service_url()}/{path.lstrip('/')}"
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(
                url, params=params or {}, headers=raster_service_headers(tenant_id=tenant_id)
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"raster-service غير متاح: {type(exc).__name__}"
        ) from exc
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=_detail_from_response(resp))
    data = resp.json()
    return data if isinstance(data, dict) else {"value": data}


async def raster_post_json(
    path: str,
    *,
    tenant_id: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """POST JSON to raster-service with service token + optional tenant header."""
    import httpx
    from fastapi import HTTPException

    url = f"{raster_service_url()}/{path.lstrip('/')}"
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(
                url, json=payload or {}, headers=raster_service_headers(tenant_id=tenant_id)
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"raster-service غير متاح: {type(exc).__name__}"
        ) from exc
    if resp.status_code >= 400:
        # A quota refusal says when to ask again. Keep it for the caller that will retry.
        retry_after = resp.headers.get("Retry-After")
        raise HTTPException(
            status_code=resp.status_code,
            detail=_detail_from_response(resp),
            headers={"Retry-After": retry_after} if retry_after else None,
        )
    data = resp.json()
    return data if isinstance(data, dict) else {"value": data}


async def raster_get_raw(
    path: str,
    *,
    tenant_id: str | None = None,
    authorization: str | None = None,
    params: dict[str, Any] | None = None,
    timeout_s: float = 30.0,
) -> tuple[bytes, int, str | None, dict[str, str]]:
    """GET raw raster-service bytes for narrow compatibility passthroughs.

    This is intentionally generic only for legacy GET aliases such as
    `/api/raster/{path:path}` where the browser may request TileJSON or tile
    bytes. It centralizes raster URL, tenant promotion, and safe response header
    filtering so legacy routers do not open-code raster transport details.

    T4: the caller picks ``path``, so this never attaches the service token
    (``X-Agent-Token``) — it forwards the user's ``Authorization`` and the
    token-derived tenant only, exactly like the nginx ``/api/raster/`` gateway.
    """
    import httpx
    from fastapi import HTTPException

    url = f"{raster_service_url()}/{path.lstrip('/')}"
    headers = raster_service_headers(tenant_id=tenant_id, service_token=False)
    if authorization:
        headers["Authorization"] = authorization
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(url, params=params or {}, headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"raster-service غير متاح: {type(exc).__name__}"
        ) from exc

    forwarded_headers = {
        k: v
        for k, v in resp.headers.items()
        if k.lower() in {"cache-control", "etag", "last-modified"}
    }
    return resp.content, resp.status_code, resp.headers.get("content-type"), forwarded_headers


def raster_get_json_sync(
    path: str,
    *,
    tenant_id: str | None = None,
    params: dict[str, Any] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any] | None:
    """Best-effort synchronous GET JSON from raster-service.

    Used by synchronous platform adapters. Unlike router-facing async helpers,
    this returns None on any failure so aggregate field-intelligence reads can
    honestly mark raster as unavailable without fabricating values.
    """
    try:
        import httpx
    except ImportError:
        return None

    url = f"{raster_service_url()}/{path.lstrip('/')}"
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.get(
                url, params=params or {}, headers=raster_service_headers(tenant_id=tenant_id)
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {"value": data}
    except Exception:  # noqa: BLE001 - field-intelligence adapters are fail-soft
        return None


def get_provider_status_sync(*, timeout_s: float = 15.0) -> dict[str, Any] | None:
    """Return raster provider status for field-intelligence live context."""
    return raster_get_json_sync("/v1/providers/status", timeout_s=timeout_s)


def get_field_terrain_sync(
    field_id: str,
    *,
    tenant_id: str | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any] | None:
    """Return raster terrain summary for a field, fail-soft."""
    return raster_get_json_sync(
        f"/v1/fields/{field_id}/terrain",
        tenant_id=tenant_id,
        timeout_s=timeout_s,
    )


def get_indices_sync(
    field_id: str,
    *,
    tenant_id: str,
    lat: float,
    lon: float,
    timeout_s: float = 20.0,
) -> dict[str, Any] | None:
    """Return point/field index summary from raster-service /v1/indices, fail-soft.

    W1-01: raster resolves the field's layers under the request tenant (``X-Tenant-Id``);
    without it every index is null. The tenant is therefore required, and an empty one
    returns ``None`` without calling raster (no tenant-less read).
    """
    if not tenant_id:
        return None
    return raster_get_json_sync(
        "/v1/indices",
        tenant_id=tenant_id,
        params={"field_id": field_id, "lat": lat, "lon": lon},
        timeout_s=timeout_s,
    )


async def get_available_dates(
    field_id: str,
    *,
    tenant_id: str,
    index: str | None = None,
    limit: int = 240,
    include_provider: bool = False,
    months: int = 24,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit}
    if index:
        params["index"] = index
    if include_provider:
        params["include_provider"] = "true"
        params["months"] = months
    return await raster_get_json(
        f"/v1/fields/{field_id}/available-dates",
        tenant_id=tenant_id,
        params=params,
        timeout_s=15.0,
    )


class FieldPoints(list):
    """The points of a field, or their rows, and the days of the same period nobody read.

    A list for whoever only computes. Whoever states a result over the period also says which of
    its images are not in it: ``unread_days`` could not be read, ``older_left_out`` tells that
    raster examined only the newest dates of the period."""

    def __init__(self, items=(), *, unread_days=(), older_left_out=False):
        super().__init__(items)
        self.unread_days = tuple(sorted(unread_days))
        self.older_left_out = older_left_out

    def warnings_ar(self) -> list[str]:
        said = []
        if self.unread_days:
            days = "، ".join(self.unread_days[:5]) + (
                " وغيرها" if len(self.unread_days) > 5 else ""
            )
            said.append(
                f"تعذّرت قراءة صور من هذه الفترة (عددها {len(self.unread_days)}: {days})، "
                "فالنتيجة محسوبة بدونها."
            )
        if self.older_left_out:
            said.append("صور هذه الفترة أكثر من حدّ القراءة، فقُرئ أحدثها ولم تُحسب الأقدم.")
        return said


def season_vegetation_rows(
    points: list[dict[str, Any]], field_id: str, start: date_type | None, end: date_type | None
) -> FieldPoints:
    """The canonical rows of the points inside the inclusive window, with what was not read."""
    first = start.isoformat() if start is not None else ""
    last = end.isoformat() if end is not None else "9999-12-31"
    return FieldPoints(
        (
            timeseries_point_to_vegetation_row(point, field_id=field_id)
            for point in points
            if (day := str(point.get("datetime") or "")[:10]) and first <= day <= last
        ),
        unread_days=getattr(points, "unread_days", ()),
        older_left_out=getattr(points, "older_left_out", False),
    )


def timeseries_point_to_vegetation_row(
    point: Mapping[str, Any],
    *,
    field_id: str,
) -> dict[str, Any]:
    """Map a raster-service ``/timeseries`` point to the canonical vegetation row.

    The historical-season composer and the agronomic replay both expect the legacy
    ``ndvi_timeseries`` column shape (``id`` / ``acquisition_date`` / ``ndvi_mean`` /
    ``cloud_pct`` / ...). We translate the canonical raster-service point
    (``{datetime, mean, valid_pixel_ratio, coverage_ratio, cloud_pct}``) into that
    shape without inventing anything: ``cloud_pct`` stays ``None`` when the layer
    predates quality capture, so the composer's ``cloud_pct_required<=30`` rule drops
    it exactly as an unqualified observation — no fabricated cloud value. The per-date
    ``datetime`` doubles as a stable ``id`` for deterministic sort ordering.

    Source identity (S4-a) passes through verbatim: ``scene_id``, the field
    ``geometry_revision`` the COG was clipped to and the ``source_uri`` of the asset read.
    The composer hashes the whole row, so the same numbers from a different scene or a
    re-clipped boundary yield a different ``input_digest``. Absent ⇒ ``None``.
    """
    acquisition_date = point.get("datetime")
    return {
        "id": acquisition_date,
        "field_id": field_id,
        "acquisition_date": acquisition_date,
        "ndvi_mean": point.get("mean"),
        "cloud_pct": point.get("cloud_pct"),
        "valid_pixel_ratio": point.get("valid_pixel_ratio"),
        "coverage_ratio": point.get("coverage_ratio"),
        "scene_id": point.get("scene_id"),
        "geometry_revision": point.get("geometry_revision"),
        "source_uri": point.get("source_uri"),
        "satellite": None,
        "source": "raster-service:/v1/fields/{id}/timeseries",
    }


async def get_field_timeseries_or_none(
    field_id: str,
    *,
    tenant_id: str | None = None,
    index: str = "ndvi",
    dates: str = "",
    timeout_s: float = 20.0,
    drone_images: bool = False,
) -> list[dict[str, Any]] | None:
    """Canonical index time-series points for a field, or ``None`` when raster-service
    could not answer (transport/HTTP failure or a malformed body).

    Same read as :func:`get_field_timeseries`, but keeps "raster-service unavailable"
    (``None``) apart from "no observation" (``[]``), so a consumer can say which one it
    is instead of presenting an outage as an empty field.

    A point raster-service only shows (``quality_gate_passed`` false: cloud not accounted for, too
    few valid pixels, a replaced version) is left out: every caller here infers something from it.
    So is a drone's accepted image: read with a satellite's as one history it is a change nobody
    measured (ADR-0061). ``drone_images`` keeps it for a reader of one day, or that tells it apart.
    """
    try:
        return await _read_field_timeseries(
            field_id, tenant_id, index, dates, timeout_s, drone_images
        )
    except Exception:  # noqa: BLE001 — optional readers report the outage as None
        return None


def _check_observation_status(data: dict[str, Any]) -> None:
    """Older replies omit flags; explicit flags must agree with nonempty observations."""
    if data.get("points") and (
        data.get("absence_confirmed", False) is not False
        or data.get("imagery_outside_window", False) is not False
        or data.get("available", True) is not True
        or data.get("real_data", True) is not True
    ):
        raise ValueError("observations contradict raster status")


def _series_gaps(data: dict[str, Any], field_id: str, index: str) -> set[str]:
    if data.get("field_id", field_id) != field_id or data.get("index", index) != index:
        raise ValueError("wrong raster series")
    _check_observation_status(data)
    gaps = data.get("unreadable_dates", [])
    if not isinstance(gaps, list) or not all(isinstance(day, str) for day in gaps):
        raise ValueError("invalid raster gaps")
    return {datetime.fromisoformat(day).date().isoformat() for day in gaps}


async def _read_field_timeseries(
    field_id: str,
    tenant_id: str | None,
    index: str,
    dates: str,
    timeout_s: float,
    drone_images: bool,
    start: date_type | None = None,
    end: date_type | None = None,
) -> FieldPoints:
    params: dict[str, Any] = {"index": index}
    if dates:
        params["dates"] = dates
    if start is not None:
        params["since"] = start.isoformat()
    if end is not None and end < date_type.max:
        params["before"] = (end + timedelta(days=1)).isoformat()
    data = await raster_get_json(
        f"/v1/fields/{field_id}/timeseries",
        tenant_id=tenant_id,
        params=params,
        timeout_s=timeout_s,
    )
    points = data.get("points")
    if not isinstance(points, list):
        # Older unbounded callers can receive an explicit empty sentinel.
        if (
            not (dates or start or end)
            and data.get("available") is False
            and "points" in data
            and points is None
        ):
            return FieldPoints()
        raise ValueError("invalid raster response")
    selected = [
        p
        for p in points
        if isinstance(p, dict)
        and p.get("quality_gate_passed") is not False
        and (drone_images or not p.get("drone_image"))
    ]
    if data.get("tenant_id", tenant_id) != tenant_id:
        raise ValueError("wrong raster tenant")
    unread = _series_gaps(data, field_id, index)
    if start or end:
        # Keep the season boundary even when a rolling upgrade leaves an older provider in use.
        def in_window(day):
            return params.get("since", "") <= day and (
                "before" not in params or day < params["before"]
            )

        if any(not isinstance(p, dict) or not p.get("datetime") for p in points):
            raise ValueError("invalid raster point")
        selected = [p for p in selected if in_window(str(p["datetime"])[:10])]
        unread = {day for day in unread if in_window(day)}
        if unread:
            # As raster itself judges NDVI: only a usable image makes an unread one "older".
            newest = max((str(p["datetime"])[:10] for p in selected), default="")
            if max(unread) >= newest:
                raise _raster_outage("raster_image_unreadable")
    window = data.get("window")
    return FieldPoints(
        selected,
        unread_days=unread,
        older_left_out=isinstance(window, dict) and window.get("truncated") is True,
    )


async def get_field_timeseries(
    field_id: str,
    *,
    tenant_id: str | None = None,
    index: str = "ndvi",
    dates: str = "",
    timeout_s: float = 20.0,
    drone_images: bool = False,
    start: date_type | None = None,
    end: date_type | None = None,
) -> list[dict[str, Any]]:
    """Read a decision input. An outage stops the decision, an empty series does not.

    The bounds are inclusive. Raster ranks days inside that window before examining any
    pixels. A failure at either boundary must not be hidden by a newer image outside it.
    The answer is a :class:`FieldPoints`: an older image of the period that could not be read
    does not stop the reading, and is named in it.
    """
    _check_raster_header()
    try:
        return await _read_field_timeseries(
            field_id, tenant_id, index, dates, timeout_s, drone_images, start, end
        )
    except Exception as exc:  # noqa: BLE001 — no upstream text or exception chain crosses the API
        if getattr(exc, "status_code", None) == 404:
            return []
        if isinstance(exc, RuntimeError) and not (dates or start or end):
            return []  # Legacy unbounded adapter with no HTTP response.
        reason = _raster_reason(exc)
    raise _raster_outage(reason)


def _check_raster_header() -> None:
    token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if token and (not token.isascii() or not token.isprintable() or token != token.strip()):
        raise _raster_outage()


def _raster_reason(exc: Exception) -> str:
    """Expose only known raster reasons, never a gateway body or transport exception."""
    reason = getattr(exc, "detail", None)
    if isinstance(reason, dict):
        reason = reason.get("detail")
    if reason in ("raster_lookup_failed", "raster_store_unavailable", "raster_image_unreadable"):
        return reason
    return "raster_service_unavailable"


def _raster_outage(reason: str = "raster_service_unavailable"):
    from fastapi import HTTPException

    return HTTPException(503, reason, headers={"Cache-Control": "no-store"})


def _finite_mean(point: Mapping[str, Any], key: str = "mean") -> float | None:
    import math

    value = point.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _consistent_mask_counts(mask: Mapping[str, Any], selected_count: int) -> bool:
    # Legacy summaries omit counts. When present they must support the means
    # for every selected scene and the six-decimal ratio in time_series.py.
    for key, expected in (("scenes_used", selected_count), ("scenes_excluded", 0)):
        if key in mask and (type(mask[key]) is not int or mask[key] != expected):
            return False
    if mask.get("exclusions", []) != []:
        return False
    if "field_pixels" not in mask and "common_valid_pixels" not in mask:
        return True
    total = mask.get("field_pixels")
    shared = mask.get("common_valid_pixels")
    return (
        type(total) is int
        and type(shared) is int
        and 0 < shared <= total
        and _finite_mean(mask, "common_coverage_ratio") == round(shared / total, 6)
    )


async def latest_index_points(
    field_id: str,
    *,
    tenant_id: str,
    index: str = "ndvi",
    count: int = 1,
    timeout_s: float = 20.0,
    common_mask: bool = False,
) -> list[dict[str, Any]] | None:
    """The ``count`` most recent observed points of one index for a field, newest first.

    W1-21 (remote-2/data-7/fields-8): the platform's NDVI-freshness, NDVI-drop and twin
    readers used the seed-only ``ndvi_timeseries``/``field_indicators`` tables. This is
    their raster read path: the field's processed acquisition dates (``available-dates``,
    ``has_cog`` only) and then ``/timeseries`` for just the newest few of them, so raster
    computes a handful of grids, not the field's whole history.

    Returns ``None`` when raster-service could not answer (the caller reports the source
    as unavailable), ``[]`` when the field has no processed date or no real mean (no
    observation — nothing is invented). An unreadable date that could displace a
    requested point also returns ``None``; do not relabel an older point as the latest.
    Every returned point has a finite ``mean`` and a
    ``datetime`` (``YYYY-MM-DD``) that was one of the requested dates.

    ``timeout_s`` bounds the **whole** read (both raster calls together), so a raster that
    accepts connections but never answers costs the caller at most ``timeout_s``; running
    out of time is an outage (``None``), never "no observation".

    ``common_mask=True`` (opt-in, F01) asks raster for ``common_mask=true``: each point keeps
    raster's ``common_mask_mean`` (the mean over the pixels valid in every requested scene)
    and carries ``common_mask`` = ``{status, reason, common_coverage_ratio,
    min_common_coverage}`` from the response, or ``None`` when raster did not report one.
    Comparing two dates on per-scene ``mean`` mixes a change of valid area with a change of
    the field; the caller decides from that status whether a comparison exists.
    """
    import asyncio

    try:
        return await asyncio.wait_for(
            _latest_index_points_unbounded(
                field_id,
                tenant_id=tenant_id,
                index=index,
                count=count,
                timeout_s=timeout_s,
                common_mask=common_mask,
            ),
            timeout=timeout_s,
        )
    except TimeoutError:
        return None


async def _latest_index_points_unbounded(
    field_id: str,
    *,
    tenant_id: str,
    index: str,
    count: int,
    timeout_s: float,
    common_mask: bool = False,
) -> list[dict[str, Any]] | None:
    def matches(row: Mapping[str, Any]) -> bool:
        return (
            row.get("field_id", field_id) == field_id
            and row.get("index", index) == index
            and row.get("tenant_id", tenant_id) == tenant_id
        )

    def scene_day(value: Any) -> str | None:
        # Validate the entire timestamp before reducing it to its acquisition day.
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[Tt ][0-9:.,]+(?:Z|[+-][0-9]{2}(?::?[0-5][0-9]){0,2})?)?",
            value,
        ):
            return None
        try:
            day = datetime.fromisoformat(value).date().isoformat()
        except ValueError:
            return None
        return day if day == value[:10] else None

    try:
        catalogue = await get_available_dates(field_id, tenant_id=tenant_id, index=index, limit=500)
    except Exception:  # noqa: BLE001 — outage is reported as None, never as "no data"
        return None
    if not isinstance(catalogue, dict) or not isinstance(catalogue.get("dates"), list):
        return None
    if not matches(catalogue):
        return None  # another field's catalogue is not this field's evidence
    days: set[str] = set()
    catalogue_scenes: dict[str, str] = {}
    for row in catalogue["dates"]:
        if not isinstance(row, dict) or row.get("has_cog") is not True:
            continue
        day = scene_day(row.get("date"))
        if not matches(row) or day is None or day in days:
            return None
        # A day may have distinct captures for different indices. The general
        # catalogue winner need not be the scene for the requested product.
        scoped = row.get("scene_by_index", {})
        if not isinstance(scoped, dict):
            return None
        product = scoped.get(index, {})
        if not isinstance(product, dict) or not matches(product):
            return None
        capture = product.get("scene_id")
        if capture is not None:
            if not isinstance(capture, str) or not capture.strip():
                return None
            catalogue_scenes[day] = capture
        days.add(day)
    if not days:
        return []
    # A processed date can still yield no real grid (raster drops it), so ask for two spare.
    newest, batch = sorted(days, reverse=True), max(1, count) + 2
    by_day: dict[str, dict[str, Any]] = {}
    unread: set[str] = set()
    for first in range(0, len(newest), batch):
        wanted = newest[first : first + batch]
        points = await get_field_timeseries_or_none(
            field_id,
            tenant_id=tenant_id,
            index=index,
            dates=",".join(wanted),
            timeout_s=timeout_s,
            drone_images=True,
        )
        if points is None:
            return None
        unread.update(day for day in getattr(points, "unread_days", ()) if day in wanted)
        # Two or more are asked for to be compared, so a drone's day gives its place to an older one.
        skipped = [p for p in points if count > 1 and p.get("drone_image")]
        for point in points:
            day = scene_day(point.get("datetime"))
            if day is None or not matches(point):
                return None
            mean = _finite_mean(point)
            if point in skipped or day not in wanted or mean is None:
                continue
            if day in catalogue_scenes and point.get("scene_id") != catalogue_scenes[day]:
                return None
            if day in by_day or (index == "ndvi" and not -1 <= mean <= 1):
                return None
            if point.get("quality_gate_passed", True) is not True:
                continue
            by_day[day] = {**point, "datetime": day, "mean": mean}
        if not skipped or len(by_day) >= count:
            break
    selected = sorted(by_day, reverse=True)[: max(1, count)]
    if unread and (len(selected) < max(1, count) or max(unread) >= selected[-1]):
        return None  # an unread image could change which observations are the newest
    if not common_mask or not selected:
        return [by_day[d] for d in selected]
    # Devin on #1773: the spare dates only stand in for scenes raster could not read. Asking
    # raster for a common mask over them as well lets its scene selection drop the newest
    # readable scene to keep an older one, and the comparison then has no mask for the pair
    # the caller asked about. So the mask is asked over the selected dates exactly.
    try:
        body = await raster_get_json(
            f"/v1/fields/{field_id}/timeseries",
            tenant_id=tenant_id,
            params={"index": index, "dates": ",".join(selected), "common_mask": "true"},
            timeout_s=timeout_s,
        )
    except Exception:  # noqa: BLE001 — outage is reported as None, never as "no data"
        return None
    raw = body.get("points") if isinstance(body, dict) else None
    if not isinstance(raw, list) or not matches(body):
        return None
    try:
        unread_mask = _series_gaps(body, field_id, index)
    except ValueError:
        return None
    if unread_mask.intersection(selected):
        return None
    cm = body.get("common_mask")
    mask_summary: dict[str, Any] | None = None
    mask_scenes: dict[str, dict[str, Any]] = {}
    boundary_revision: int | None = None
    if isinstance(cm, dict):
        scenes = cm.get("scenes", [])
        if not matches(cm) or not isinstance(scenes, list):
            return None
        for scene in scenes:
            if not isinstance(scene, dict) or not matches(scene):
                return None
            day = scene_day(scene.get("datetime"))
            if day is None or day in mask_scenes or day not in selected:
                return None
            mask_scenes[day] = scene
        if mask_scenes and len(mask_scenes) != len(selected):
            return None
        mask_summary = {
            k: cm.get(k)
            for k in (
                "status",
                "reason",
                "field_mask_basis",
                "common_coverage_ratio",
                "min_common_coverage",
            )
        }
    masked: dict[str, dict[str, Any]] = {}
    for point in raw:
        if not isinstance(point, dict):
            continue
        day = scene_day(point.get("datetime"))
        if day is None or not matches(point):
            return None
        mean = _finite_mean(point)
        if day not in selected:
            continue
        if mean is None or point.get("quality_gate_passed", True) is not True or day in masked:
            return None
        if count > 1 and point.get("drone_image"):
            return None
        # A replacement on the same day is not the image selected in the plain read.
        scene = mask_scenes.get(day, {})
        original = by_day[day]
        # The common mean has a different denominator. The raw mean must be stable.
        if original["mean"] != mean:
            return None
        if (
            mask_summary
            and mask_summary["status"] == "ok"
            and not (original.get("scene_id") or original.get("source_uri"))
        ):
            return None
        for key in ("scene_id", "source_uri", "algorithm_version", "qa_mask_version"):
            reference = original.get(key)
            if reference != point.get(key) or (key in scene and scene[key] != reference):
                return None
            if reference is not None and (not isinstance(reference, str) or not reference.strip()):
                return None
        if original.get("geometry_revision") != point.get("geometry_revision"):
            return None
        for row in (original, point, scene):
            revision = row.get("geometry_revision")
            if revision is None:
                continue
            if type(revision) is not int or boundary_revision not in (None, revision):
                return None
            boundary_revision = revision
        common = point.get("common_mask_mean")
        if common is not None and (
            _finite_mean(point, "common_mask_mean") is None
            or (index == "ndvi" and not -1 <= common <= 1)
        ):
            return None
        if "common_mean" in scene and (
            isinstance(scene["common_mean"], bool) or scene["common_mean"] != common
        ):
            return None
        if isinstance(cm, dict) and cm.get("geometry_revision") is not None:
            revision = cm["geometry_revision"]
            if type(revision) is not int or boundary_revision not in (None, revision):
                return None
        # Legacy masks can omit per-scene metadata. An explicit status must
        # confirm that the producer actually used this scene for the mean.
        if common is not None and "status" in scene and scene["status"] != "used":
            return None
        masked[day] = {**point, "datetime": day, "mean": mean, "common_mask": mask_summary}
    # All selected images were readable in the first pass. A missing/refused image now
    # is an unavailable read, not a new (older or shorter) latest set.
    if len(masked) != len(selected):
        return None
    if (
        isinstance(cm, dict)
        and cm.get("status") == "ok"
        and all(p.get("common_mask_mean") is not None for p in masked.values())
        and not _consistent_mask_counts(cm, len(selected))
    ):
        return None
    return [masked[d] for d in selected]


async def start_imagery_backfill(
    field_id: str,
    *,
    tenant_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    return await raster_post_json(
        f"/v1/fields/{field_id}/imagery/backfill",
        tenant_id=tenant_id,
        payload=payload,
        timeout_s=60.0,
    )


async def get_imagery_backfill_status(
    field_id: str,
    run_id: int,
    *,
    tenant_id: str,
) -> dict[str, Any]:
    return await raster_get_json(
        f"/v1/fields/{field_id}/imagery/backfill/{run_id}",
        tenant_id=tenant_id,
        timeout_s=30.0,
    )


async def process_field_imagery_date(
    field_id: str,
    *,
    tenant_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """V8-05 PR2: يجدوِل معالجة مشهد مفرد لتاريخٍ اختاره المستخدم (زرّ «عالِج هذا التاريخ»).

    مسار خادميّ صريح — لا يُطلقه اختيار التاريخ. يعيد ``reused_existing_job`` عند وجود
    أصل/عنصر جاهز (لا معالجة مكرّرة)."""
    return await raster_post_json(
        f"/v1/fields/{field_id}/imagery/process-date",
        tenant_id=tenant_id,
        payload=payload,
        timeout_s=60.0,
    )


async def get_indicator_grid(
    field_id: str,
    *,
    tenant_id: str | None = None,
    index: str = "ndvi",
    date: str = "latest",
    grid: int | None = None,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    params: dict[str, Any] = {"index": index, "date": date}
    if grid is not None:
        params["grid"] = grid
    return await raster_get_json(
        f"/v1/fields/{field_id}/indicator-grid",
        tenant_id=tenant_id,
        params=params,
        timeout_s=timeout_s,
    )


async def get_field_terrain(
    field_id: str,
    *,
    include_surface: bool = False,
    tenant_id: str,
    bbox: list[float] | tuple[float, ...] | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if include_surface:
        params["include_surface"] = "true"
    if bbox and len(bbox) == 4:
        params["bbox"] = ",".join(str(v) for v in bbox)
    return await raster_get_json(
        f"/v1/fields/{field_id}/terrain",
        tenant_id=tenant_id,
        params=params,
        timeout_s=timeout_s,
    )


async def process_field_cdse(
    field_id: str,
    *,
    tenant_id: str,
    payload: dict[str, Any],
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Queue CDSE-backed field processing in raster-service."""
    return await raster_post_json(
        f"/v1/fields/{field_id}/process-cdse",
        tenant_id=tenant_id,
        payload=payload,
        timeout_s=timeout_s,
    )


async def get_best_imagery_scene(
    *,
    bbox: list[float] | tuple[float, ...],
    lookback_days: int,
    max_cloud_pct: float,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Return raster-service /v1/imagery/best response for a bbox."""
    return await raster_get_json(
        "/v1/imagery/best",
        params={
            "west": bbox[0],
            "south": bbox[1],
            "east": bbox[2],
            "north": bbox[3],
            "lookback_days": lookback_days,
            "max_cloud_pct": max_cloud_pct,
        },
        timeout_s=timeout_s,
    )


async def search_imagery_scenes(
    *,
    bbox: list[float] | tuple[float, ...],
    datetime_start: str,
    datetime_end: str,
    limit: int = 5,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Search raster-service imagery catalog for scheduler-driven automation."""
    return await raster_post_json(
        "/v1/imagery/search",
        payload={
            "bbox": list(bbox),
            "datetime_start": datetime_start,
            "datetime_end": datetime_end,
            "limit": limit,
        },
        timeout_s=timeout_s,
    )


async def process_field_from_stac(
    field_id: str,
    *,
    tenant_id: str,
    payload: dict[str, Any],
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Queue one indicator processing job from explicit STAC band hrefs."""
    return await raster_post_json(
        f"/v1/fields/{field_id}/process-from-stac",
        tenant_id=tenant_id,
        payload=payload,
        timeout_s=timeout_s,
    )


async def process_indicator_batch(
    *,
    tenant_id: str | None,
    payload: dict[str, Any],
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Queue raster-service batch indicator processing."""
    return await raster_post_json(
        "/v1/process/batch",
        tenant_id=tenant_id,
        payload=payload,
        timeout_s=timeout_s,
    )


async def enqueue_raster_cache_invalidation(
    field_id: str,
    *,
    tenant_id: str,
    reason: str,
    request_id: str,
    metadata: dict[str, Any] | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """D1: send a field cache-invalidation **command** to raster-service, the table owner.

    ``raster_cache_invalidations`` is owned by raster-service (db_ownership.yml); the
    platform used to INSERT into it directly from ``spatial_sync``. The command carries a
    deterministic ``request_id`` (idempotency key; raster-service reads it before inserting)
    so a retried command never enqueues twice. The tenant travels in the trusted ``X-Tenant-Id`` header **and**
    in the body: raster-service asserts they agree (403 otherwise).

    Short timeout on purpose: callers invoke this inside a field-write transaction and a
    hanging raster-service must not hold that transaction open for long.
    """
    return await raster_post_json(
        f"/v1/fields/{field_id}/cache-invalidations",
        tenant_id=tenant_id,
        payload={
            "tenant_id": str(tenant_id),
            "reason": reason,
            "request_id": request_id,
            "metadata": dict(metadata or {}),
        },
        timeout_s=timeout_s,
    )


async def register_cog_asset(
    *,
    tenant_id: str,
    payload: dict[str, Any],
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """D1: register a COG in ``raster_registry`` through its owner (raster-service).

    Returns raster-service's ``{"registered": true, "entry": {...}}`` — the catalogue row
    as persisted, which the platform turns into a STAC item. ``field_id`` is mandatory on
    the owner side (v114's unique key includes it; a NULL field never deduplicates).
    """
    return await raster_post_json(
        "/v1/registry/cogs",
        tenant_id=tenant_id,
        payload={**payload, "tenant_id": str(tenant_id)},
        timeout_s=timeout_s,
    )


async def get_job_result(
    job_id: str,
    *,
    tenant_id: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any] | None:
    """Best-effort job result fetch; returns None when result is not ready."""
    from fastapi import HTTPException

    try:
        return await raster_get_json(
            f"/v1/jobs/{job_id}/result",
            tenant_id=tenant_id,
            timeout_s=timeout_s,
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            return None
        raise


async def get_job_status(
    job_id: str,
    *,
    tenant_id: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any] | None:
    """Best-effort job **status** fetch; ``None`` when raster-service does not know the job.

    ``/v1/jobs/{id}`` answers as soon as the job is registered — including while it is
    still ``pending``/``processing`` — whereas ``/v1/jobs/{id}/result`` answers ``409``
    until the job is ``completed``. A caller that must wait for a background batch needs
    the former: the latter cannot distinguish "not finished yet" from "finished, empty".

    ``None`` (404) is **not** the same as "still running": the job is unknown to the
    replica that answered. Callers must keep the two apart rather than retrying blindly.
    """
    from fastapi import HTTPException

    try:
        return await raster_get_json(
            f"/v1/jobs/{job_id}",
            tenant_id=tenant_id,
            timeout_s=timeout_s,
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            return None
        raise


# ── Indicator grids for the field AI pack (pure; moved from api/routers/field_ai_context.py
#    so that router stays under the router-size ceiling) ─────────────────────────────────


def _utc_instant(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if hasattr(value, "isoformat"):
        value = value.isoformat()
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def observed_indicator_product(payload: Any, *, field_id: str, index: str) -> bool:
    """The raster service's own verdict: an observed, quality-passed product of this field and index."""
    product = payload.get("indicator_product") if isinstance(payload, dict) else None
    return (
        isinstance(product, dict)
        and product.get("quality_gate_passed") is True
        and payload.get("field_id") == field_id
        and payload.get("index") == index
        and product.get("estimated") is not True
    )


def raster_refused(payload: Mapping[str, Any]) -> bool:
    """Raster's gate said no to the image of a grid: cloud not accounted for, too few valid pixels,
    or a version that a newer, unreadable image replaced. It is for looking at only."""
    product = payload.get("indicator_product")
    return isinstance(product, dict) and product.get("quality_gate_passed") is False


def indicator_grid_from_payload(
    payload: Any,
) -> tuple[list[list[float]] | None, dict[str, Any] | None]:
    """Pure extraction of a *real* indicator grid + quality from a raster indicator-grid
    response (v62.3-C). Returns ``(None, None)`` unless the payload carries a real
    (non-synthetic) 2D grid, so simulation fallbacks never masquerade as evidence.

    Never fabricates: only quality keys actually present in the payload are copied;
    absent metrics are omitted. The v62.3-B quality fields
    (``valid_pixel_ratio``/``coverage_ratio``/``cloud_cover``) are read defensively
    since that slice lands in parallel and may not yet be populated.
    """
    if not isinstance(payload, dict):
        return None, None
    if payload.get("real_data") is not True:
        return None, None  # simulation / unknown ⇒ degrade to no grid (today's behavior)
    if raster_refused(payload):
        return None, None  # raster shows this image and refuses it as a measurement
    grid = payload.get("grid")
    if not (isinstance(grid, list) and grid and all(isinstance(r, list) for r in grid)):
        return None, None
    quality: dict[str, Any] = {}
    for key in (
        "cloud_cover",
        "cloud_pct",
        "valid_pixel_ratio",
        "coverage_ratio",
        "scene_id",
        "source_resolution_m",
        "asset_id",
    ):
        val = payload.get(key)
        if val is not None:
            quality[key] = val
    product = payload.get("indicator_product")
    provenance = product.get("provenance") if isinstance(product, dict) else None
    if isinstance(provenance, dict) and provenance.get("scene_id"):
        quality["scene_id"] = provenance["scene_id"]
        if (
            payload.get("signed_ndvi_verified") is True
            and payload.get("index") == "ndvi"
            and product.get("quality_gate_passed") is True
            and product.get("estimated") is False
            and product.get("field_id") == payload.get("field_id")
            and product.get("index") == "ndvi"
            and provenance.get("algorithm_version")
            and provenance.get("qa_mask_version")
        ):
            # The full-resolution COG mean is distinct from the display grid's mean.
            stats = payload.get("stats")
            if payload.get("stats_basis") == "source_pixels" and isinstance(stats, dict):
                mean = stats.get("mean")
                if type(mean) in (float, int) and -1 <= mean <= 1:
                    quality["source_pixel_mean"] = mean
            quality.update(
                signed_ndvi_verified=True,
                algorithm_version=provenance["algorithm_version"],
                qa_mask_version=provenance["qa_mask_version"],
            )
    acq = payload.get("acquisition_date") or payload.get("date")
    if isinstance(provenance, dict):
        acq = provenance.get("acquisition_datetime") or provenance.get("capture_datetime") or acq
    instant = _utc_instant(acq)
    if instant:
        quality["acquisition_date"] = instant.astimezone(UTC).date().isoformat()
    for key in ("grid_identity", "bbox"):
        if payload.get(key) is not None:
            quality[key] = payload[key]
    return grid, (quality or None)


def approved_field_mean(
    payload: Any, *, field_id: str, index: str
) -> tuple[float, date_type, int | None] | None:
    """The field's mean from an indicator-grid answer that raster approved as a measurement, the
    day of its image and the boundary it was cut on. ``None`` without the approval or the day."""
    if not observed_indicator_product(payload, field_id=field_id, index=index):
        return None
    _grid, quality = indicator_grid_from_payload(payload)
    acquired = (quality or {}).get("acquisition_date")
    mean = (payload.get("stats") or {}).get("mean")
    if acquired is None or type(mean) not in (int, float) or not math.isfinite(mean):
        return None
    revision = (payload.get("grid_identity") or {}).get("geometry_revision")
    return float(mean), date_type.fromisoformat(acquired), revision


class NoApprovedImageYet(ValueError):
    """Raster read the images it could and approves none so far, without proof that none will come."""


def _check_absence_days(answer, since, before):
    """Match the lookup, even when there were no scenes to put in the selected window."""
    expected = {
        "since": since.isoformat() if since else "",
        "before": before.isoformat() if before else "",
    }
    # Only the bounded lookup can authorize removal of a stored day. An older
    # producer that does not echo the lookup cannot establish that fact.
    if (before is not None or "query_window" in answer) and answer.get("query_window") != expected:
        raise ValueError("unproven raster absence window")

    window = answer.get("window", {})
    if window.get("next_before") is not None:
        raise ValueError("incomplete raster absence")
    dates = answer.get("requested_dates", [])
    if not isinstance(dates, list):
        raise ValueError("invalid requested dates")
    today = datetime.now(UTC).date()
    for raw in dates:
        if not isinstance(raw, str):
            raise ValueError("invalid requested day")
        day = date_type.fromisoformat(raw)
        if (
            day.isoformat() != raw
            or day > today
            or (since and day < since)
            or (before and day >= before)
        ):
            raise ValueError("raster absence for another day")
    if dates != sorted(set(dates)):
        raise ValueError("inconsistent selected dates")
    # 'from' and 'to' are the first and last selected dates (both inclusive),
    # not the original query. Both are null for an archive outside the window.
    bounds = {"from": dates[0] if dates else None, "to": dates[-1] if dates else None}
    if any(key in window and window[key] != value for key, value in bounds.items()):
        raise ValueError("inconsistent raster absence dates")
    for key in ("dates_in_range", "dates_selected"):
        count = window.get(key, len(dates))
        if type(count) is not int or count != len(dates):
            raise ValueError("incomplete raster absence dates")


def _approved_scope(answer, field_id, tenant_id, *, since=None, before=None):
    # Older envelopes omit tenant_id; never accept an explicit contradiction,
    # including when the response would withdraw a previously recorded value.
    if (
        not isinstance(answer, dict)
        or not tenant_id
        or not tenant_id.strip()
        or not field_id
        or not field_id.strip()
        or answer.get("field_id") != field_id
        or answer.get("index") != "ndvi"
        or answer.get("tenant_id", tenant_id) != tenant_id
    ):
        raise ValueError("raster answered for something else")
    _check_observation_status(answer)
    # A confirmed empty response can withdraw a stored measurement. Older
    # producers omit flags, but contradictory or incomplete reads prove nothing.
    if answer.get("points") == [] and answer.get("absence_confirmed") is True:
        window = answer.get("window", {})
        if (
            answer.get("available", False) is not False
            or answer.get("real_data", False) is not False
            or answer.get("unreadable_dates", []) != []
            or not isinstance(window, dict)
            or window.get("truncated", False) is not False
        ):
            raise ValueError("inconsistent raster absence")
        _check_absence_days(answer, since, before)


def _approved_observation(point, field_id, tenant_id):
    if (
        not isinstance(point, dict)
        or point.get("quality_gate_passed") is not True
        or point.get("tenant_id", tenant_id) != tenant_id
        or point.get("field_id", field_id) != field_id
        or point.get("index", "ndvi") != "ndvi"
    ):
        raise ValueError("raster showed an image without approving it")
    revision = point.get("geometry_revision")
    if revision is not None and (type(revision) is not int or revision < 0):
        raise ValueError("invalid boundary revision")
    mean = _finite_mean(point)
    if mean is None or not -1 <= mean <= 1:
        raise ValueError("raster approved an image without an NDVI figure")
    raw = point.get("datetime")
    if not isinstance(raw, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[Tt ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?(?:Z|[+-][0-9]{2}:?[0-5][0-9])?)?",
        raw,
    ):
        raise ValueError("invalid observation day")
    try:
        instant = datetime.fromisoformat(raw)
        day = instant.astimezone(UTC).date() if instant.tzinfo else instant.date()
    except OverflowError as exc:
        raise ValueError("invalid observation day") from exc
    if day > datetime.now(UTC).date():
        raise ValueError("raster answered about another day")
    return mean, day


async def newest_approved_ndvi(
    field_id: str, *, tenant_id: str, since: date_type, before: date_type | None = None
) -> tuple[float, date_type, int | None] | None:
    """The field's newest NDVI mean in ``[since, before)`` that raster approves today, the day of
    its image and the boundary it was cut on. ``None`` only when raster says it looked at every
    image there, approves none and has none on its way. Any other answer raises: a value must not
    be withdrawn on it."""
    if type(since) is not date_type or (
        before is not None and (type(before) is not date_type or before <= since)
    ):
        raise ValueError("invalid raster lookup interval")
    params = {"index": "ndvi", "validated_ndvi": "true", "latest": 1, "grid": 32}
    params |= {"since": since.isoformat()} | ({"before": before.isoformat()} if before else {})
    answer = await raster_get_json(
        f"/v1/fields/{field_id}/timeseries", tenant_id=tenant_id, params=params, timeout_s=20.0
    )
    _approved_scope(answer, field_id, tenant_id, since=since, before=before)
    points = answer.get("points")
    if points == [] and answer.get("absence_confirmed") is True:
        return None
    if points == [] and answer.get("absence_confirmed") is False:
        raise NoApprovedImageYet("raster approves no image of these days so far")
    if not (isinstance(points, list) and len(points) == 1 and isinstance(points[0], dict)):
        raise ValueError("raster did not answer about approved images")
    mean, day = _approved_observation(points[0], field_id, tenant_id)
    if day < since or (before is not None and day >= before):
        raise ValueError("raster answered about another day")
    return mean, day, points[0].get("geometry_revision")


async def approved_ndvi_points(
    field_id: str, *, tenant_id: str, count: int, timeout_s: float = 20.0
) -> list[dict[str, Any]]:
    """The field's newest ``count`` NDVI points that raster approves today, newest first, each with
    the scene and boundary it was measured on. ``[]``: raster says it looked at every image and
    approves none. An outage, or none approved so far, raises.

    A point raster does not approve by name is an answer to another question, so it is refused."""
    if type(count) is not int or count < 1:
        raise ValueError("expected a positive approved observation count")
    params = {"index": "ndvi", "validated_ndvi": "true", "latest": count}
    async with asyncio.timeout(timeout_s):  # of the whole answer: httpx counts each read anew
        answer = await raster_get_json(
            f"/v1/fields/{field_id}/timeseries",
            tenant_id=tenant_id,
            params=params,
            timeout_s=timeout_s,
        )
    _approved_scope(answer, field_id, tenant_id)
    points = answer.get("points")
    if not isinstance(points, list) or (not points and answer.get("absence_confirmed") is not True):
        raise ValueError("raster did not answer about approved images")
    approved = []
    for point in points:
        mean, day = _approved_observation(point, field_id, tenant_id)
        approved.append(point | {"mean": mean, "datetime": day.isoformat()})
    return sorted(approved, key=lambda p: p["datetime"], reverse=True)[:count]


def zoning_grid_metadata(quality: dict[str, Any]) -> dict[str, Any] | None:
    """Grid identity shared by every index grid that zoning may combine."""
    keys = ("grid_identity", "bbox", "scene_id", "acquisition_date")
    if not all(quality.get(key) for key in keys):
        return None
    return {key: quality[key] for key in keys}


async def season_state_scene(field_id, tenant, start, end):
    """Use one processed acquisition. Different scenes on the same day do not corroborate.

    An outage of the catalogue or of NDVI is raised. NDMI only adds to the scene: when it cannot
    be read the scene stands without it, and ``ndmi_unavailable`` says why.
    """
    import asyncio
    from datetime import datetime

    _check_raster_header()
    try:
        catalogue = await get_available_dates(field_id, tenant_id=tenant, index="ndvi", limit=500)
    except Exception as exc:  # noqa: BLE001 — raise outside the handler to discard private details
        if getattr(exc, "status_code", None) == 404:
            return {}
        reason = _raster_reason(exc)
    else:
        reason = None
    if reason:
        raise _raster_outage(reason)
    if catalogue.get("field_id") != field_id or not isinstance(catalogue.get("dates"), list):
        raise _raster_outage()
    candidates = []
    for row in catalogue["dates"]:
        if not isinstance(row, dict) or row.get("has_cog") is not True:
            continue
        try:
            day = datetime.strptime(row["date"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        if start <= day <= end:
            candidates.append(day.isoformat())
    if not candidates:
        return {}
    day = max(candidates)
    ndvi, ndmi = await asyncio.gather(
        *(
            get_field_timeseries(
                field_id, tenant_id=tenant, index=index, dates=day, drone_images=True
            )
            for index in ("ndvi", "ndmi")
        ),
        return_exceptions=True,
    )
    if isinstance(ndvi, BaseException):
        raise ndvi
    unread = {}
    if isinstance(ndmi, BaseException):
        unread, ndmi = {"ndmi_unavailable": _raster_reason(ndmi)}, []
    scene = next(
        (row for row in ndvi if row.get("datetime") == day and row.get("mean") is not None), None
    )
    if not scene:
        return {}
    water = next(
        (
            row
            for row in ndmi
            if row.get("datetime") == day
            and scene.get("scene_id")
            and row.get("scene_id") == scene["scene_id"]
            and row.get("geometry_revision") == scene.get("geometry_revision")
            and row.get("mean") is not None
            and (row.get("valid_pixel_ratio") is None or row["valid_pixel_ratio"] >= 0.6)
            and (row.get("cloud_pct") is None or row["cloud_pct"] <= 35)
        ),
        {},
    )
    return {**scene, "ndmi": water.get("mean"), **unread}


# ────────────────────────────────────────────────────────────────────────────
# Catalog and backfill state transitions. The caller owns the RLS transaction.
#
# Keep CDSE retry eligibility, radiometry holds, tenant-scoped deduplication and
# recovery counters here. Never accept caller SQL or start a separate connection.
# ────────────────────────────────────────────────────────────────────────────


async def start_search(conn: Connection, run_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_runs SET status='searching',cdse_retry_due_at=now(),updated_at=now() WHERE id=$1
        """,
        run_id,
    )


async def finish_search(conn: Connection, run_id: int, months: int, selected: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_runs SET status='queued', months_scanned=$2, scenes_selected=$3, updated_at=now()
          WHERE id=$1
        """,
        run_id,
        months,
        selected,
    )


async def start_processing(conn: Connection, run_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_runs SET status='processing', updated_at=now() WHERE id=$1
        """,
        run_id,
    )


async def migrate_item_key(
    conn: Connection, tenant_id: UUID | str, legacy_key: str, key: str
) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_run_items SET idempotency_key=$3
          WHERE tenant_id=$1::uuid AND idempotency_key=$2
          AND NOT EXISTS (SELECT 1 FROM backfill_run_items b2
          WHERE b2.tenant_id=$1::uuid AND b2.idempotency_key=$3)
        """,
        tenant_id,
        legacy_key,
        key,
    )


async def enqueue_item(
    conn: Connection,
    run_id: int,
    tenant_id: UUID | str,
    field_id: str,
    scene_id: str,
    index_name: str,
    acquisition_date: str,
    key: str,
    status: str,
    provider: str,
) -> int | None:
    return await owner_db(conn).fetchval(
        """
        INSERT INTO backfill_run_items (
            run_id, tenant_id, field_id, scene_id, index_name, acquisition_date,
            provider, idempotency_key, status
        ) VALUES ($1, $2::uuid, $3, $4, $5, $6::text::date, $9, $7, $8)
        ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
        RETURNING id
        """,
        run_id,
        tenant_id,
        field_id,
        scene_id,
        index_name,
        acquisition_date,
        key,
        status,
        provider,
    )


async def skip_ready_item(conn: Connection, tenant_id: UUID | str, key: str, run_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_run_items SET status='skipped',processed_at=now(),error=NULL
          WHERE tenant_id=$1::uuid AND idempotency_key=$2 AND run_id=$3
          AND status IN ('queued','processing')
        """,
        tenant_id,
        key,
        run_id,
    )


async def retry_item(
    conn: Connection, run_id: int, tenant_id: UUID | str, key: str, protected_error: str
) -> int | None:
    return await owner_db(conn).fetchval(
        """
        UPDATE backfill_run_items
           SET run_id=$1, status='queued', job_id=NULL, error=NULL,
               processed_at=NULL
         WHERE tenant_id=$2::uuid AND idempotency_key=$3
           AND (run_id=$1 OR status IN ('failed','skipped','persisted'))
           AND (error IS NULL OR NOT starts_with(error, $4))
         RETURNING id
        """,
        run_id,
        tenant_id,
        key,
        protected_error,
    )


async def start_item(conn: Connection, item_id: int, job_id: str) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_run_items SET status='processing', job_id=$2 WHERE id=$1
        """,
        item_id,
        job_id,
    )


async def finish_item(conn: Connection, item_id: int, status: str, error: str | None) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_run_items SET status=$2, processed_at=now(), error=$3 WHERE id=$1
        """,
        item_id,
        status,
        error,
    )


async def finish_scan(
    conn: Connection,
    run_id: int,
    status: str,
    scheduled: int,
    persisted: int,
    failed: int,
    skipped: int,
) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_runs SET status=$2, error=NULL, cdse_retry_due_at=NULL, jobs_scheduled=$3, items_persisted=$4, items_failed=$5, items_skipped=$6, updated_at=now()
          WHERE id=$1
        """,
        run_id,
        status,
        scheduled,
        persisted,
        failed,
        skipped,
    )


async def skip_scene(conn: Connection, item_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_run_items SET status='skipped', processed_at=now(), error=NULL WHERE id=$1
        """,
        item_id,
    )


async def fail_scene(conn: Connection, item_id: int, error: str) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_run_items SET status='failed', processed_at=now(), error=$2 WHERE id=$1
        """,
        item_id,
        error,
    )


async def finish_scene(
    conn: Connection,
    run_id: int,
    status: str,
    scheduled: int,
    persisted: int,
    failed: int,
    skipped: int,
    selected: int,
) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_runs SET status=$2, error=NULL, cdse_retry_due_at=NULL, jobs_scheduled=$3, items_persisted=$4, items_failed=$5, items_skipped=$6, scenes_selected=$7, months_scanned=1, updated_at=now()
          WHERE id=$1
        """,
        run_id,
        status,
        scheduled,
        persisted,
        failed,
        skipped,
        selected,
    )


async def save_plan(conn: Connection, run_id: int, plan: str) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_runs SET cdse_scene_plan=$2::jsonb WHERE id=$1
        """,
        run_id,
        plan,
    )


async def fail_pending_items(conn: Connection, run_id: int, reason: str) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_run_items SET status='failed', processed_at=now(), error=$2
          WHERE run_id=$1
          AND status IN ('queued','processing')
        """,
        run_id,
        reason,
    )


async def fail_run(conn: Connection, run_id: int, reason: str) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_runs SET status='failed', error=$2, cdse_retry_due_at=NULL, updated_at=now(),
                jobs_scheduled=(SELECT count(*) FROM backfill_run_items WHERE run_id=$1 AND job_id IS NOT NULL),
                items_failed=(SELECT count(*) FROM backfill_run_items WHERE run_id=$1 AND status='failed'),
                items_persisted=(SELECT count(*) FROM backfill_run_items WHERE run_id=$1 AND status='persisted'),
                items_skipped=(SELECT count(*) FROM backfill_run_items WHERE run_id=$1 AND status='skipped') WHERE id=$1
        """,
        run_id,
        reason,
    )


async def defer_run(
    conn: Connection,
    run_id: int,
    reason: str,
    delay: float,
    max_age: float,
    pending_plan: str | None,
) -> int | None:
    return await owner_db(conn).fetchval(
        """
        UPDATE backfill_runs SET status='retry_wait', error=$2,
                    cdse_retry_started_at=COALESCE(cdse_retry_started_at,now()), cdse_retry_attempts=cdse_retry_attempts+1,
                    cdse_retry_due_at=now()+make_interval(secs=>$3), updated_at=now(),
                    cdse_scene_plan=COALESCE(cdse_scene_plan,$5::jsonb)
                    WHERE id=$1 AND now()+make_interval(secs=>$3) <= COALESCE(cdse_retry_started_at,now())+make_interval(secs=>$4)
                    RETURNING id
        """,
        run_id,
        reason,
        delay,
        max_age,
        pending_plan,
    )


async def reset_items(conn: Connection, run_id: int, reason: str) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE backfill_run_items SET status='queued', error=$2 WHERE run_id=$1 AND status='processing'
        """,
        run_id,
        reason,
    )


async def record_scene(
    conn: Connection,
    tenant_id: UUID | str,
    scene_id: str,
    collection: str,
    captured_at: str | None,
    bbox: str | None,
    cloud_pct: float | None,
    quality_score: int | None,
    assets: str,
    raw_item: str,
) -> str:
    return await owner_db(conn).execute(
        """
        INSERT INTO stac_item_registry (
            tenant_id, scene_id, collection, captured_at, bbox,
            cloud_pct, quality_score, assets, raw_item
        ) VALUES (
            $1::uuid, $2, $3, $4::text::timestamptz, $5::jsonb,
            $6, $7, COALESCE($8::jsonb, '{}'::jsonb), COALESCE($9::jsonb, '{}'::jsonb)
        )
        ON CONFLICT (tenant_id, scene_id)
        DO UPDATE SET
            collection = EXCLUDED.collection,
            captured_at = EXCLUDED.captured_at,
            bbox = EXCLUDED.bbox,
            cloud_pct = EXCLUDED.cloud_pct,
            quality_score = EXCLUDED.quality_score,
            assets = EXCLUDED.assets,
            raw_item = EXCLUDED.raw_item
        """,
        tenant_id,
        scene_id,
        collection,
        captured_at,
        bbox,
        cloud_pct,
        quality_score,
        assets,
        raw_item,
    )


async def plan_backfill(
    conn: Connection,
    tenant_id: UUID | str,
    field_id: str,
    preset: str | None,
    from_date: str | None,
    to_date: str | None,
    months: int | None,
    indices: str,
    max_cloud: float | None,
    revision: int | None,
    polygon: str | None,
    mask: bool,
    limit: int,
    source: str,
    run_kind: str,
    plan: str | None,
) -> int | None:
    return await owner_db(conn).fetchval(
        """
        INSERT INTO backfill_runs (
            tenant_id, field_id, preset, from_date, to_date, months, indices,
            max_cloud_pct, geometry_revision, clip_polygon_geojson, apply_cloud_mask,
            limit_per_month, source, run_kind, status, cdse_scene_plan
        ) VALUES (
            $1::uuid, $2, $3, $4::text::date, $5::text::date, $6, COALESCE($7::jsonb, '[]'::jsonb),
            $8, $9, $10::jsonb, $11, $12, $13, $14, 'planned', $15::jsonb
        )
        RETURNING id
        """,
        tenant_id,
        field_id,
        preset,
        from_date,
        to_date,
        months,
        indices,
        max_cloud,
        revision,
        polygon,
        mask,
        limit,
        source,
        run_kind,
        plan,
    )


async def plan_single_scene(
    conn: Connection,
    tenant_id: UUID | str,
    field_id: str,
    acquisition_date: str,
    indices: str,
    max_cloud: float | None,
    revision: int | None,
    polygon: str | None,
    mask: bool,
    plan: str | None,
) -> int | None:
    return await owner_db(conn).fetchval(
        """
        INSERT INTO backfill_runs (
            tenant_id, field_id, preset, from_date, to_date, months, indices,
            max_cloud_pct, geometry_revision, clip_polygon_geojson, apply_cloud_mask,
            limit_per_month, source, run_kind, status, cdse_scene_plan
        ) VALUES (
            $1::uuid, $2, 'single_scene', $3::text::date, $3::text::date, 1,
            COALESCE($4::jsonb, '[]'::jsonb), $5, $6, $7::jsonb, $8, 1, 'sentinel-2',
            'single_scene', 'planned', $9::jsonb
        )
        RETURNING id
        """,
        tenant_id,
        field_id,
        acquisition_date,
        indices,
        max_cloud,
        revision,
        polygon,
        mask,
        plan,
    )


async def reclaim_scene(
    conn: Connection, run_id: int, tenant_id: UUID | str, key: str, protected_error: str
) -> int | None:
    return await owner_db(conn).fetchval(
        """
        UPDATE backfill_run_items SET run_id=$1, status='queued', job_id=NULL, error=NULL, processed_at=NULL
          WHERE tenant_id=$2::uuid AND idempotency_key=$3
          AND (error IS NULL OR NOT starts_with(error, $4))
          RETURNING id
        """,
        run_id,
        tenant_id,
        key,
        protected_error,
    )


async def drop_empty_plan(conn: Connection, run_id: int) -> str:
    return await owner_db(conn).execute(
        """
        DELETE FROM backfill_runs
          WHERE id=$1 AND run_kind='single_scene'
          AND NOT EXISTS (SELECT 1 FROM backfill_run_items
          WHERE run_id=$1)
        """,
        run_id,
    )


async def enqueue_scene(
    conn: Connection,
    run_id: int,
    tenant_id: UUID | str,
    field_id: str,
    scene_id: str,
    index_name: str,
    acquisition_date: str,
    provider: str,
    key: str,
) -> int | None:
    return await owner_db(conn).fetchval(
        """
        INSERT INTO backfill_run_items (
            run_id, tenant_id, field_id, scene_id, index_name, acquisition_date,
            provider, idempotency_key, status
        ) VALUES ($1, $2::uuid, $3, $4, $5, $6::text::date, $7, $8, 'queued')
        ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
        RETURNING id
        """,
        run_id,
        tenant_id,
        field_id,
        scene_id,
        index_name,
        acquisition_date,
        provider,
        key,
    )
