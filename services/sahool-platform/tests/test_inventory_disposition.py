"""Inventory batch disposition and debit boundary tests."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api.inventory_models import InventoryBatchHoldRequest, InventoryBatchRequest
from api.routers import inventory
from core import farm_operations_ledger as ledger
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError

LINE = ledger.InventoryDeductionLine("b", "i", "kg", Decimal("2"))
USER = SimpleNamespace(tenant_id="tenant", user_id="operator")
BODY = {"action": "hold", "batch_id": "b", "expected_revision": 0, "reason": "rejected"}


@pytest.mark.parametrize(
    "hold,expired,reason",
    [
        (True, False, "inventory_batch_on_hold"),
        (True, None, "inventory_batch_on_hold"),
        (False, True, "inventory_batch_expired"),
        (False, None, None),
        (False, False, None),
    ],
)
def test_disposition(hold, expired, reason):
    conn = AsyncMock()
    conn.fetchrow.return_value = dict(
        item_id="i", quantity=10, unit="kg", on_hold=hold, expired=expired, not_received=False
    )
    conn.fetchval.return_value = 8
    call = ledger.apply_inventory_deduction(conn, tenant_id="t", operation_id="o", plan=[LINE])
    if reason:
        with pytest.raises(ledger.InventoryDeductionRefused) as e:
            asyncio.run(call)
        assert e.value.detail["reason"] == reason
        conn.fetchval.assert_not_called()
    else:
        assert asyncio.run(call)[0]["quantity_after"] == 8
        assert "NOT on_hold" in conn.fetchval.call_args.args[0]
    assert "FOR UPDATE OF b" in conn.fetchrow.call_args.args[0]
    assert "b.expiry_date < CURRENT_DATE" in conn.fetchrow.call_args.args[0]


def test_return_on_hold():
    conn = AsyncMock()
    conn.fetchrow.return_value = dict(
        item_id="i", quantity=10, unit="kg", on_hold=True, expired=True
    )
    conn.fetchval.return_value = 12
    assert (
        asyncio.run(
            ledger.apply_inventory_return(conn, tenant_id="t", operation_id="o", line=LINE)
        )["quantity_after"]
        == 12
    )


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


@pytest.mark.parametrize(
    "state,revision,action,error",
    [
        (None, 0, "hold", 404),
        (False, 1, "hold", 409),
        (False, 0, "release", 409),
        (True, 0, "hold", 409),
        (False, 0, "hold", None),
        (True, 1, "release", None),
    ],
)
def test_disposition_command(monkeypatch, state, revision, action, error):
    conn = AsyncMock()
    conn.fetchrow.return_value = (
        None if state is None else dict(on_hold=state, hold_revision=revision)
    )
    conn.fetchval.return_value = revision + 1

    @asynccontextmanager
    async def connection(user):
        assert user is USER
        yield conn

    async def run(store, key, work, **kwargs):
        assert kwargs["actor_id"] == "operator" and kwargs["tenant_id"] == "tenant"
        assert key == "key"
        return await work()

    monkeypatch.setattr(inventory, "tenant_connection", connection)
    monkeypatch.setattr(inventory, "get_pool", lambda: None)
    monkeypatch.setattr(inventory, "_idempotent", run)
    body = InventoryBatchHoldRequest(
        **(
            BODY
            | {"action": action, "expected_revision": int(action == "release" and state is True)}
        )
    )
    call = inventory.add_inventory_batch("i", body, idem="key", user=USER)
    if error:
        with pytest.raises(HTTPException) as e:
            asyncio.run(call)
        assert e.value.status_code == error
        conn.fetchval.assert_not_called()
    else:
        receipt = asyncio.run(call)
        assert receipt["hold_revision"] == revision + 1
        assert receipt["on_hold"] is (action == "hold")
        assert conn.fetchval.call_args.args[1:] == (
            "b",
            "tenant",
            "i",
            action == "hold",
            "rejected",
            "operator",
        )
    assert "FOR UPDATE" in conn.fetchrow.call_args.args[0]
    assert conn.fetchrow.call_args.args[1:] == ("b", "tenant", "i")


def test_key_required():
    with pytest.raises(HTTPException) as e:
        asyncio.run(
            inventory.add_inventory_batch(
                "i", InventoryBatchHoldRequest(**BODY), idem=None, user=USER
            )
        )
    assert e.value.status_code == 428


def test_deduction_rejects_preexisting_future_batch():
    conn = AsyncMock()
    conn.fetchrow.return_value = dict(
        item_id="i", quantity=10, unit="kg", on_hold=False, expired=False, not_received=True
    )
    with pytest.raises(ledger.InventoryDeductionRefused) as exc:
        asyncio.run(
            ledger.apply_inventory_deduction(conn, tenant_id="t", operation_id="o", plan=[LINE])
        )
    assert exc.value.detail["reason"] == "inventory_batch_not_received"
    conn.fetchval.assert_not_awaited()
