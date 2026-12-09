"""Lab 1795-v2 RB7: the economics GET adds the owner readback next to the stored
provenance and must not replace it."""

import asyncio
from unittest.mock import AsyncMock

from test_reclamation_economics_owner_link import _assessment


def test_readback_keeps_the_stored_provenance_beside_the_status(monkeypatch):
    from routers import p3_products as routes

    current = _assessment()
    source = {
        "product_id": current["product_id"],
        "assessment_content_digest": routes._identity(current),
    }
    stored = {
        "gypsum_quantity_source": source,
        "not_a_financial_guarantee": True,
        "method": "planning_scenarios",
    }
    out = {"product_id": "eco-a", "provenance": dict(stored)}
    monkeypatch.setattr(routes, "_current", AsyncMock(return_value=out))
    monkeypatch.setattr(routes, "_tenant", lambda: "tenant-a")
    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes.p3_store, "latest", AsyncMock(return_value=current))
    result = asyncio.run(routes.get_economics("pivot-a", "token"))
    provenance = result["provenance"]
    assert set(provenance) == set(stored) | {"owner_source_readback"}
    assert {key: provenance[key] for key in stored} == stored
    assert result["product_id"] == "eco-a"
