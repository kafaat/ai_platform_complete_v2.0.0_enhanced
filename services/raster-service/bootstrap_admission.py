"""Automatic history is CDSE-only, bounded and replayable in the existing backfill queue."""

from __future__ import annotations

import calendar
from datetime import UTC, date, datetime, timedelta

from fastapi import HTTPException

PRESET_PREFIX = "bootstrap:"
MONTHS = 24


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


def _day(value):
    return value if type(value) is date else date.fromisoformat(str(value)[:10])


def periods(first, last):
    """The 24 months of a bootstrap run, inclusive days, counted from its own first day.

    The scan searches these periods and ``coverage`` judges them. With calendar months on one
    side only, a field created on the 15th keeps a gap that no scene can ever close.
    """
    first, last = _day(first), _day(last)
    starts = []
    for n in range(MONTHS + 1):
        year, month = divmod(first.year * 12 + first.month - 1 + n, 12)
        month += 1
        starts.append(date(year, month, min(first.day, calendar.monthrange(year, month)[1])))
    ends = [day - timedelta(days=1) for day in starts[1:-1]] + [last]
    return list(zip(starts[:-1], ends, strict=True))


def scan_windows(run):
    """The periods as the scan's ``(start, end)`` days, or None for an ordinary backfill."""
    if not str(run.get("preset") or "").startswith(PRESET_PREFIX):
        return None
    return [
        tuple(datetime(d.year, d.month, d.day, tzinfo=UTC) for d in period)
        for period in periods(run["from_date"], run["to_date"])
    ]


async def coverage(conn, tenant, run):
    # The outer dates are inclusive. Count one or more persisted NDVI dates per period.
    from ndvi_revision import signed_receipt_sql

    first_days, last_days = zip(*periods(run["from_date"], run["to_date"]), strict=True)

    rows = await conn.fetch(
        f"""WITH periods AS (
          SELECT * FROM unnest($1::date[], $2::date[]) AS p(first_day, last_day)
        )
        SELECT w.first_day, count(DISTINCT a.acquisition_date) AS samples
        FROM periods w LEFT JOIN raster_assets a
          ON a.tenant_id=$3::uuid AND a.field_id=$4 AND a.geometry_revision=$5::int
         AND a.acquisition_date BETWEEN w.first_day AND w.last_day
         AND a.index_name='ndvi' AND {signed_receipt_sql("a")} AND a.valid_pixel_ratio <= 1
         AND a.provenance #> '{{field_coverage,valid_pixel_ratio}}' > '0'::jsonb
         AND a.provenance #> '{{field_coverage,valid_pixel_ratio}}' <= '1'::jsonb
        GROUP BY w.first_day ORDER BY w.first_day""",
        list(first_days),
        list(last_days),
        tenant,
        run["field_id"],
        run["geometry_revision"],
    )
    gaps = [r["first_day"].isoformat() for r in rows if r["samples"] == 0]
    return {
        "start_date": run["from_date"].isoformat(),
        "end_date": run["to_date"].isoformat(),
        "complete": len(rows) == MONTHS
        and not gaps
        and run["status"] == "completed"
        and run["items_failed"] == 0,
        "gaps": gaps,
        "sample_count": sum(r["samples"] for r in rows),
    }
