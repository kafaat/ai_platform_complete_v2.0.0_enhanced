"""EO-02. Measure training coverage on the latest sown season of each field."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, date, datetime

from core.engines.crop_classification_readiness import (
    MIN_TEMPORAL_SCENES,
    CropSampleInventory,
    assess_classification_readiness,
)

# v32, v43, v49, v58. Compare the scored boundary with the current draw geometry.
# Match the history revision used by imagery_automation (not fields.geometry_version).
SAMPLE_SQL = """
WITH latest AS (
    SELECT DISTINCT ON (f.field_id) f.field_id, s.sowing_date, s.season_end,
           s.crops, s.status,
           (SELECT max(h.revision) FROM field_geometry_history h
            WHERE h.field_id=f.field_id AND h.tenant_id=f.tenant_id) AS revision
    FROM fields f
    JOIN seasons s ON s.field_id=f.field_id AND s.tenant_id=f.tenant_id
    JOIN field_boundaries b ON b.field_id=f.field_id AND b.tenant_id=f.tenant_id
    WHERE f.zone_key=$1 AND f.tenant_id=$2::uuid AND s.status IN ('active','closed')
      AND s.sowing_date <= (now() AT TIME ZONE 'UTC')::date
      AND b.active AND b.review_status IN ('approved','unreviewed')
      AND b.confidence_score BETWEEN $3::double precision AND 1
      AND ST_IsValid(b.geom) AND NOT ST_IsEmpty(b.geom)
      AND ST_IsValid(f.geom) AND ST_Equals(f.geom, b.geom)
      AND ST_XMin(b.geom)>=-180 AND ST_XMax(b.geom)<=180
      AND ST_YMin(b.geom)>=-90 AND ST_YMax(b.geom)<=90
    ORDER BY f.field_id, s.sowing_date DESC, s.season_id DESC
)
SELECT field_id, sowing_date, season_end, crops->>0 AS crop, revision
FROM latest WHERE revision IS NOT NULL AND (status='active' OR season_end IS NOT NULL)
AND CASE WHEN jsonb_typeof(crops)='array'
         THEN jsonb_array_length(crops)=1 AND jsonb_typeof(crops->0)='string'
         ELSE false END
ORDER BY field_id
"""


def _between(value, lo, hi):
    return type(value) in (float, int) and lo <= value <= hi


def qualified_days(points, revision, start, end):
    """Count distinct observed UTC dates. Missing QA or mismatched lineage never count."""
    days = set()
    for point in points:
        if not (
            type(point.get("geometry_revision")) is int
            and point["geometry_revision"] == revision
            and _between(point.get("mean"), -1, 1)
            and _between(point.get("cloud_pct"), 0, 30)
            and _between(point.get("valid_pixel_ratio"), 0.7, 1)
            and _between(point.get("coverage_ratio"), 0.7, 1)
        ):
            continue
        try:
            day = date.fromisoformat(point["datetime"])
        except (KeyError, TypeError, ValueError):
            continue
        if start <= day <= end:
            days.add(day)
    return len(days)


async def measure_coverage(zone, tenant, rows, read_points, resolve_crop):
    """Summarise the raster service's recent window. Never pool scenes across fields."""
    today = datetime.now(UTC).date()
    eligible = Counter()
    candidates = Counter()
    counts = []
    pending = iter(rows)

    async def worker():
        for row in pending:
            crop = resolve_crop(row["crop"])
            end = min(row["season_end"] or today, today)
            if not crop or end < row["sowing_date"]:
                continue
            candidates[crop] += 1
            points = await read_points(
                row["field_id"], tenant_id=tenant, index="ndvi", timeout_s=5.0
            )
            if points is None:
                continue
            n = qualified_days(points, row["revision"], row["sowing_date"], end)
            counts.append(n)
            if n >= MIN_TEMPORAL_SCENES:
                eligible[crop] += 1

    # No per-field task fan-out or unlimited request time.
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.gather(*(worker() for _ in range(4))), timeout=20)
    except TimeoutError:
        timed_out = True
    complete = not timed_out and len(counts) == sum(candidates.values())
    inv = CropSampleInventory(
        zone_key=zone,
        fields_with_crop_and_gps=dict(candidates),
        avg_temporal_scenes=sum(counts) / len(counts) if counts else 0.0,
        gps_quality_ok=bool(rows),
        qualified_fields_by_crop=dict(eligible),
        scan_complete=complete,
    )
    result = assess_classification_readiness(inv)
    result.update(
        has_sample_data=bool(candidates),
        scan_complete=complete,
        candidate_fields_by_crop=dict(candidates),
        qualified_fields_by_crop=dict(eligible),
        fields_scanned=len(counts),
        data_ready=result["can_classify"],
        model_ready=False,
        can_classify=False,
        data_source_note_ar=(
            "آخر موسم مزروع أحادي المحصول وفق السجل. تُحسب تواريخ NDVI الصالحة "
            "ضمن نافذة خدمة الراستر لنفس نسخة الحدود. ثقة الحدود تقدير هندسي. "
            "جاهزية بيانات التدريب لا تعني اعتماد نموذج للتصنيف."
        ),
    )
    return result
