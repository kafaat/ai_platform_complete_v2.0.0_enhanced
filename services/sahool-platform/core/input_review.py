"""Owner-only inventory evidence, without new routes, writes or implicit product links."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from core.farm_operations_ledger import fetch_operation_records

# A regional cell must represent at least three distinct fields. Neither the
# raw field list nor a subtotal for the suppressed cells leaves this module.
_MIN_FIELDS = 3


async def commercial_identity(conn, tenant: str, term: str) -> dict:
    """Resolve SKU, market UUID, Odoo number or either label. Never pick the first alias."""
    rows = await conn.fetch(
        """SELECT product_id, odoo_product_id, sku, category, active
             FROM market_products
            WHERE tenant_id=$1::uuid AND (
                product_id::text=lower($2) OR odoo_product_id::text=$2 OR
                lower(btrim(sku))=lower($2) OR lower(btrim(product_name))=lower($2)
                OR lower(btrim(product_name_ar))=lower($2))
            ORDER BY product_id LIMIT 2""",
        tenant,
        term,
    )
    if not rows:
        return {"status": "unknown"}
    if len(rows) != 1:
        return {"status": "ambiguous"}
    row = rows[0]
    if not row["active"]:
        return {"status": "inactive"}
    return {
        "status": "matched",
        "product_id": str(row["product_id"]),
        "odoo_product_id": row["odoo_product_id"],
        "category": row["category"],
        "sku": row["sku"],
    }


async def supplier_quality(conn, tenant: str, supplier: UUID) -> dict | None:
    """Latest reported outcome per lot. A recall is not proof of return to a supplier."""
    row = await conn.fetchrow(
        """SELECT count(b.batch_id) AS lots,
                  count(*) FILTER (WHERE b.recall_alert_id IS NOT NULL) AS recalled,
                  count(*) FILTER (WHERE b.lab_reports->-1->'evidence'->>'result'='pass') AS passed,
                  count(*) FILTER (WHERE b.lab_reports->-1->'evidence'->>'result'='fail') AS failed,
                  count(*) FILTER (WHERE b.lab_reports->-1->'evidence'->>'result'='inconclusive')
                      AS inconclusive
             FROM market_suppliers s
             LEFT JOIN inventory_batches b
               ON b.tenant_id=s.tenant_id AND b.supplier_id=s.supplier_id
            WHERE s.tenant_id=$1::uuid AND s.supplier_id=$2::uuid
            GROUP BY s.supplier_id""",
        tenant,
        supplier,
    )
    if row is None:
        return None
    tested = row["passed"] + row["failed"]
    return {
        **dict(row),
        "supplier_id": str(supplier),
        "basis": "latest_report_per_lot",
        "conclusive_lots": tested,
        "rejection_rate": row["failed"] / tested if tested else None,
        "recall_rate": row["recalled"] / row["lots"] if row["lots"] else None,
        "small_sample": tested < 5,
        "supplier_return_rate": None,
        "return_evidence": "unavailable",
    }


@dataclass
class _DistributionCell:
    fields: set[str] = field(default_factory=set)
    seasons: set[str] = field(default_factory=set)
    operations: int = 0
    quantity: Decimal = Decimal(0)


def distribution_cells(entries, regions: dict, *, as_of: date | None = None) -> dict:
    """Group completed, retained deductions by region, month and unit without unit conversion."""
    as_of = as_of or datetime.now(UTC).date()
    cells = defaultdict(_DistributionCell)
    incomplete = False
    for entry in entries:
        field = entry["field_id"]
        region = (regions.get(field) or "").strip()
        unit = (entry["deducted_unit"] or "").strip()
        try:
            quantity = Decimal(str(entry["deducted"]))
            operation_date = date.fromisoformat(entry["operation_date"])
        except (InvalidOperation, TypeError, ValueError):
            incomplete = True
            continue
        if (
            entry["status"] != "completed"
            # Match ACTUAL_OPERATION_SQL even when a next-day entry was
            # accepted by the ledger to tolerate a client's time zone.
            or operation_date > as_of
            or not field
            or not region
            or not unit
            or not quantity.is_finite()
            or quantity <= 0
            or quantity >= 10**11
            or quantity.as_tuple().exponent < -3
        ):
            incomplete = True
            continue
        cell = cells[region, operation_date.isoformat()[:7], unit]
        cell.fields.add(field)
        if entry["season_id"]:
            cell.seasons.add(entry["season_id"])
        else:
            incomplete = True
        cell.operations += 1
        cell.quantity += quantity
    visible = [
        {
            "region": region,
            "month": month,
            "unit": unit,
            "fields": len(cell.fields),
            "seasons": len(cell.seasons),
            "operations": cell.operations,
            "quantity": str(cell.quantity),
        }
        for (region, month, unit), cell in sorted(cells.items())
        if len(cell.fields) >= _MIN_FIELDS
    ]
    return {"cells": visible, "suppressed": len(visible) < len(cells), "incomplete": incomplete}


async def batch_distribution(conn, tenant: str, batch_id: str, visibility: str) -> dict | None:
    """Reuse the ledger's retained receipt rule; a partial page cannot establish a distribution."""
    lot = await conn.fetchrow(
        """SELECT CURRENT_DATE AS as_of, b.supplier_id, b.received_at, b.recall_alert_id IS NOT NULL AS recalled,
                  a.alert_id IS NOT NULL AS internal_alert_found
             FROM inventory_batches b
             LEFT JOIN alerts a ON a.alert_id=b.recall_alert_id AND a.tenant_id=b.tenant_id
            WHERE b.tenant_id=$1::uuid AND b.batch_id=$2""",
        tenant,
        batch_id,
    )
    if not lot:
        return None
    page = await fetch_operation_records(
        conn,
        tenant_id=tenant,
        visible_operation_sql=visibility,
        field_id=None,
        season_id=None,
        task_id=None,
        date_range=(None, None),
        inventory_batch_id=batch_id,
        farm_id=None,
    )
    review = {
        **dict(lot),
        "basis": page["source"],
        "external_delivery_verified": False,
        "truncated": page["truncated"],
    }
    if page["truncated"]:
        return {**review, "cells": [], "incomplete": True}
    entries = page["entries"]
    fields = list({row["field_id"] for row in entries if row["field_id"]})
    rows = await conn.fetch(
        "SELECT field_id, region FROM fields WHERE tenant_id=$1::uuid AND field_id=ANY($2::text[])",
        tenant,
        fields,
    )
    return {
        **review,
        **distribution_cells(
            entries, {r["field_id"]: r["region"] for r in rows}, as_of=lot["as_of"]
        ),
    }
