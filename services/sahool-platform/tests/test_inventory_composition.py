"""Inventory composition, receipt chronology and legacy key compatibility."""

from datetime import date, timedelta

import pytest
from api.idempotency import request_digest
from api.inventory_models import (
    InventoryBatchRequest,
    InventoryItemRequest,
    InventorySupplierReview,
    verified_supplier_name,
)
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
    old = request_digest(
        {
            "scope": "item",
            "request": req.model_dump(
                include={
                    "quantity",
                    "unit",
                    "batch_code",
                    "expiry_date",
                    "received_at",
                    "supplier",
                    "notes",
                }
            ),
        }
    )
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


SUPPLIER_ID = "768b843b-fbe2-4192-922a-b33ec7379757"
REVIEW = {
    "supplier_id": SUPPLIER_ID,
    "action": "approve_supplier",
    "approval_ref": " register 14 ",
    "approved_from": "2026-01-01",
    "approved_until": "2026-01-02",
    "expected_revision": 0,
}
SUPPLIER = {
    "name": " مورد ",
    "active": True,
    "input_approval_ref": "register 14",
    "input_approved_by": "owner",
    "input_approved_from": DATE,
    "input_approved_until": DATE + DAY,
    "checked_on": DATE + DAY,
}


def test_supplier_review_approval_and_revocation():
    review = InventorySupplierReview(**REVIEW)
    assert review.approval_ref == "register 14"
    assert review.approved_from == DATE and review.approved_until == DATE + DAY
    revoke = review.model_dump(exclude={"approved_from", "approved_until"})
    revoke["action"] = "revoke_supplier"
    assert InventorySupplierReview(**revoke).approved_until is None


@pytest.mark.parametrize(
    "patch",
    [
        {"action": "revoke_supplier"},
        {"approved_from": None},
        {"approved_until": None},
        {"approved_from": "2026-01-03"},
        {"approved_until": "2026-01-02T00:00:00Z"},
        {"approved_from": 1767225600},
        {"approved_from": "1767225600"},
        {"approval_ref": " "},
        {"expected_revision": True},
        {"expected_revision": -1},
        {"supplier_id": "vendor"},
        {"tenant_id": SUPPLIER_ID},
        {"approved_by": "owner"},
    ],
)
def test_invalid_supplier_review(patch):
    with pytest.raises(ValidationError):
        InventorySupplierReview(**(REVIEW | patch))


def test_supplier_review_cannot_create_stock():
    with pytest.raises(ValidationError):
        InventoryItemRequest(**ITEM, **REVIEW)
    with pytest.raises(ValidationError):
        InventoryBatchRequest(quantity=1, **REVIEW)


def test_verified_supplier_identity_and_inclusive_dates():
    assert verified_supplier_name(SUPPLIER, DATE, None) == "مورد"
    assert verified_supplier_name(SUPPLIER, DATE + DAY, " مورد ") == "مورد"
    with pytest.raises(ValueError, match="inventory_supplier_name_mismatch"):
        verified_supplier_name(SUPPLIER, DATE, "another")
    assert _receipt_digest(
        InventoryBatchRequest(quantity=1, supplier_id=SUPPLIER_ID), "item"
    ) != _receipt_digest(InventoryBatchRequest(quantity=1), "item")


@pytest.mark.parametrize(
    "row",
    [
        None,
        {"active": True, "name": "مورد"},
        SUPPLIER | {"active": False},
        SUPPLIER | {"name": " "},
        SUPPLIER | {"input_approved_by": None},
        SUPPLIER | {"input_approval_ref": "  "},
        SUPPLIER | {"input_approved_from": DATE + DAY},
        SUPPLIER | {"input_approved_until": DATE},
        SUPPLIER | {"checked_on": DATE - DAY},
        SUPPLIER | {"checked_on": None},
    ],
)
def test_supplier_approval_must_cover_receipt_and_check_date(row):
    with pytest.raises(ValueError, match="inventory_supplier_not_approved"):
        verified_supplier_name(row, DATE, None)


@pytest.mark.parametrize("value", [100_000_000_000, 1e90, "0.0001", 1.2345, "1e-400", "invalid"])
def test_stock_amount_must_fit_numeric_14_3_without_rounding(value):
    with pytest.raises(ValidationError):
        InventoryBatchRequest(quantity=value)
    with pytest.raises(ValidationError):
        InventoryItemRequest(**ITEM, reorder_level=value)


@pytest.mark.parametrize("value", ["99999999999.999", "0.0010", "1.0e-3", 0])
def test_stock_amount_accepts_exact_storage_boundaries(value):
    assert InventoryBatchRequest(quantity=value).quantity == float(value)
    assert InventoryItemRequest(**ITEM, reorder_level=value).reorder_level == float(value)
