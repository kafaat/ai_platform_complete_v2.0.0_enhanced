"""Dated, tenant-specific product evidence for planning only.

Deployment code may install a verified, complete snapshot on
``app.state.product_registrations``. This module has no registry write surface.
A missing feed preserves unverified planning; an installed feed requires an
unambiguous match. A planning result never authorizes field execution.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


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
