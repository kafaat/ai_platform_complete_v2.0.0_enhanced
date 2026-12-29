"""Request-boundary checks for the field imagery routes, kept out of ``routers/fields.py``.

``routers/fields.py`` is held under a line ceiling by ``tests/architecture/test_router_size_ratchet.py``.
These helpers are what the backfill, CDSE and tile routes decide before any work starts. Each one
keeps the behaviour it had inline: the same status codes, the same refusal bodies, and the same
order of checks.
"""

from __future__ import annotations

import backfill_admission_policy as scan_policy
import raster_security_context
from fastapi import HTTPException
from raster_api_models import IndicatorKind

# Optical Sentinel-2 indices the historical backfill accepts. Water and salinity layers shown in
# MapHub are included so they are kept historically, and truecolor is stored as an RGBA COG that
# /tiles serves for prepared fields.
OPTICAL_BACKFILL_INDICES = frozenset(
    {
        IndicatorKind.ndvi,
        IndicatorKind.ndmi,
        IndicatorKind.savi,
        IndicatorKind.evi,
        IndicatorKind.gndvi,
        IndicatorKind.ndre,
        IndicatorKind.reci,
        IndicatorKind.gci,
        IndicatorKind.arvi,
        IndicatorKind.sipi,
        IndicatorKind.nbr,
        IndicatorKind.ccci,
        IndicatorKind.vari,
        IndicatorKind.gli,
        IndicatorKind.bsi,
        IndicatorKind.msi,
        IndicatorKind.msavi,
        IndicatorKind.ndwi,
        IndicatorKind.ndsi,
        IndicatorKind.truecolor,
    }
)


async def check_workers(tenant, req, provider, revision):
    import cdse_client
    import cdse_recovery
    import observation_sweep

    if (
        provider != "cdse"
        or not cdse_client.is_configured()
        or revision is None
        or revision != req.geometry_revision
        or req.clip_polygon_geojson is not None
        or [i.value for i in req.indices] != ["ndvi"]
        or req.limit_per_month != 1
        or not req.apply_cloud_mask
    ):
        raise HTTPException(503, "bootstrap_cdse_only")
    if (
        tenant not in cdse_recovery.store.partitions()
        or not cdse_recovery.readiness()["worker_running"]
    ):
        raise HTTPException(503, "cdse_recovery_partition_unavailable")
    if tenant not in observation_sweep.tenants() or not observation_sweep.state()["running"]:
        raise HTTPException(503, "observation_sweep_partition_unavailable")


async def admit_historical_backfill(
    tenant_id, *, inline_scan: bool, req=None, window=None, revision=None
):
    """The live provider selection for a non-preview optical backfill, or ``(None, None)``.

    A CDSE selection is refused with 503 before any run or network call when the tenant is not
    served (static policy) or the scan worker cannot take it (``scan_policy.blocked``).
    A preview stays synchronous and asks for none of this. A bootstrap key stands only on a real
    optical submission, never on a preview.
    """
    bootstrap = req is not None and req.bootstrap_key
    if bootstrap and not inline_scan:
        raise HTTPException(422, "bootstrap_requires_optical_submission")
    if not inline_scan:
        return None, None
    provider, stamp = await scan_policy.historical_selection()
    if provider == "cdse":
        if reason := scan_policy.static_reason(tenant_id):
            raise HTTPException(503, scan_policy.refusal(reason))
        import db_persist as _dbp

        conn = await _dbp._connect()
        try:
            if rejected := await scan_policy.blocked(tenant_id, conn):
                raise HTTPException(503, rejected)
        finally:
            if conn is not None:
                await conn.close()
    if bootstrap:
        if (
            not req.from_date
            or not req.to_date
            or not window
            or not 730 <= (window[1] - window[0]).days + 1 <= 731
        ):
            raise HTTPException(422, "bootstrap_history_window_required")
        await check_workers(tenant_id, req, provider, revision)
    return provider, stamp


def refuse_inline_cdse_scenes(search: dict, *, inline_scan: bool) -> None:
    """503 when a synchronous backfill search returned CDSE scenes: those go through the worker."""
    if inline_scan and any(
        str(item.get("provider", "")).lower().startswith("cdse") for item in search.get("items", [])
    ):
        raise HTTPException(503, scan_policy.refusal("async_disabled"))


async def durable_cdse_admission(owner, field_id: str, req, gate_decision):
    """The durable CDSE receipt when the recovery store is configured, else ``None``.

    Without the store, a deployment that expects an ownership source refuses with 503; only a
    DB-less development run with an unkeyed request falls through to the route's non-durable job.
    """
    import cdse_recovery

    if cdse_recovery.store.dsn():
        return await cdse_recovery.admit(
            owner, field_id, req, gate_decision.evidence() if gate_decision else None
        )
    if getattr(req, "admission_key", None) or raster_security_context._ownership_source_expected(
        None
    ):
        raise HTTPException(503, "cdse_recovery_store_unavailable")
    return None


def layer_serves_timeseries(layer: dict | None, index: str, tenant) -> bool:
    """A cached layer counts for a timeline only if it is ready, of this index and this tenant's."""
    return bool(
        layer
        and layer.get("cog_url")
        and layer.get("index") == index
        and not (layer.get("tenant_id") and str(layer["tenant_id"]) != str(tenant or ""))
        and layer.get("asset_status") in (None, "ready")
    )
