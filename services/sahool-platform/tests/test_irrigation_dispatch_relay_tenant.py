"""Contract for refusing invalid tenant identities at relay intake."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


@pytest.mark.parametrize(
    "event_type",
    ["irrigation.reservation.dispatch_requested", "irrigation.reservation.dispatch_failed"],
)
@pytest.mark.parametrize(
    "tenant_fields",
    [
        {},
        {"tenant_id": None},
        {"tenant_id": ""},
        {"tenant_id": "   "},
        {"tenant_id": " t-1"},
        {"tenant_id": "t-1 "},
        {"tenant_id": 123},
        {"tenant_id": True},
        {"tenant_id": []},
        {"tenant_id": {}},
    ],
)
async def test_invalid_tenant_is_refused_before_owner_post(event_type, tenant_fields, monkeypatch):
    # The worker image puts the API directory on PYTHONPATH for its sibling imports.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "api"))
    worker = importlib.import_module("api.irrigation_dispatch_relay_worker")
    envelope = {
        "event_id": "evt-1",
        "event_type": event_type,
        "payload": {"evaluation_id": "ev-9"},
        **tenant_fields,
    }
    post = AsyncMock()

    result = await worker.handle_delivered_message(json.dumps(envelope).encode(), post_fn=post)

    post.assert_not_called()
    assert result == {"outcome": "skipped", "reason": "invalid_tenant_id"}
    assert worker.settlement_for(result) == "term"
