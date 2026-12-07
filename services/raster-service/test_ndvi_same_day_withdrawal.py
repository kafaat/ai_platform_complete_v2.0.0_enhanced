"""A producer's private cache must respect a confirmed same-day NDVI withdrawal."""

import asyncio
import logging
from types import SimpleNamespace

import db_persist
import ndvi_revision
import pytest
from layer_lookup import resolve_field_layer

DAY = "2026-01-03"
TENANT = "00000000-0000-0000-0000-000000000001"
FIELD = "field-same-day"


def _layer(algorithm, uri, **changes):
    return {
        "index": "ndvi",
        "field_id": FIELD,
        "tenant_id": TENANT,
        "acquisition_date": DAY,
        "scene_id": "cdse:sh:123",
        "geometry_revision": 1,
        "field_geometry_hash": "same-geometry",
        "qa_mask_version": "cdse-native-scl-datamask/2",
        "cloud_mask_applied": True,
        "valid_pixel_ratio": 1.0,
        "asset_status": "ready",
        "quality_score": 80,
        "algorithm_version": algorithm,
        "signed_ndvi_verified": algorithm == ndvi_revision.SIGNED_NATIVE,
        "cog_url": uri,
        **changes,
    }


def _resolver(layers):
    by_field = {FIELD: list(layers)}

    async def resolve(day):
        return await resolve_field_layer(
            FIELD,
            "ndvi",
            day,
            layers=layers,
            field_layers=by_field,
            tenant_getter=lambda: TENANT,
            logger=logging.getLogger(__name__),
            object_store_module=SimpleNamespace(exists_locally=lambda uri: True),
        )

    return resolve


@pytest.mark.parametrize("date", [DAY, "latest"])
def test_confirmed_same_day_withdrawal_survives_database_outage(monkeypatch, date):
    # Processing publishes a unique layer ID, separate from the DB rehydration
    # slot. Its timestamp may retain capture precision while PostgreSQL has DATE.
    signed = _layer(
        ndvi_revision.SIGNED_NATIVE,
        "file:///withdrawn-signed.tif",
        acquisition_date=DAY + "T07:00:00Z",
    )
    legacy = _layer(ndvi_revision.LEGACY_NATIVE, "file:///still-ready-legacy.tif")
    layers = {"producer-layer": signed}
    resolve = _resolver(layers)
    results = [legacy, None, {**signed, "asset_status": "ready"}]

    async def fetch(*args, **kwargs):
        # A successful scoped SQL selection has fallen back to the predecessor;
        # None on the following call is the existing DB-unavailable convention.
        return results.pop(0)

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)

    async def run():
        assert (await resolve(date))["cog_url"] == legacy["cog_url"]
        assert (await resolve(date))["cog_url"] == legacy["cog_url"]
        # A later successful DB read can establish the corrected asset again.
        assert (await resolve(date))["cog_url"] == signed["cog_url"]

    asyncio.run(run())
    assert not results


@pytest.mark.parametrize(
    "different_lineage",
    [
        {"scene_id": "cdse:sh:456"},
        {"geometry_revision": 2},
        {"field_geometry_hash": "other-geometry"},
        {"geometry_revision": None, "field_geometry_hash": None},
    ],
)
def test_same_day_ranking_does_not_withdraw_another_lineage(monkeypatch, different_lineage):
    signed = _layer(ndvi_revision.SIGNED_NATIVE, "file:///still-ready-signed.tif")
    legacy = _layer(
        ndvi_revision.LEGACY_NATIVE,
        "file:///better-ranked-other-observation.tif",
        quality_score=90,
        **different_lineage,
    )
    layers = {"producer-layer": signed}
    resolve = _resolver(layers)

    async def fetch(*args, **kwargs):
        return legacy

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    assert asyncio.run(resolve(DAY))["cog_url"] == legacy["cog_url"]
    assert signed["asset_status"] == "ready"


def test_database_outage_alone_preserves_the_signed_producer_cache(monkeypatch):
    signed = _layer(ndvi_revision.SIGNED_NATIVE, "file:///still-ready-signed.tif")
    layers = {"producer-layer": signed}
    resolve = _resolver(layers)

    async def unavailable(*args, **kwargs):
        return None

    monkeypatch.setattr(db_persist, "fetch_latest_asset", unavailable)
    assert asyncio.run(resolve(DAY))["cog_url"] == signed["cog_url"]
    assert signed["asset_status"] == "ready"
