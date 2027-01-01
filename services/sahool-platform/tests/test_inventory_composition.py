"""Inventory composition, receipt chronology and legacy key compatibility."""

from datetime import date, timedelta

import pytest
from api.idempotency import request_digest
from api.inventory_models import InventoryBatchRequest, InventoryItemRequest
from api.routers.inventory import _check_receipt, _receipt_digest
from fastapi import HTTPException
from pydantic import ValidationError

A = {"name": "A", "concentration": 10.0, "unit": "% w/w"}
B = {"name": "B", "concentration": 900.0, "unit": "g/kg"}
LABEL = {"formulation": "WP", "active_ingredients": [A, B]}
ITEM = {"category": "pesticide", "name": "test"}
DATE = date(2026, 1, 1)
DAY = timedelta(days=1)


@pytest.mark.parametrize(
    "ingredients",
    [
        [],
        [A, A | {"name": " a "}],
        [A, B | {"concentration": 901}],
        [A | {"concentration": float("nan")}],
        [A | {"concentration": True}],
        [A | {"unit": "%"}],
        [A | {"concentration": 0}],
        [A | {"concentration": -1}],
        [A | {"name": " "}],
        [A | {"unit": "% v/v", "concentration": 101}],
        [A | {"approved": True}],
    ],
)
def test_invalid_inventory_label(ingredients):
    with pytest.raises(ValidationError):
        InventoryItemRequest(**ITEM, composition=LABEL | {"active_ingredients": ingredients})


def test_label_is_in_digest_and_legacy_digest_unchanged():
    item = InventoryItemRequest(**ITEM)
    assert _receipt_digest(item) == request_digest(item.model_dump(exclude={"composition"}))
    labelled = InventoryItemRequest(**ITEM, composition=LABEL)
    assert labelled.composition.model_dump() == LABEL
    assert _receipt_digest(item) != _receipt_digest(labelled)
    req = InventoryBatchRequest(quantity=5)
    old = request_digest({"scope": "item", "request": req.model_dump(exclude={"production_date"})})
    assert _receipt_digest(req, "item") == old
    req.production_date = "2025-12-31"
    assert _receipt_digest(req, "item") != old


@pytest.mark.parametrize(
    "production,expiry,code,supplier,trace,reason",
    [
        (None, None, None, None, False, None),
        (DATE, DATE, "lot", "supplier", True, None),
        (DATE, DATE - DAY, "lot", "supplier", False, "inventory_invalid_batch_chronology"),
        (DATE + DAY, None, None, None, False, "inventory_invalid_batch_chronology"),
        (DATE, None, "lot", "supplier", True, "inventory_pesticide_trace_required"),
        (None, DATE, "lot", "supplier", True, "inventory_pesticide_trace_required"),
        (DATE, DATE, " ", "supplier", True, "inventory_pesticide_trace_required"),
        (DATE, DATE, "lot", " ", True, "inventory_pesticide_trace_required"),
    ],
)
def test_receipt_chronology_and_identity(production, expiry, code, supplier, trace, reason):
    body = InventoryBatchRequest(quantity=1, batch_code=code, supplier=supplier)
    if reason:
        with pytest.raises(HTTPException) as err:
            _check_receipt(body, production, DATE, expiry, trace)
        assert err.value.status_code == 422 and err.value.detail == reason
    else:
        _check_receipt(body, production, DATE, expiry, trace)


def test_future_batch_is_not_a_receipt():
    tomorrow = date.today() + DAY
    body = InventoryBatchRequest(quantity=1, batch_code="B", supplier="S")
    with pytest.raises(HTTPException, match="inventory_invalid_batch_chronology"):
        _check_receipt(body, tomorrow, tomorrow, tomorrow + DAY, True)


@pytest.mark.parametrize("value", [True, False, "Infinity", "NaN", float("inf"), "1e999", -1])
def test_inventory_rejects_unusable_stock_amounts(value):
    with pytest.raises(ValidationError):
        InventoryBatchRequest(quantity=value)
    with pytest.raises(ValidationError):
        InventoryItemRequest(**ITEM, reorder_level=value)


@pytest.mark.parametrize("value", [0, 0.5, "1.25"])
def test_inventory_preserves_legacy_stock_amounts(value):
    assert InventoryBatchRequest(quantity=value).quantity == float(value)
    assert InventoryItemRequest(**ITEM, reorder_level=value).reorder_level == float(value)
