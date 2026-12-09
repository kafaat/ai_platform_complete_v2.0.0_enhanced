"""Drainage-only economics identity must follow the stored drainage evidence.

Hospital review of carrier #1795 (mutation (a)): dropping the drainage digest
from the economics identity when no gypsum assessment is linked survived, so two
different drainage assessments priced the same request under one identity.
"""

import asyncio
from unittest.mock import AsyncMock

from test_reclamation_economics_owner_link import _drainage_assessment, _request


def _save_identity(monkeypatch, drainage):
    from routers import p3_products as routes

    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    monkeypatch.setattr(routes.p3_store, "latest", AsyncMock(return_value=drainage))
    save = AsyncMock(return_value={"saved": True})
    monkeypatch.setattr(routes.p3_store, "save", save)
    req = _request(expected_reclamation_assessment_id=None, expected_drainage_assessment_id="dap-a")
    asyncio.run(routes.economics("pivot-a", req, "token"))
    kwargs = save.await_args.kwargs
    assert kwargs["version"] == "reclamation-economics-owner-drainage-v1"
    return kwargs["identity_hash"]


def test_drainage_only_identity_changes_with_the_drainage_evidence(monkeypatch):
    first = _save_identity(monkeypatch, _drainage_assessment())
    again = _save_identity(monkeypatch, _drainage_assessment())
    changed = _save_identity(monkeypatch, _drainage_assessment(limitations=["ksat_unknown"]))
    assert first == again
    assert changed != first
