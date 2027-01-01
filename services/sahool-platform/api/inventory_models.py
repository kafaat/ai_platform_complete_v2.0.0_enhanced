"""api/inventory_models.py — نماذج طلبات المخزون (Inventory request models).

مُستخرَجة حرفيّاً من ``api/main.py`` ضمن تفكيك الراوترات (B1).
self-contained: تعتمد على pydantic + stdlib فقط.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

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


def _reject_boolean_quantity(value):
    if isinstance(value, bool):
        raise ValueError("inventory_boolean_quantity")
    return value


# Retain numeric strings accepted by existing clients, but never turn true into one unit.
StockQuantity = Annotated[
    float, Field(ge=0, allow_inf_nan=False), BeforeValidator(_reject_boolean_quantity)
]


class InventoryItemRequest(BaseModel):
    composition: InventoryComposition | None = None
    category: str = Field(pattern="^(fertilizer|pesticide|seed|spare_part|other)$")
    name: str = Field(min_length=1, max_length=120)
    unit: str = "unit"
    reorder_level: StockQuantity | None = None
    notes: str | None = None


class InventoryBatchRequest(BaseModel):
    quantity: StockQuantity
    unit: str | None = None
    batch_code: str | None = Field(default=None, max_length=80)
    production_date: str | None = None
    expiry_date: str | None = None  # ISO date
    received_at: str | None = None
    supplier: str | None = Field(default=None, max_length=120)
    notes: str | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_hold_as_receipt(cls, data):
        if isinstance(data, dict) and {"action", "expected_revision", "on_hold"} & data.keys():
            raise ValueError("inventory_hold_is_not_a_receipt")
        return data


class InventoryBatchHoldRequest(BaseModel):
    """A disposition command never creates stock or changes quantity."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    action: Literal["hold", "release"]
    batch_id: str = Field(min_length=1, max_length=50)
    reason: str = Field(min_length=1, max_length=500)
    expected_revision: int = Field(ge=0, le=9223372036854775806)
