"""Available imagery must be re-listed even when a worker remembers the field and the image."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import db_persist
import pytest
import raster_security_context
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routers import fields

DAY = datetime.now(UTC).date().isoformat()
TENANT = "00000000-0000-4000-8000-000000000001"
PATH = "/v1/fields/F/available-dates?index=ndvi"


@pytest.fixture
def catalog(monkeypatch):
    s = SimpleNamespace(
        owner=AsyncMock(),
        listing=AsyncMock(return_value=[]),
        provider=AsyncMock(return_value={"items": []}),
    )
    cached = {
        "field_id": "F",
        "tenant_id": TENANT,
        "index": "ndvi",
        "asset_status": "ready",
        "acquisition_date": DAY,
        "scene_id": "withdrawn",
        "cog_url": "file:///local.tif",
    }
    monkeypatch.setattr(fields, "_layers", {"warm": cached})
    monkeypatch.setattr(fields, "_field_layers", {"F": ["warm"]})
    monkeypatch.setattr(fields, "_REQ_TENANT", SimpleNamespace(get=lambda: TENANT))
    monkeypatch.setattr(fields, "_require_field_tenant", s.owner)
    monkeypatch.setattr(fields, "_month_windows", lambda start, end: [(start, end)])
    monkeypatch.setattr(fields, "_stac_search", s.provider)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured")
    monkeypatch.setattr(db_persist, "list_available_asset_dates", s.listing)
    monkeypatch.setattr(
        db_persist,
        "fetch_field_geometry",
        AsyncMock(
            return_value={
                "type": "Polygon",
                "coordinates": [[[44, 15], [45, 15], [45, 16], [44, 15]]],
            }
        ),
    )
    app = FastAPI()
    app.include_router(fields.router)
    with TestClient(app) as s.client:
        yield s


def _assert_required_listing(catalog):
    catalog.listing.assert_awaited_once_with(
        "F", tenant_id=TENANT, indices=["ndvi"], limit=100, required=True
    )


@pytest.mark.parametrize(
    "failure", ["connect", "query", "production_without_database", "no_result"]
)
def test_warm_cache_cannot_answer_a_failed_listing(catalog, monkeypatch, caplog, failure):
    if failure == "production_without_database":
        monkeypatch.setenv("SAHOOL_ENV", "production")
        monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    if failure == "no_result":
        catalog.listing.return_value = None
    elif failure == "query":
        catalog.listing.side_effect = RuntimeError("private-canary")
    else:
        catalog.listing.side_effect = ConnectionError("raster_store_unavailable")
    response = catalog.client.get(PATH + "&include_provider=true")
    assert response.status_code == 503
    assert response.json() == {"detail": "raster_lookup_failed"}
    assert "no-store" in response.headers["cache-control"]
    assert "private-canary" not in caplog.text
    catalog.provider.assert_not_awaited()
    catalog.owner.assert_awaited_once_with("F", hide_existence=True)
    _assert_required_listing(catalog)


@pytest.mark.parametrize("replacement", [True, False])
def test_withdrawn_date_stays_withdrawn_or_shows_only_its_replacement(catalog, replacement):
    new = {"date": DAY, "scene_id": "current", "index_name": "ndvi", "has_cog": True}
    catalog.listing.return_value = [new] if replacement else []
    response = catalog.client.get(PATH)
    assert response.status_code == 200
    rows = response.json()["dates"]
    assert [(row["scene_id"], row["contributors"]) for row in rows] == (
        [("current", 1)] if replacement else []
    )
    _assert_required_listing(catalog)


def test_provider_does_not_restore_a_withdrawn_product(catalog):
    catalog.provider.return_value = {"items": [{"datetime": DAY, "item_id": "provider"}]}
    response = catalog.client.get(PATH + "&include_provider=true")
    assert response.status_code == 200
    (row,) = response.json()["dates"]
    assert row["scene_id"] == "provider" and row["has_cog"] is False
    assert row["ready_indices"] == []


def test_provider_outage_keeps_confirmed_product_but_never_quotes_failure(catalog, caplog):
    catalog.listing.return_value = [
        {"date": DAY, "scene_id": "current", "index_name": "ndvi", "has_cog": True}
    ]
    catalog.provider.side_effect = RuntimeError("private-canary")
    response = catalog.client.get(PATH + "&include_provider=true")
    assert response.status_code == 200
    assert "private-canary" not in response.text + caplog.text
    assert response.json()["provider_dates_error"] == "provider_unavailable"
    (row,) = response.json()["dates"]
    assert row["scene_id"] == "current" and row["has_cog"] is True


@pytest.mark.parametrize("unavailable", [False, True])
def test_explicitly_local_development_keeps_the_local_layer(catalog, monkeypatch, unavailable):
    for name in raster_security_context._PRODUCTION_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    if unavailable:
        catalog.listing.side_effect = ConnectionError("raster_store_unavailable")
    response = catalog.client.get(PATH)
    assert response.status_code == 200
    (row,) = response.json()["dates"]
    assert row["scene_id"] == "withdrawn" and row["ready_indices"] == ["ndvi"]
    catalog.listing.assert_awaited_once()
    assert catalog.listing.await_args.kwargs.get("required", False) is False
