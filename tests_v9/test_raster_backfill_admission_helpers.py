"""Direct unit tests for the request-boundary helpers moved out of ``routers/fields.py`` in #1780.

#1780 moved the backfill admission, inline CDSE refusal, durable CDSE admission, timeline layer
filter and tile version decision into ``raster_backfill_admission.py`` and
``raster_field_runtime.tile_response_version``. The route tests reach them only through the full
app, and weakening any one of them left the suite green on main. Each test here calls the helper
itself and pins one decision, so a changed status code, refusal body, check order or comparison
fails by name. Seeded from the lab witness of receipt 1780-v1.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

RASTER = Path(__file__).resolve().parents[1] / "services" / "raster-service"
if importlib.util.find_spec("fastapi") is None:
    pytest.skip("fastapi is not installed in this environment", allow_module_level=True)
if str(RASTER) not in sys.path:
    sys.path.insert(0, str(RASTER))

import backfill_admission_policy as policy  # noqa: E402
import cdse_recovery  # noqa: E402
import db_persist  # noqa: E402
import raster_backfill_admission as rba  # noqa: E402
import raster_field_runtime as rfr  # noqa: E402
import raster_security_context  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from raster_api_models import IndicatorKind  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


# ── admit_historical_backfill ──
#
# These run the real ``db_persist._connect`` with no DATABASE_URL, so it returns ``None`` and no
# connection is opened. Closing a live connection after the check is not covered here.


def _policy(monkeypatch, *, provider="cdse", static=None, blocked=None):
    calls = {"selection": 0, "blocked": []}

    async def selection():
        calls["selection"] += 1
        return provider, "stamp-1"

    async def is_blocked(tenant, conn):
        calls["blocked"].append((tenant, conn))
        return blocked

    monkeypatch.setattr(policy, "historical_selection", selection)
    monkeypatch.setattr(policy, "static_reason", lambda tenant: static)
    monkeypatch.setattr(policy, "blocked", is_blocked)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    return calls


def test_preview_backfill_skips_provider_selection(monkeypatch):
    calls = _policy(monkeypatch)
    assert _run(rba.admit_historical_backfill("t1", inline_scan=False)) == (None, None)
    assert calls["selection"] == 0 and calls["blocked"] == []


def test_non_cdse_provider_is_admitted_without_the_worker_check(monkeypatch):
    calls = _policy(monkeypatch, provider="element84", static="tenant_not_served")
    assert _run(rba.admit_historical_backfill("t1", inline_scan=True)) == ("element84", "stamp-1")
    assert calls["blocked"] == []


def test_cdse_static_refusal_comes_before_the_worker_check(monkeypatch):
    calls = _policy(monkeypatch, static="tenant_not_served")
    with pytest.raises(HTTPException) as exc:
        _run(rba.admit_historical_backfill("t1", inline_scan=True))
    assert exc.value.status_code == 503
    assert exc.value.detail == policy.refusal("tenant_not_served")
    assert calls["blocked"] == []


def test_cdse_worker_block_is_refused(monkeypatch):
    calls = _policy(monkeypatch, blocked={"error": "scan_worker_saturated"})
    with pytest.raises(HTTPException) as exc:
        _run(rba.admit_historical_backfill("t1", inline_scan=True))
    assert exc.value.status_code == 503 and exc.value.detail == {"error": "scan_worker_saturated"}
    assert calls["blocked"] == [("t1", None)]


def test_cdse_admitted_returns_the_selection(monkeypatch):
    calls = _policy(monkeypatch)
    assert _run(rba.admit_historical_backfill("t1", inline_scan=True)) == ("cdse", "stamp-1")
    assert calls["blocked"] == [("t1", None)]


# ── refuse_inline_cdse_scenes ──


@pytest.mark.parametrize("provider", ["cdse", "cdse-s2", "CDSE-S2"])
def test_inline_search_with_cdse_scenes_is_refused(provider):
    search = {"items": [{"provider": "element84"}, {"provider": provider}]}
    with pytest.raises(HTTPException) as exc:
        rba.refuse_inline_cdse_scenes(search, inline_scan=True)
    assert exc.value.status_code == 503 and exc.value.detail == policy.refusal("async_disabled")


@pytest.mark.parametrize(
    "search,inline",
    [
        ({"items": [{"provider": "cdse-s2"}]}, False),
        ({"items": [{"provider": "element84"}, {}]}, True),
        ({"items": []}, True),
        ({}, True),
    ],
)
def test_inline_search_without_cdse_scenes_passes(search, inline):
    assert rba.refuse_inline_cdse_scenes(search, inline_scan=inline) is None


# ── durable_cdse_admission ──


def test_durable_admission_uses_the_store_and_passes_gate_evidence(monkeypatch):
    seen = []

    async def admit(owner, field, req, evidence):
        seen.append((owner, field, req, evidence))
        return {"job_id": "durable"}

    req = object()
    monkeypatch.setattr(cdse_recovery.store, "dsn", lambda: "postgresql://unit")
    monkeypatch.setattr(cdse_recovery, "admit", admit)
    gate = SimpleNamespace(evidence=lambda: {"generation": 3})
    assert _run(rba.durable_cdse_admission("t", "f", req, gate)) == {"job_id": "durable"}
    assert _run(rba.durable_cdse_admission("t", "f", req, None)) == {"job_id": "durable"}
    assert seen == [("t", "f", req, {"generation": 3}), ("t", "f", req, None)]


def test_durable_admission_without_store_refuses_when_ownership_is_expected(monkeypatch):
    monkeypatch.setattr(cdse_recovery.store, "dsn", lambda: "")
    monkeypatch.setattr(raster_security_context, "_ownership_source_expected", lambda _x: True)
    with pytest.raises(HTTPException) as exc:
        _run(rba.durable_cdse_admission("t", "f", object(), None))
    assert exc.value.status_code == 503 and exc.value.detail == "cdse_recovery_store_unavailable"


def test_durable_admission_without_store_falls_through_in_a_db_less_run(monkeypatch):
    monkeypatch.setattr(cdse_recovery.store, "dsn", lambda: "")
    monkeypatch.setattr(raster_security_context, "_ownership_source_expected", lambda _x: False)
    assert _run(rba.durable_cdse_admission("t", "f", object(), None)) is None


# ── layer_serves_timeseries ──


@pytest.mark.parametrize(
    "layer,tenant,ok",
    [
        ({"cog_url": "u", "index": "ndvi", "tenant_id": "A", "asset_status": "ready"}, "A", True),
        ({"cog_url": "u", "index": "ndvi", "tenant_id": "A", "asset_status": None}, "A", True),
        ({"cog_url": "u", "index": "ndvi", "tenant_id": None}, "B", True),
        ({"cog_url": "u", "index": "ndvi", "tenant_id": 7}, "7", True),
        ({"cog_url": "u", "index": "ndvi", "tenant_id": "A", "asset_status": "ready"}, "B", False),
        ({"cog_url": "u", "index": "ndvi", "tenant_id": "A", "asset_status": "ready"}, None, False),
        ({"cog_url": "u", "index": "ndmi", "tenant_id": "A"}, "A", False),
        ({"cog_url": "u", "index": "ndvi", "tenant_id": "A", "asset_status": "stale"}, "A", False),
        ({"cog_url": "", "index": "ndvi"}, "A", False),
        ({}, "A", False),
        (None, "A", False),
    ],
)
def test_timeline_layer_filter(layer, tenant, ok):
    assert rba.layer_serves_timeseries(layer, "ndvi", tenant) is ok


def test_optical_backfill_indices_exclude_thermal_layers():
    assert IndicatorKind.ndvi in rba.OPTICAL_BACKFILL_INDICES
    assert IndicatorKind.truecolor in rba.OPTICAL_BACKFILL_INDICES
    assert len(rba.OPTICAL_BACKFILL_INDICES) == 20
    for name in ("lst", "cwsi", "tvdi", "tci", "vhi"):
        kind = getattr(IndicatorKind, name, None)
        assert kind is None or kind not in rba.OPTICAL_BACKFILL_INDICES, name


# ── tile_response_version ──


def test_tile_version_for_a_revised_ndvi_asset(monkeypatch):
    asked = []

    def asset_version(layer, date, v):
        asked.append((date, v))
        return date, "AUTH"

    monkeypatch.setattr(rfr, "tilejson_asset_version", asset_version)
    rev = {"algorithm_version": "2"}
    assert rfr.tile_response_version(rev, "ndvi", "2026-01-03", "AUTH", "fb", "k") == (
        "AUTH",
        False,
    )
    assert rfr.tile_response_version(rev, "ndvi", "2026-01-03", "OLD", "fb", "k") == ("AUTH", True)
    assert asked == [("2026-01-03", None), ("2026-01-03", None)]


@pytest.mark.parametrize(
    "layer,index,date,v,cache_path,expected",
    [
        ({}, "ndvi", "2026-01-03", "v1", "k", ("v1", False)),
        ({}, "ndvi", "latest", "v1", "k", ("v1", True)),
        ({}, "ndvi", "2026-01-03", None, "k", ("fb", True)),
        ({}, "ndvi", "2026-01-03", "", "k", ("fb", True)),
        ({}, "ndvi", "2026-01-03", "v1", None, ("v1", True)),
        ({"algorithm_version": "2"}, "ndmi", "2026-01-03", "v1", "k", ("v1", False)),
    ],
)
def test_tile_version_without_an_authoritative_asset(
    monkeypatch, layer, index, date, v, cache_path, expected
):
    def asset_version(*_a):
        pytest.fail("only a revised NDVI asset is looked up")

    monkeypatch.setattr(rfr, "tilejson_asset_version", asset_version)
    assert rfr.tile_response_version(layer, index, date, v, "fb", cache_path) == expected


def test_keyed_cdse_never_falls_through_to_ephemeral_jobs(monkeypatch):
    monkeypatch.setattr(cdse_recovery.store, "dsn", lambda: "")
    monkeypatch.setattr(raster_security_context, "_ownership_source_expected", lambda _: False)
    req = SimpleNamespace(admission_key="retry")
    with pytest.raises(HTTPException) as exc:
        _run(rba.durable_cdse_admission("t", "f", req, None))
    assert exc.value.status_code == 503 and exc.value.detail == "cdse_recovery_store_unavailable"


def test_bootstrap_only_admits_a_bounded_optical_submission(monkeypatch):
    from datetime import date
    from unittest.mock import AsyncMock

    import bootstrap_admission

    calls = _policy(monkeypatch)
    check = AsyncMock()
    monkeypatch.setattr(bootstrap_admission, "check_workers", check)
    req = SimpleNamespace(bootstrap_key="key", from_date="2024-01-01", to_date="2025-12-31")
    with pytest.raises(HTTPException) as exc:
        _run(rba.admit_historical_backfill("t", inline_scan=False, req=req))
    assert exc.value.status_code == 422 and calls["selection"] == 0
    start = date.fromisoformat(req.from_date)
    with pytest.raises(HTTPException) as exc:
        _run(rba.admit_historical_backfill("t", inline_scan=True, req=req, window=(start, start)))
    assert exc.value.status_code == 422
    check.assert_not_awaited()
    window = (start, date.fromisoformat(req.to_date))
    result = _run(
        rba.admit_historical_backfill("t", inline_scan=True, req=req, window=window, revision=7)
    )
    assert result == ("cdse", "stamp-1")
    check.assert_awaited_once_with("t", req, "cdse", 7)
