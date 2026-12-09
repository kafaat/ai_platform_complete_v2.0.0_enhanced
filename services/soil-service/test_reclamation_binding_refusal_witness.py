"""Lab 1795-v1 survivors in the reclamation economics bindings.

G08/G09/G12: the gypsum binding must refuse a scenario whose input quality or basis
is not the declared planning-only kind, and an infinite rate. D05-D07: the drainage
binding must refuse each missing screening disclaimer on its own. R01: the route must
refuse a reclamation/drainage pair from the same chain whose geometries differ.
"""

import asyncio
from unittest.mock import AsyncMock

import p3_products as owner
import pytest
from fastapi import HTTPException
from test_reclamation_economics_owner_link import (
    _assessment,
    _drainage_assessment,
    _linked_assessment,
    _request,
)


@pytest.mark.parametrize(
    "override",
    [
        {"input_quality": "verified"},
        {"input_basis": "measured"},
        {"estimate": {"gypsum_t_per_ha": float("inf")}},
    ],
)
def test_gypsum_binding_refuses_each_unplanned_scenario_field(override):
    assessment = _assessment()
    assessment["provenance"]["gypsum_scenario"].update(override)
    with pytest.raises(ValueError):
        owner.bind_reclamation_gypsum(_request(), assessment)


@pytest.mark.parametrize(
    "provenance",
    [
        {
            "method": "engineering_design",
            "engineering_design": False,
            "requires_field_verification": True,
        },
        {
            "method": "governed_multi_evidence_screening",
            "engineering_design": True,
            "requires_field_verification": True,
        },
        {
            "method": "governed_multi_evidence_screening",
            "engineering_design": False,
            "requires_field_verification": False,
        },
    ],
)
def test_drainage_binding_refuses_each_missing_screening_disclaimer(provenance):
    req = _request(expected_reclamation_assessment_id=None, expected_drainage_assessment_id="dap-a")
    with pytest.raises(ValueError):
        owner.bind_reclamation_drainage(req, _drainage_assessment(provenance=provenance))


def test_same_chain_pair_with_different_geometry_is_refused_without_save(monkeypatch):
    from routers import p3_products as routes

    drainage = _drainage_assessment(geometry_hash="geometry-b")
    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    monkeypatch.setattr(
        routes.p3_store, "latest", AsyncMock(side_effect=[_linked_assessment(drainage), drainage])
    )
    save = AsyncMock()
    monkeypatch.setattr(routes.p3_store, "save", save)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            routes.economics("pivot-a", _request(expected_drainage_assessment_id="dap-a"), "token")
        )
    assert exc.value.status_code == 409
    assert "geometry" in exc.value.detail
    save.assert_not_awaited()
