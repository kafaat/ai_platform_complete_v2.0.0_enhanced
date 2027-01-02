"""api/inventory_models.py — نماذج طلبات المخزون (Inventory request models).

مُستخرَجة حرفيّاً من ``api/main.py`` ضمن تفكيك الراوترات (B1).
self-contained: تعتمد على pydantic + stdlib فقط.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator


# ─── المخزون (Inventory) — الطبقة ١٠ (v22) ───────────────────────
class ActiveIngredient(BaseModel):
    """Reported label data only. Concentrations carry an explicit basis."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    name: str = Field(min_length=1, max_length=120)
    concentration: float = Field(gt=0, allow_inf_nan=False)
    unit: Literal["g/L", "g/kg", "% w/w", "% w/v", "% v/v"]


class InventoryComposition(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    formulation: str = Field(min_length=1, max_length=80)
    active_ingredients: list[ActiveIngredient] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_label(self):
        names = {" ".join(a.name.casefold().split()) for a in self.active_ingredients}
        if len(names) != len(self.active_ingredients):
            raise ValueError("inventory_duplicate_active_ingredient")
        mass = Decimal(0)
        volume = Decimal(0)
        for a in self.active_ingredients:
            amount = Decimal(str(a.concentration))
            if a.unit == "g/kg":
                mass += amount
            elif a.unit == "% w/w":
                mass += amount * 10
            elif a.unit == "% v/v":
                volume += amount
        if mass > 1000 or volume > 100:
            raise ValueError("inventory_invalid_composition_fraction")
        return self


def _validate_stock_quantity(value):
    """Check the NUMERIC(14,3) limits before float coercion can round a tiny amount to zero."""
    if isinstance(value, bool):
        raise ValueError("inventory_boolean_quantity")
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("inventory_invalid_quantity") from exc
    if (
        not amount.is_finite()
        or not 0 <= amount < 10**11
        or amount != amount.quantize(Decimal("0.001"))
    ):
        raise ValueError("inventory_quantity_out_of_range")
    return value


# Retain numeric strings accepted by existing clients, but never turn true into one unit.
StockQuantity = Annotated[
    float, Field(ge=0, allow_inf_nan=False), BeforeValidator(_validate_stock_quantity)
]


def _supplier_review_date(value):
    if value is None or type(value) is date:
        return value
    if not isinstance(value, str) or len(value) != 10 or value[4] != "-" or value[7] != "-":
        raise ValueError("inventory_supplier_invalid_date")
    return date.fromisoformat(value)


class InventorySupplierReview(BaseModel):
    """The reviewer and tenant come from the authenticated request."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["approve_supplier", "revoke_supplier"]
    supplier_id: UUID
    approval_ref: str = Field(min_length=1, max_length=120)
    approved_from: Annotated[date | None, BeforeValidator(_supplier_review_date)] = None
    approved_until: Annotated[date | None, BeforeValidator(_supplier_review_date)] = None
    expected_revision: int = Field(strict=True, ge=0, le=9223372036854775806)

    @model_validator(mode="after")
    def validate_window(self):
        if self.action == "approve_supplier":
            if (
                not self.approved_from
                or not self.approved_until
                or self.approved_from > self.approved_until
            ):
                raise ValueError("inventory_supplier_invalid_window")
        elif self.approved_from or self.approved_until:
            raise ValueError("inventory_supplier_revocation_has_dates")
        return self


def verified_supplier_name(
    row: Mapping | None, received_on: date, supplied_name: str | None
) -> str:
    """Use only a tenant-scoped, locked market supplier and database check date."""
    if not row or row.get("active") is not True:
        raise ValueError("inventory_supplier_not_approved")
    start = row.get("input_approved_from")
    end = row.get("input_approved_until")
    checked = row.get("checked_on")
    if (
        not all(type(d) is date for d in (start, end, received_on, checked))
        or not start <= received_on <= checked <= end
        or not all(
            isinstance(row.get(k), str) and row[k].strip()
            for k in ("input_approval_ref", "input_approved_by", "name")
        )
    ):
        raise ValueError("inventory_supplier_not_approved")
    name = row["name"].strip()
    if len(name) > 120 or (supplied_name is not None and supplied_name.strip() != name):
        raise ValueError("inventory_supplier_name_mismatch")
    return name


class InventoryItemRequest(BaseModel):
    market_product_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    composition: InventoryComposition | None = None
    category: str = Field(pattern="^(fertilizer|pesticide|seed|spare_part|other)$")
    name: str = Field(min_length=1, max_length=120)
    unit: str = "unit"
    reorder_level: StockQuantity | None = None
    notes: str | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_action_as_item(cls, data):
        if isinstance(data, dict) and "action" in data:
            raise ValueError("inventory_action_is_not_an_item")
        return data


class InventoryBatchRequest(BaseModel):
    quantity: StockQuantity
    unit: str | None = None
    batch_code: str | None = Field(default=None, max_length=80)
    production_date: str | None = None
    expiry_date: str | None = None  # ISO date
    received_at: str | None = None
    supplier: str | None = Field(default=None, max_length=120)
    supplier_id: UUID | None = None
    notes: str | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_hold_as_receipt(cls, data):
        if (
            isinstance(data, dict)
            and {
                "action",
                "expected_revision",
                "on_hold",
                "lab_evidence",
                "recall_alert_id",
                "supplier_approval",
                "lab_reports",
            }
            & data.keys()
        ):
            raise ValueError("inventory_hold_is_not_a_receipt")
        return data


class InventoryLabEvidence(BaseModel):
    """Reported lot assay linked to a specific document version, never a release authority."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    sample_id: str = Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")
    laboratory: str = Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")
    doc_id: str = Field(min_length=1, max_length=50, pattern=r"^[^\x00-\x1f\x7f]+$")
    version: int = Field(ge=1, le=2147483647)
    sampled_on: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    reported_on: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    result: Literal["pass", "fail", "inconclusive"]

    @model_validator(mode="after")
    def validate_chronology(self):
        if date.fromisoformat(self.sampled_on) > date.fromisoformat(self.reported_on):
            raise ValueError("inventory_lab_report_before_sampling")
        return self


def validate_inventory_lab_evidence(
    evidence: InventoryLabEvidence,
    document: Mapping | None,
    *,
    tenant_id: str | UUID,
    production_date: date | None,
    checked_on: date,
) -> None:
    """Check the visible locked document and lot dates without inferring approval."""
    if (
        document is None
        or str(document["tenant_id"]) != str(tenant_id)
        or document["doc_id"] != evidence.doc_id
        or document["version"] != evidence.version
        or document["category"] != "lab_result"
        or document["field_id"] is not None
        or not (document["storage_ref"] or "").strip()
    ):
        raise ValueError("inventory_lab_document_unavailable")
    if (
        production_date is not None and date.fromisoformat(evidence.sampled_on) < production_date
    ) or date.fromisoformat(evidence.reported_on) > checked_on:
        raise ValueError("inventory_lab_date_out_of_range")


class InventoryBatchHoldRequest(BaseModel):
    """A disposition command never creates stock or changes quantity."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    action: Literal["hold", "release", "record_lab", "recall"]
    batch_id: str = Field(min_length=1, max_length=50)
    reason: str = Field(min_length=1, max_length=500)
    expected_revision: int = Field(ge=0, le=9223372036854775806)

    lab_evidence: InventoryLabEvidence | None = None

    @model_validator(mode="after")
    def check_lab_action(self):
        if (self.action == "record_lab") != (self.lab_evidence is not None):
            raise ValueError("inventory_lab_action_mismatch")
        return self


# Dated evidence for planning only. Only a server-installed snapshot can be used.
class ProductRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, str_strip_whitespace=True)
    tenant_id: str = Field(min_length=1)
    product_id: str = Field(min_length=1)
    crop: str = Field(min_length=1)
    region: str = Field(min_length=1)
    reference: str = Field(min_length=1)
    valid_from: date
    valid_until: date
    status: Literal["registered", "revoked", "suspended"]


class ProductRegistrations(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    checked_on: date
    records: tuple[ProductRegistration, ...]


def screen_registration(
    registry: ProductRegistrations,
    stored: dict,
    tenant: str,
    payload: dict,
    today: date,
) -> dict:
    """Use the persisted recommendation and the field region, never client-supplied approval."""
    if not isinstance(registry, ProductRegistrations) or registry.checked_on != today:
        raise ValueError("product_registry_not_current")
    rec = stored.get("recommendation")
    if not isinstance(rec, dict):
        raise ValueError("product_scope_missing")
    product, crop, region = rec.get("product_id"), stored.get("crop"), stored.get("field_region")
    if not all(isinstance(x, str) and x.strip() for x in (product, crop, region)):
        raise ValueError("product_scope_missing")
    matches = [
        entry
        for entry in registry.records
        if entry.tenant_id == tenant
        and entry.product_id == product
        and entry.crop.casefold() == crop.strip().casefold()
        and entry.region.casefold() == region.strip().casefold()
    ]
    if len(matches) != 1 or matches[0].status != "registered":
        raise ValueError("product_registration_unconfirmed")
    record = matches[0]
    due = payload.get("due_date", today.isoformat())
    try:
        use_on = date.fromisoformat(due)
    except (TypeError, ValueError) as exc:
        raise ValueError("product_use_date_invalid") from exc
    if not record.valid_from <= today <= use_on <= record.valid_until:
        raise ValueError("product_registration_outside_window")
    return {
        "status": "matched_for_planning",
        "reference": record.reference,
        "product_id": product,
        "region": record.region,
        "crop": record.crop,
        "valid_until": record.valid_until.isoformat(),
        "checked_on": today.isoformat(),
        "use_on": use_on.isoformat(),
        "execution_authorized": False,
        "warning_ar": "مطابقة للتخطيط فقط. يلزم التحقق مجددًا قبل أي استخدام.",
    }
