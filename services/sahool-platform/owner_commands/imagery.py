"""Catalog and backfill state transitions. The caller owns the RLS transaction.

Keep CDSE retry eligibility, radiometry holds, tenant-scoped deduplication and
recovery counters here. Never accept caller SQL or start a separate connection."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    from asyncpg import Connection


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
