"""Batch the three freshness signals on the caller's tenant-scoped connection."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from core.field_completeness import _freshness_score
from core.operational_truth import HISTORY_OWNER as SOURCE
from core.operational_truth import content_digest
from fastapi import HTTPException

from api import weather_service_client as weather
from api.onboarding import _require_bootstrap_tenant, rollout
from api.onboarding import bootstrap_geometry_digest as geometry_hash
from api.soil_telemetry import pick_latest_soil_moisture
from shared.field_bootstrap import HANDLER_TIMEOUT_SECONDS
from shared.historical_weather_contract import HistoricalWeatherIn, HistoricalWeatherPayload

# Only an observation known at fetch time can establish measurement age.
# Check JSON type before casting, then bound the numeric value before converting to a timestamp.
WEATHER_OBSERVED_AT_SQL = """
    CASE WHEN jsonb_typeof(c.data_json->'observed_at_epoch') = 'number' THEN
        CASE WHEN (c.data_json->>'observed_at_epoch')::numeric BETWEEN 0 AND
                  LEAST(32503680000, extract(epoch FROM c.fetched_at), extract(epoch FROM now()))
             THEN to_timestamp((c.data_json->>'observed_at_epoch')::float8) END END
"""

PAGE_SIZE = 100
#: How long one pass may ask the owner of the weather, over all its ranges. The rest of the step's
#: own limit is for the database: a step that is cut off counts a wait as a failure.
_ASK_SECONDS = HANDLER_TIMEOUT_SECONDS - 5


async def read_freshness_page(
    conn, tenant_id: str, after: str | None
) -> list[tuple[str, float | None, float | None, float | None]]:
    """Read ordered (field_id, NDVI, soil, weather) rows. Timestamps are epoch seconds."""
    # A distinct continuation statement keeps the cursor in the index condition even when
    # PostgreSQL switches a frequently reused prepared statement to a generic plan.
    params = [tenant_id, PAGE_SIZE]
    cursor_filter = ""
    if after is not None:
        cursor_filter = "AND field_id > $3"
        params.append(after)

    fields = await conn.fetch(
        f"""
        WITH page AS (
            SELECT field_id FROM fields
            WHERE tenant_id = $1::uuid {cursor_filter}
            ORDER BY field_id
            LIMIT $2
        )
        SELECT p.field_id,
               extract(epoch FROM i.last_ndvi_date::timestamp)::float8 AS ndvi_at,
               extract(epoch FROM w.weather_at)::float8 AS weather_at
        FROM page p
        LEFT JOIN imagery_automation_fields i ON i.field_id = p.field_id AND i.tenant_id = $1
        LEFT JOIN LATERAL (
            -- Preserve the legacy sweep's fetch fallback. Only the field projection can
            -- qualify an observation for automatic use.
            SELECT COALESCE({WEATHER_OBSERVED_AT_SQL}, c.fetched_at) AS weather_at
            FROM weather_automation_locations l JOIN weather_automation_cache c USING (location_key)
            WHERE l.field_id = p.field_id AND c.fetched_at IS NOT NULL
              -- v309: the cell's cache is shared; a fetch before this field's registration
              -- exists only because another tenant held the cell, so it does not count.
              AND (l.registered_at IS NULL OR c.fetched_at >= l.registered_at)
            ORDER BY c.fetched_at DESC, c.location_key
            LIMIT 1
        ) w ON true
        ORDER BY p.field_id
        """,
        *params,
    )
    if not fields:
        return []

    # Keep the same per-field candidate window and value/unit validation as _latest_soil_moisture.
    soils = await conn.fetch(
        """
        SELECT f.field_id, s.value, s.unit, s.recorded_at
        FROM unnest($1::text[]) AS f(field_id)
        CROSS JOIN LATERAL (
            SELECT o.value_json AS value, o.unit, o.observed_at AS recorded_at
            FROM soil_observations o
            WHERE o.tenant_id = $2::uuid AND o.field_id = f.field_id
              AND o.property = 'soil_moisture' AND o.source_type = 'sensor'
              AND o.quality_status <> 'rejected'
              AND NOT EXISTS (SELECT 1 FROM soil_observation_supersessions r
                               WHERE r.tenant_id = o.tenant_id
                                 AND r.superseded_observation_id = o.observation_id)
            ORDER BY o.observed_at DESC
            LIMIT 50
        ) s
        """,
        [field["field_id"] for field in fields],
        tenant_id,
    )
    by_field = defaultdict(list)
    for soil in soils:
        by_field[soil["field_id"]].append(soil)

    result = []
    for field in fields:
        field_id = field["field_id"]
        reading = pick_latest_soil_moisture(by_field[field_id])
        soil_at = reading.recorded_at.timestamp() if reading else None
        result.append((field_id, field["ndvi_at"], soil_at, field["weather_at"]))
    return result


# Per-field daily weather evidence (v209). Owner calls run between tenant transactions.
FLAG = "ADVISOR_WEATHER_HISTORY_ENABLED"
ACTOR = "system:advisor-weather-history"
_ONE_DAY = timedelta(days=1)
_PASS_RANGES = 4
_GRID_FIELDS = (
    "requested_location",
    "source_grid_location",
    "source_kind",
    "source_elevation_m",
    "utc_offset_seconds",
)


def history_enabled(tenant_id=None) -> bool:
    tenants = rollout(FLAG)
    return bool(tenants) if tenant_id is None else tenant_id in tenants


def _geometry(value):
    geometry = json.loads(value) if isinstance(value, str) else value
    if not isinstance(geometry, dict) or geometry.get("type") not in {"Polygon", "MultiPolygon"}:
        raise ValueError("history_geometry_missing")
    return geometry, geometry_hash(geometry)


def _dates(start, end):
    if not 0 <= (end - start).days < 1825 or end >= datetime.now(UTC).date():
        raise ValueError("history_requires_closed_days")
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _missing_ranges(missing):
    """Contiguous absent dates only. Never pay to refetch a day we already have."""
    if missing:
        start = prev = missing[0]
        for day in missing[1:]:
            if day != prev + _ONE_DAY:
                yield start, prev
                start = day
            prev = day
        yield start, prev


def _ranges_for_pass(missing):
    """At most ``_PASS_RANGES`` gaps: the newest always, the others drawn at random.

    Some gaps never fill (the owner has no reading for that day). In a fixed order, that many of
    them at the front would stop every later day from being fetched.
    """
    ranges = list(_missing_ranges(missing))
    if len(ranges) <= _PASS_RANGES:
        return ranges[::-1]
    return [ranges[-1], *random.sample(ranges[:-1], _PASS_RANGES - 1)]


async def _check_field(conn, tenant_id, field_id, digest, *, lock=False):
    from api.gis_geometry_guard import guard_field_geometry

    await _require_bootstrap_tenant(conn, tenant_id)
    row = await conn.fetchrow(
        "SELECT geometry, lat, lon FROM fields WHERE tenant_id=$1::uuid AND field_id=$2"
        + (" FOR SHARE" if lock else ""),
        tenant_id,
        field_id,
    )
    if not row or row["lat"] is None or row["lon"] is None:
        raise ValueError("history_centroid_missing")
    obj, actual = _geometry(row["geometry"])
    if actual != digest:
        raise ValueError("history_geometry_changed")
    # Use the same point as the subscription and current weather. The v9 field
    # stores the guard centroid to six decimal places, not a vertex average.
    lat, lon = float(row["lat"]), float(row["lon"])
    expected = guard_field_geometry(obj).centroid
    if not all(
        math.isclose(a, b, abs_tol=5.01e-7, rel_tol=0.0)
        for a, b in zip((lat, lon), expected, strict=True)
    ):
        raise ValueError("history_centroid_mismatch")
    return {"lat": lat, "lon": lon}


async def _rows(conn, tenant_id, field_id, digest, start, end, *, include_payload=False):
    records = await conn.fetch(
        """SELECT observed_on, CASE WHEN $8::boolean THEN payload END AS payload,
                  quality, content_hash
             FROM historical_weather_daily h
            WHERE tenant_id=$1::uuid AND field_id=$2 AND source=$3 AND ingested_by=$4
              AND payload->'provider_metadata'->>'geometry_digest'=$5
              AND observed_on BETWEEN $6 AND $7 AND available_at <= clock_timestamp()
              AND quality IN ('validated','provisional')
              AND NOT EXISTS (SELECT 1 FROM historical_weather_daily n
                               WHERE n.tenant_id=h.tenant_id AND n.field_id=h.field_id
                               AND n.supersedes_record_id=h.record_id AND n.available_at <= now())
            ORDER BY observed_on""",
        tenant_id,
        field_id,
        SOURCE,
        ACTOR,
        digest,
        start,
        end,
        include_payload,
    )
    return {r["observed_on"]: r for r in records}


def _grid_provenance(view, point):
    """Keep unknown grid attributes null. The field point is never a measured grid cell."""

    def finite(value):
        return type(value) in (float, int) and math.isfinite(value)

    if (
        view.get("product") != "historical"
        or view.get("source_kind") != "model_grid_cell"
        or not isinstance(view.get("source"), str)
        or not view["source"].strip()
        or view.get("location") != point
        or view.get("requested_location") != point
    ):
        raise ValueError("history_owner_mismatch")
    grid = view.get("source_grid_location")
    elevation = view.get("source_elevation_m")
    offset = view.get("utc_offset_seconds")
    if grid is not None and (
        not isinstance(grid, dict)
        or set(grid) != {"lat", "lon"}
        or not finite(grid["lat"])
        or abs(grid["lat"]) > 90
        or not finite(grid["lon"])
        or abs(grid["lon"]) > 180
    ):
        raise ValueError("history_invalid_grid")
    if elevation is not None and not finite(elevation):
        raise ValueError("history_invalid_elevation")
    if offset is not None and (type(offset) is not int or abs(offset) > 18 * 3600):
        raise ValueError("history_invalid_offset")
    return {key: view.get(key) for key in _GRID_FIELDS}


# The owner words these for the whole range. A day that has its readings carries neither: which days
# are absent is counted again from the archive each time it is read. A sentence the owner words
# another way is kept, so the reader is warned once too often and never too seldom.
_RANGE_ONLY = ("days are missing expected fields", "absent from the provider response")


def _day_quality(quality, missing_fields, day):
    """Validated when the owner's only complaint about the range does not concern this day."""
    if quality == "validated":
        return True
    if quality == "degraded" and not missing_fields:
        return False  # degraded for a reason the owner does not name by field
    return all(day.get(name) is not None for name in missing_fields)


def _day_rows(view, start, end, point, digest, tenant_id, field_id):
    """Only keep complete measurements, each with the quality of its own day."""

    grid = _grid_provenance(view, point)
    coverage = view.get("coverage") or {}
    quality = view.get("quality_status")
    if (
        view.get("derived_from") != "canonical_weather_state"
        or not all(
            isinstance(view.get(key), str) and view[key].strip()
            for key in ("canonical_state_id", "source_snapshot_id")
        )
        or quality not in {"validated", "degraded", "degraded_incomplete_coverage", "insufficient"}
        or coverage.get("period_start") != start.isoformat()
        or coverage.get("period_end") != end.isoformat()
    ):
        raise ValueError("history_owner_mismatch")
    readings = weather.daily_from_view(view)
    expected = (end - start).days + 1
    if (
        len(readings) != len(view["days"])
        or coverage.get("observed_days") != len(readings)
        or coverage.get("expected_days") != expected
        or coverage.get("missing_days") != expected - len(readings)
        or (quality == "validated" and expected != len(readings))
        or (quality == "insufficient" and readings)
    ):
        raise ValueError("history_coverage_mismatch")
    metadata = {
        k: view.get(k)
        for k in (
            "canonical_state_id",
            "source_snapshot_id",
            "source",
            "model",
            "timezone",
            "location",
            "product",
            "quality_status",
            "limitations",
            "coverage",
            "derived_from",
        )
    }
    metadata.update(grid, geometry_digest=digest)
    missing_fields = view.get("days_missing_fields") or []
    raw_days = {d["date"]: d for d in view["days"]}
    whole = [
        text
        for text in view.get("limitations") or []
        if not any(part in str(text) for part in _RANGE_ONLY)
    ]
    available = datetime.now(UTC)
    rows = []
    seen = set()
    for r in readings:
        day = date.fromisoformat(r.date)
        if day.isoformat() != r.date or not start <= day <= end or day in seen:
            raise ValueError("history_duplicate_or_foreign_date")
        seen.add(day)
        # Owner-declared absence remains a gap. Do not convert a missing measurement
        # to a dry day, or admit a malformed observation to the append-only ledger.
        if None in (r.temp_max_c, r.temp_min_c, r.precipitation_mm, r.et0_mm):
            continue
        sound = _day_quality(quality, missing_fields, raw_days[r.date])
        key = content_digest({"field": field_id, "geometry": digest, "day": r.date})
        item = HistoricalWeatherIn(
            field_id=field_id,
            observed_on=day,
            available_at=available,
            source=SOURCE,
            source_record_id=key,
            quality="validated" if sound else "provisional",
            payload=HistoricalWeatherPayload(
                tmax_c=r.temp_max_c,
                tmin_c=r.temp_min_c,
                precipitation_mm=r.precipitation_mm,
                et0_mm=r.et0_mm,
                solar_radiation_mj_m2=r.solar_radiation_mj_m2,
                provider_metadata=dict(
                    metadata,
                    **({"quality_status": "validated", "limitations": whole} if sound else {}),
                ),
            ),
        )
        checksum = content_digest(item.model_dump(mode="json", exclude={"supersedes_record_id"}))
        rows.append(
            (
                # Keep the row PK unique per attempt. Only the scoped business key arbitrates
                # races, avoiding a concurrent collision on an unrelated unique index.
                "hwd_" + uuid4().hex,
                tenant_id,
                field_id,
                day,
                available,
                SOURCE,
                key,
                item.quality,
                item.payload.model_dump_json(),
                checksum,
                ACTOR,
            )
        )
    return rows


def _evidence(rows):
    return "weather-history:" + content_digest(
        {day.isoformat(): row["content_hash"] for day, row in rows.items()}
    )


# An answer of the weather owner that asks for another try, not for another request.
_OWNER_WAITS = frozenset({429, 502, 503, 504})


async def sync_weather_history(
    *, connection_factory, tenant_id, field_id, geometry_digest, start_date, end_date
):
    """Re-read committed facts to prove coverage, including after a concurrent retry."""
    if not history_enabled(tenant_id):
        raise RuntimeError("advisor_weather_history_disabled")
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    days = _dates(start, end)
    scope = tenant_id, field_id, geometry_digest
    asked_until = asyncio.get_running_loop().time() + _ASK_SECONDS

    async with connection_factory(tenant_id) as conn:
        point = await _check_field(conn, *scope)
        rows = await _rows(conn, *scope, start, end)
    missing = [d for d in days if d not in rows]
    # Bound fragmented histories. The next pass resumes from remaining holes.
    refusal = None
    for left, right in _ranges_for_pass(missing):
        try:
            async with asyncio.timeout_at(asked_until):
                view = await weather.get_weather_historical(
                    point["lat"],
                    point["lon"],
                    start_date=left.isoformat(),
                    end_date=right.isoformat(),
                    tenant_id=tenant_id,
                )
            batch = _day_rows(view, left, right, point, geometry_digest, tenant_id, field_id)
        except TimeoutError as exc:
            # Slow over all its ranges. What came is stored, and the rest is a wait. An answer that
            # could not be used is no wait: it is told, whatever came after it.
            raise refusal or HTTPException(504, "weather_history_pass_timeout") from exc
        except Exception as exc:  # noqa: BLE001 -- raised below, after another range was asked
            # The client's own limit is the shorter one: its 504 comes before the pass's limit.
            if refusal is not None and getattr(refusal, "status_code", None) not in _OWNER_WAITS:
                raise refusal from exc
            # The owner and not the range. One that does not answer is asked no second time either.
            if refusal is not None or getattr(exc, "status_code", None) == 504:
                raise
            refusal = exc
            continue
        if batch:
            async with connection_factory(tenant_id) as conn:
                await _check_field(conn, *scope, lock=True)
                await conn.executemany(
                    """INSERT INTO historical_weather_daily
                       (record_id,tenant_id,field_id,observed_on,available_at,source,source_record_id,
                        quality,payload,content_hash,ingested_by)
                       VALUES ($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11)
                       ON CONFLICT (tenant_id,source,source_record_id) DO NOTHING""",
                    batch,
                )
    if refusal is not None:
        raise refusal
    if missing:
        async with connection_factory(tenant_id) as conn:
            await _check_field(conn, *scope)
            rows = await _rows(conn, *scope, start, end)
    gaps = [d.isoformat() for d in days if d not in rows]
    return {
        # Completion is calendar coverage only. The pack retains the owner's quality.
        "status": "partial" if gaps else "completed",
        "evidence_id": _evidence(rows),
        "coverage": {
            "start_date": start_date,
            "end_date": end_date,
            "complete": not gaps,
            "gaps": gaps,
            "sample_count": len(rows),
        },
    }


async def refresh_subscribed_history(*, connection_factory, tenant_id):
    """Top up registered fields after onboarding, independently of public cell caching."""
    counts = dict(scanned=0, completed=0, partial=0, failed=0)
    if not history_enabled(tenant_id):
        return counts
    async with connection_factory(tenant_id) as conn:
        await _require_bootstrap_tenant(conn, tenant_id)
        fields = await conn.fetch(
            """SELECT f.field_id, f.geometry FROM fields f WHERE f.tenant_id=$1::uuid
                 AND EXISTS (SELECT 1 FROM weather_automation_locations l
                             WHERE l.field_id=f.field_id)
               ORDER BY f.field_id""",
            tenant_id,
        )
    today = datetime.now(UTC).date()
    for field in fields:
        counts["scanned"] += 1
        try:
            result = await sync_weather_history(
                connection_factory=connection_factory,
                tenant_id=tenant_id,
                field_id=field["field_id"],
                geometry_digest=_geometry(field["geometry"])[1],
                start_date=(today - timedelta(days=730)).isoformat(),
                end_date=(today - _ONE_DAY).isoformat(),
            )
            counts[result["status"]] += 1
        except Exception as exc:
            counts["failed"] += 1
            logging.warning("Weather archive refresh failed: %s", type(exc).__name__)
    return counts


async def archived_history(user, field_id, geometry, days):
    """Assemble owner facts for the actor, with no writes or upstream calls on GET."""
    from api.platform_runtime import tenant_connection

    tenant = str(user.tenant_id)
    if not history_enabled(tenant):
        return None
    end = datetime.now(UTC).date() - _ONE_DAY
    start = end - timedelta(days=days - 1)
    _dates(start, end)
    digest = _geometry(geometry)[1]
    async with tenant_connection(user, read_only=True) as conn:
        point = await _check_field(conn, tenant, field_id, digest)
        rows = await _rows(conn, tenant, field_id, digest, start, end, include_payload=True)
    if not rows:
        return None
    samples = []
    ids = set()
    limitations = set()
    provisional = False
    grids = {}
    for day, row in rows.items():
        p = row["payload"]
        if isinstance(p, str):
            p = json.loads(p)
        meta = p["provider_metadata"]
        grid = _grid_provenance(meta, point)
        provenance = dict(
            grid,
            source=meta["source"],
            model=meta["model"],
            timezone=meta["timezone"],
            product=meta["product"],
        )
        grids[content_digest(provenance)] = provenance
        ids.add(meta["canonical_state_id"])
        limitations.update(meta.get("limitations") or ())
        provisional |= row["quality"] != "validated"
        samples.append(
            {
                "date": day.isoformat(),
                "temp_max_c": p["tmax_c"],
                "temp_min_c": p["tmin_c"],
                "precipitation_mm": p["precipitation_mm"],
                "et0_mm": p["et0_mm"],
            }
        )
    summary, monthly = weather.summarize_weather_history(
        weather.daily_from_view({"days": samples}), requested_start=start, requested_end=end
    )
    missing = days - len(rows)
    quality = (
        "degraded_incomplete_coverage" if missing else "provisional" if provisional else "validated"
    )
    return {
        "available": True,
        "source": "weather-service",
        "location": point,
        # Keep a single source grid only when all returned dates agree.
        **(
            {k: next(iter(grids.values()))[k] for k in _GRID_FIELDS}
            if len(grids) == 1
            else {"requested_location": point}
        ),
        "product": "historical",
        "range": {"start": start.isoformat(), "end": end.isoformat(), "inclusive_dates": True},
        "summary": summary,
        "monthly": monthly,
        "quality_status": quality,
        "derived_from": "historical_weather_daily",
        "limitations": sorted(limitations)[:8],
        "canonical_state_id": next(iter(ids)) if len(ids) == 1 else None,
        "coverage": {
            "expected_days": days,
            "observed_days": len(rows),
            "missing_days": missing,
            "source_count": len(ids),
            "grid_provenance": list(grids.values())[:6],
            "grid_provenance_omitted": max(0, len(grids) - 6),
            "evidence_id": _evidence(rows),
        },
    }


async def for_pack(user, field_id, geometry, days):
    from api.field_context import _source_provenance

    pack = await archived_history(user, field_id, geometry, days)
    if pack is None:
        return {"available": False, "summary": {}}, "لم يُحفظ طقس تاريخي لهذه الحدود بعد."
    coverage = pack["coverage"]
    pack["freshness_score"] = _freshness_score([{"date": pack["summary"]["last_date"]}], ("date",))
    pack["provenance"] = [
        _source_provenance(
            "weather_history",
            "available",
            service="weather-service",
            table="historical_weather_daily",
            total=coverage["observed_days"],
        )
    ]
    warning = None
    if coverage["missing_days"]:
        warning = f"سجل الطقس غير مكتمل، عدد الأيام الغائبة {coverage['missing_days']}."
    elif pack["quality_status"] != "validated":
        warning = "سجل الطقس يتضمن قياسات أولية."
    return pack, warning
