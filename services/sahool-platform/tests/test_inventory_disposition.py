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
        {"action": "record_lab"},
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


def test_recall_notice_is_in_app_and_identifies_one_tenant_batch_revision():
    statements = []

    async def execute(sql, *args):
        statements.append((sql, args))

    def record(tenant, batch, revision):
        conn = SimpleNamespace(execute=execute)
        return asyncio.run(inventory._record_recall_alert(conn, tenant, batch, revision))

    alert_id = record("tenant-a", "bat_01", 3)
    assert len(statements) == 1
    sql, args = statements[0]
    assert "INSERT INTO alerts" in sql
    assert "$2::uuid, NULL, 'other', 'critical', $3, $4, 'active'" in sql
    assert "bat_01" not in sql and "tenant-a" not in sql
    assert args[:2] == (alert_id, "tenant-a")
    assert "استدعاء" in args[2] and "bat_01" in args[3]
    assert len(alert_id) <= 50
    assert alert_id == record("tenant-a", "bat_01", 3)
    assert alert_id != record("tenant-b", "bat_01", 3)
    assert alert_id != record("tenant-a", "bat_02", 3)
    assert alert_id != record("tenant-a", "bat_01", 4)


def test_recall_notice_failure_propagates_to_disposition_transaction():
    async def execute(*args):
        raise RuntimeError("alerts unavailable")

    with pytest.raises(RuntimeError, match="alerts unavailable"):
        asyncio.run(
            inventory._record_recall_alert(
                SimpleNamespace(execute=execute), "tenant-a", "bat_01", 3
            )
        )


@pytest.mark.parametrize("batch", ["  ", "a" * 51])
def test_empty_or_oversize_recall_lookup_is_rejected(batch):
    with pytest.raises(HTTPException) as invalid:
        asyncio.run(inventory.list_expiring_batches(user=USER, batch_id=batch))
    assert (invalid.value.status_code, invalid.value.detail) == (422, "inventory_invalid_batch_id")
