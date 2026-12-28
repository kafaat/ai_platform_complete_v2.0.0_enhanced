"""Automatic history is CDSE-only, bounded and replayable in the existing backfill queue."""

from __future__ import annotations

from fastapi import HTTPException


class BootstrapRefusal(HTTPException):
    """Preserve the bootstrap refusal through the legacy best-effort insert."""


async def recent_quota_refusal(conn, tenant):
    return await conn.fetchval(
        """SELECT EXISTS (SELECT 1 FROM raster_batch_jobs j
             WHERE tenant_id=$1::uuid AND claim_key LIKE 'cdse-recovery:%'
               AND completed_at>clock_timestamp()-interval '1 hour'
               AND EXISTS (SELECT FROM jsonb_each_text(j.result_payload->'cdse_failed') failures
                           WHERE failures.value='cdse_quota_exhausted'))""",
        tenant,
    )


async def coverage(conn, tenant, run):
    # The outer dates are inclusive. Count one or more persisted NDVI dates
    # per month from the field's anniversary, including a split calendar month.
    from ndvi_revision import signed_receipt_sql

    rows = await conn.fetch(
        f"""WITH periods AS (
          SELECT ($1::date + make_interval(months=>n))::date AS first_day,
                 CASE WHEN n=23 THEN $2::date ELSE ($1::date + make_interval(months=>n+1))::date-1 END AS last_day
          FROM generate_series(0,23) n
        )
        SELECT w.first_day, count(DISTINCT a.acquisition_date) AS samples
        FROM periods w LEFT JOIN raster_assets a
          ON a.tenant_id=$3::uuid AND a.field_id=$4 AND a.geometry_revision=$5::int
         AND a.acquisition_date BETWEEN w.first_day AND w.last_day
         AND a.index_name='ndvi' AND {signed_receipt_sql("a")} AND a.valid_pixel_ratio <= 1
         AND a.provenance #> '{{field_coverage,valid_pixel_ratio}}' > '0'::jsonb
         AND a.provenance #> '{{field_coverage,valid_pixel_ratio}}' <= '1'::jsonb
        GROUP BY w.first_day ORDER BY w.first_day""",
        run["from_date"],
        run["to_date"],
        tenant,
        run["field_id"],
        run["geometry_revision"],
    )
    gaps = [r["first_day"].isoformat() for r in rows if r["samples"] == 0]
    return {
        "start_date": run["from_date"].isoformat(),
        "end_date": run["to_date"].isoformat(),
        "complete": len(rows) == 24
        and not gaps
        and run["status"] == "completed"
        and run["items_failed"] == 0,
        "gaps": gaps,
        "sample_count": sum(r["samples"] for r in rows),
    }
