"""Reclamation must consume drainage evidence for the same survey and retain its lineage."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from shared.contracts.soil.p3 import ReclamationAssessmentRequest


@pytest.fixture
def witness(monkeypatch):
    from routers import p3_products as route

    request = ReclamationAssessmentRequest(
        tenant_id="synthetic-a",
        field_id="pivot-b",
        geometry_hash="survey-new",
        salinity_probability=0.2,
        sodicity_probability=0.1,
        gypsum_probability=0.1,
        stoniness_fraction=0.1,
        compaction_risk=0.2,
        leveling_need=0.2,
        drainage_need="surface",
        crop_suitability_score=0.8,
    )
    latest = AsyncMock()
    save = AsyncMock(side_effect=lambda *args, **kwargs: kwargs)
    monkeypatch.setattr(route, "_scope", AsyncMock(return_value="synthetic-a"))
    monkeypatch.setattr(route.p3_store, "latest", latest)
    monkeypatch.setattr(route.p3_store, "save", save)

    def invoke(evidence):
        latest.return_value = evidence
        return asyncio.run(route.reclamation("pivot-b", request, "token"))

    return invoke, latest, save, route


def assessment(product_id="dap-1", geometry="survey-new", need="surface"):
    return {"product_id": product_id, "geometry_hash": geometry, "drainage_need": need}


@pytest.mark.parametrize("geometry", ["survey-old", None])
def test_reject_stale_geometry(witness, geometry):
    invoke, _, save, _ = witness
    with pytest.raises(HTTPException) as exc:
        invoke(assessment(geometry=geometry))
    assert exc.value.status_code == 409
    save.assert_not_called()


def test_new_drainage_evidence_has_new_identity(witness):
    invoke, _, _, _ = witness
    a = invoke(assessment("dap-1"))
    b = invoke(assessment("dap-2"))
    assert a["identity_hash"] != b["identity_hash"]
    assert b["payload"]["provenance"]["drainage_assessment_product_id"] == "dap-2"


def test_caller_asserted_cannot_overwrite_stored_evidence(witness):
    invoke, _, _, _ = witness
    a = invoke(None)
    b = invoke(assessment())
    assert a["identity_hash"] != b["identity_hash"]
    assert a["payload"]["provenance"]["drainage_need_source"] == "caller_asserted"


def test_replay_same_evidence_is_stable(witness):
    invoke, latest, _, route = witness
    a = invoke(assessment())
    b = invoke(assessment())
    assert a["identity_hash"] == b["identity_hash"]
    latest.assert_awaited_with(
        route.main._pool,
        table="soil_drainage_assessments",
        tenant_id="synthetic-a",
        field_id="pivot-b",
    )


def test_conflicting_need_still_rejected(witness):
    invoke, _, save, _ = witness
    with pytest.raises(HTTPException) as exc:
        invoke(assessment(need="combined"))
    assert exc.value.status_code == 409
    save.assert_not_called()


def test_reclamation_binds_exact_drainage_snapshot_not_timestamp(witness):
    invoke, _, _, route = witness
    original = {**assessment(), "limitations": [], "generated_at": "2026-12-08T00:00:00Z"}
    first = invoke(original)
    expected = route._identity(
        {key: value for key, value in original.items() if key != "generated_at"}
    )
    assert first["payload"]["provenance"]["drainage_assessment_snapshot_digest"] == expected
    replay = invoke({**original, "generated_at": "2026-12-09T00:00:00Z"})
    assert replay["identity_hash"] == first["identity_hash"]
    changed = invoke({**original, "limitations": ["new_evidence"]})
    assert changed["identity_hash"] != first["identity_hash"]
