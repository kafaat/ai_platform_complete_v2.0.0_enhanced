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
        db=AsyncMock(),
        provider=AsyncMock(return_value={"items": []}),
        stored=AsyncMock(),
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
    monkeypatch.setattr(db_persist, "_connect", s.stored)
    s.stored.return_value = s.db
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


@pytest.mark.parametrize("failure", ["connect", "query", "production_without_database"])
def test_warm_cache_cannot_answer_a_failed_listing(catalog, monkeypatch, caplog, failure):
    if failure == "query":
        catalog.db.fetch.side_effect = RuntimeError("private-canary")
    else:
        catalog.stored.return_value = None
        if failure == "production_without_database":
            monkeypatch.setenv("SAHOOL_ENV", "production")
            monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    response = catalog.client.get(PATH + "&include_provider=true")
    assert response.status_code == 503
    assert response.json() == {"detail": "raster_lookup_failed"}
    assert "no-store" in response.headers["cache-control"]
    assert "private-canary" not in caplog.text
    catalog.provider.assert_not_awaited()
    catalog.owner.assert_awaited_once_with("F", hide_existence=True)
    if failure == "query":
        catalog.db.close.assert_awaited_once()


@pytest.mark.parametrize("replacement", [True, False])
def test_withdrawn_date_stays_withdrawn_or_shows_only_its_replacement(catalog, replacement):
    new = {"date": DAY, "scene_id": "current", "index_name": "ndvi", "has_cog": True}
    catalog.db.fetch.return_value = [new] if replacement else []
    response = catalog.client.get(PATH)
    assert response.status_code == 200
    rows = response.json()["dates"]
    assert [(row["scene_id"], row["contributors"]) for row in rows] == (
        [("current", 1)] if replacement else []
    )
    assert catalog.db.fetch.await_args.args[1:] == ("F", TENANT, ["ndvi"], 100)
    catalog.db.close.assert_awaited_once()


def test_provider_does_not_restore_a_withdrawn_product(catalog):
    catalog.db.fetch.return_value = []
    catalog.provider.return_value = {"items": [{"datetime": DAY, "item_id": "provider"}]}
    response = catalog.client.get(PATH + "&include_provider=true")
    assert response.status_code == 200
    (row,) = response.json()["dates"]
    assert row["scene_id"] == "provider" and row["has_cog"] is False
    assert row["ready_indices"] == []


def test_provider_outage_keeps_confirmed_product_but_never_quotes_failure(catalog, caplog):
    catalog.db.fetch.return_value = [
        {"date": DAY, "scene_id": "current", "index_name": "ndvi", "has_cog": True}
    ]
    catalog.provider.side_effect = RuntimeError("private-canary")
    response = catalog.client.get(PATH + "&include_provider=true")
    assert response.status_code == 200
    assert "private-canary" not in response.text + caplog.text
    assert response.json()["provider_dates_error"] == "provider_unavailable"
    (row,) = response.json()["dates"]
    assert row["scene_id"] == "current" and row["has_cog"] is True


def test_explicitly_local_development_keeps_the_local_layer(catalog, monkeypatch):
    for name in raster_security_context._PRODUCTION_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    catalog.stored.return_value = None
    response = catalog.client.get(PATH)
    assert response.status_code == 200
    (row,) = response.json()["dates"]
    assert row["scene_id"] == "withdrawn" and row["ready_indices"] == ["ndvi"]
