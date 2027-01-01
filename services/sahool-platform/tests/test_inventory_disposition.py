"""Inventory batch disposition and debit boundary tests."""

import asyncio
from types import SimpleNamespace

import pytest
from api.inventory_models import InventoryBatchHoldRequest, InventoryBatchRequest
from api.routers import inventory
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError

USER = SimpleNamespace(tenant_id="tenant", user_id="operator")
BODY = {"action": "hold", "batch_id": "b", "expected_revision": 0, "reason": "rejected"}


@pytest.mark.parametrize(
    "bad",
    [
        {"reason": "  "},
        {"expected_revision": True},
        {"action": "discard"},
        {"quantity": 3},
        {"expected_revision": -1},
    ],
)
def test_reject_invalid_hold_or_ambiguous_receipt(bad):
    with pytest.raises(ValidationError):
        TypeAdapter(InventoryBatchRequest | InventoryBatchHoldRequest).validate_python(BODY | bad)


def test_key_required():
    with pytest.raises(HTTPException) as e:
        asyncio.run(
            inventory.add_inventory_batch(
                "i", InventoryBatchHoldRequest(**BODY), idem=None, user=USER
            )
        )
    assert e.value.status_code == 428
