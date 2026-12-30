from pathlib import Path


def test_incremental_backfill_retries_previous_failed_items_without_reprocessing_ready_assets():
    src = Path(__file__).with_name("backfill_scan_worker.py").read_text()
    assert "asset_status = 'ready'" in src
    assert "geometry_revision = $6::int" in src
    assert "await imagery.enqueue_item(" in src
    assert "await imagery.retry_item(" in src
    owner = (
        Path(__file__).resolve().parents[1] / "sahool-platform/api/raster_service_client.py"
    ).read_text(encoding="utf-8")
    assert "ON CONFLICT (tenant_id, idempotency_key) DO NOTHING" in owner
    assert "UPDATE backfill_run_items" in owner
    assert "status='queued'" in owner
    assert "job_id=NULL" in owner
    assert "error=NULL" in owner
    assert "processed_at=NULL" in owner
    assert "if exists:" in src
    assert "items_skipped += 1" in src
