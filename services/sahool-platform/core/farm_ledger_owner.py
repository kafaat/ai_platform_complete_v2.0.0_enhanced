"""Tenant-bound ledger submissions to the field service's v344 command."""

import json

from core.platform_caller import platform_caller

_COLUMNS = {
    "lock_receipt": "tenant_id custody_event_id",
    "lock_typed": "tenant_id season_id revenue_id",
    "water": "tenant_id operation_id record_date farm_id field_id well_id pump_id pivot_id hours_operated water_volume_m3 measurement_method notes",
    "energy": "tenant_id operation_id record_date energy_source kwh diesel_liters hours_operated equipment_id well_id pivot_id notes",
    "equipment": "tenant_id operation_id record_date equipment_id operator_id hours_worked fuel_liters maintenance_cost notes",
    "labor": "tenant_id operation_id record_date worker_id workers_count hours wage_amount notes",
    "input": "tenant_id operation_id record_date input_type inventory_item_id quantity unit estimated_cost notes",
    "operation": "operation_id tenant_id season_id production_unit_id farm_id field_id operation_type operation_date execution_mode contractor_id status notes cost_amount cost_category currency sync_status created_by task_id",
    "reverse": "tenant_id custody_event_id harvest_reversal_ref harvest_reversed_by harvest_reversal_reason field_id season_id",
    "link": "tenant_id field_id season_id revenue_date quantity unit_price amount currency harvest_linked_by custody_event_id harvest_receipt_line harvest_lot_id revenue_id sold_at",
    "custody": "tenant_id field_id season_id revenue_date quantity unit_price amount currency created_by custody_event_id harvest_receipt_line harvest_lot_id revenue_id harvest_supersedes_line",
    "budget": "budget_line_id tenant_id season_id stage category planned_quantity unit planned_unit_cost planned_cost currency source editable notes created_by",
    "revenue": "revenue_id tenant_id season_id production_unit_id field_id revenue_date product_name quantity unit unit_price amount currency source notes created_by harvest_receipt_line distinct_from_receipt_line",
    "declare": "tenant_id revenue_id harvest_receipt_line distinct_from_receipt_line harvest_linked_by",
}


async def record_farm(conn, kind, *args):
    """Issue a named, fixed-shape command. The enclosing transaction still owns rollback."""
    values = dict(zip(_COLUMNS[kind].split(), args, strict=True))
    tenant = values["tenant_id"]
    async with platform_caller(conn, tenant):
        written = await conn.fetchval(
            "SELECT public.field_record_farm_ledger($1::uuid,$2::text,$3::jsonb)",
            tenant,
            kind,
            json.dumps(values, allow_nan=False, default=str),
        )
    if kind in ("lock_receipt", "lock_typed"):
        return json.loads(written) if written is not None else None
    if written is None and kind not in ("budget", "reverse", "custody", "link"):
        raise RuntimeError("farm_ledger_write_unconfirmed")
    return written
