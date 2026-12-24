"""Reviewed whole-harvest reconciliation. One field, one crop, one weighed lot set.

Custody supplies kilograms. A finance actor supplies an actual receipt price, never a listing
price. Replaying a receipt cannot create a sale or return stock. No automatic relabelling.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated

from core import farm_operations_ledger as ledger
from core.authorization import Permission, has_permission
from core.engines.harvest_traceability import (
    HASH_VERIFIED,
    custody_event_refusal,
    verify_event_hash,
)
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.farm_ledger_amounts import report_income
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.feature_registry import is_enabled
from api.platform_runtime import _emit_domain_event

_FLAG = "FEATURE_FARM_OPERATIONS_LEDGER"
_REF = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S+$")]
_PERMISSIONS = (
    Permission.FIELD_EDIT,
    Permission.FINANCE_MANAGE,
    Permission.RECOMMENDATION_REQUEST,
    Permission.ANALYTICS_VIEW,
)


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    custody_event_id: int = Field(strict=True, gt=0, le=2**63 - 1)
    receipt_line: _REF
    unit_price: Decimal = Field(gt=0, max_digits=14, decimal_places=6, allow_inf_nan=False)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class Reversal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    custody_event_id: int = Field(strict=True, gt=0, le=2**63 - 1)
    receipt_line: _REF
    reason: str = Field(min_length=1, max_length=500)


class HarvestReconciliationRequest(BaseModel):
    """The reviewed unique area is counted once for the complete, final set of lots."""

    model_config = ConfigDict(extra="forbid")
    harvested_area_ha: Decimal = Field(gt=0, max_digits=14, decimal_places=6, allow_inf_nan=False)
    lot_ids: list[Annotated[str, Field(min_length=1, max_length=50)]] = Field(
        min_length=1, max_length=1000
    )
    sales: list[Receipt] = Field(default_factory=list, max_length=1000)
    reversals: list[Reversal] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def unique_keys(self):
        actions = [*self.sales, *self.reversals]
        if len(set(self.lot_ids)) != len(self.lot_ids):
            raise ValueError("duplicate_harvest_lot")
        if len({a.custody_event_id for a in actions}) != len(actions) or len(
            {a.receipt_line for a in actions}
        ) != len(actions):
            raise ValueError("duplicate_sale_or_receipt")
        return self


def _check(ok, reason):
    if not ok:
        raise HTTPException(409, reason)


def measure_harvest(season, lots, events, req):
    """Rebuild the proof from stored facts. A sale never changes the yield digest."""
    crops = season["crops"]
    if isinstance(crops, str):
        crops = json.loads(crops)
    _check(
        isinstance(crops, list)
        and len(crops) == 1
        and isinstance(crops[0], str)
        and crops[0].strip(),
        "single_crop_required",
    )
    crop = crops[0]
    _check(
        season["status"] in ("active", "closed") and season["sowing_date"], "dated_season_required"
    )
    area = Decimal(str(season["area_ha"] or 0))
    _check(area.is_finite() and req.harvested_area_ha <= area, "harvest_area_exceeds_field")
    _check(
        sorted(req.lot_ids) == sorted(x["harvest_lot_id"] for x in lots), "harvest_lot_set_changed"
    )
    by_lot = defaultdict(list)
    for row in events:
        event = dict(row)
        if isinstance(event["event_details"], str):
            event["event_details"] = json.loads(event["event_details"])
        _check(verify_event_hash(event) == HASH_VERIFIED, "custody_hash_not_verified")
        by_lot[event["harvest_lot_id"]].append(event)
    weighted = []
    quantity = Decimal(0)
    outgoing = Decimal(0)
    sales = {}
    for lot in sorted(lots, key=lambda x: x["harvest_lot_id"]):
        lot_id = lot["harvest_lot_id"]
        kg = lot["quantity_kg"]
        _check(lot["crop"] == crop and kg.is_finite() and kg > 0, "lot_crop_or_mass_mismatch")
        _check(
            season["sowing_date"] <= lot["harvest_date"] <= datetime.now(UTC).date()
            and (not season.get("season_end") or lot["harvest_date"] <= season["season_end"]),
            "lot_date_outside_harvest_window",
        )
        chain = by_lot[lot_id]
        _check(
            chain and chain[0]["event_type"] == "harvest" and chain[0]["quantity_kg"] == kg,
            "matching_weighed_harvest_required",
        )
        sold = Decimal(0)
        last = None
        for i, event in enumerate(chain):
            invalid = custody_event_refusal(
                event_type=event["event_type"],
                occurred_at=event["occurred_at"],
                quantity_kg=event["quantity_kg"],
                lot_quantity_kg=kg,
                harvest_date=lot["harvest_date"],
                last_occurred_at=last,
                outgoing_kg_so_far=sold,
            )
            _check(
                not invalid and event["quantity_kg"] is not None and event["quantity_kg"] > 0,
                "invalid_custody_mass_or_time",
            )
            if i:
                _check(event["event_type"] == "sales", "duplicate_weighing")
                sold += event["quantity_kg"]
                sales[event["custody_event_id"]] = event
            last = event["occurred_at"]
        quantity += kg
        outgoing += sold
        weighted.append(
            [lot_id, lot["harvest_date"].isoformat(), str(kg), chain[0]["content_hash"]]
        )
    for action in [*req.sales, *req.reversals]:
        _check(action.custody_event_id in sales, "sale_outside_verified_harvest")
    proof = [
        season["field_id"],
        season["season_id"],
        crop,
        str(req.harvested_area_ha.normalize()),
        weighted,
    ]
    digest = hashlib.sha256(json.dumps(proof, separators=(",", ":")).encode()).hexdigest()
    kg_ha = (quantity / req.harvested_area_ha).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    tonnes = (quantity / req.harvested_area_ha / 1000).quantize(
        Decimal("0.001"), rounding=ROUND_HALF_UP
    )
    _check(Decimal(0) < tonnes < Decimal("100000"), "yield_out_of_outcome_range")
    _check(season["harvest_digest"] in (None, digest), "harvest_seal_conflict")
    _check(
        season["actual_yield_kg_ha"] is None or Decimal(str(season["actual_yield_kg_ha"])) == kg_ha,
        "season_yield_conflict",
    )
    return dict(
        crop=crop,
        quantity_kg=quantity,
        sold_quantity_kg=outgoing,
        actual_yield_kg_ha=kg_ha,
        actual_yield_t_ha=tonnes,
        harvest_digest=digest,
        sales=sales,
    )


async def _book_sales(conn, scope, user_id, sales, req):
    from api.routers.farm_operations_ledger import _write_harvest_receipt

    tenant_id, field_id, season_id = scope
    posted = []
    reversed_ids = []
    for action in sorted([*req.sales, *req.reversals], key=lambda x: x.receipt_line):
        eid = action.custody_event_id
        existing = await conn.fetchrow(
            """SELECT revenue_id, field_id, season_id, quantity, unit_price, currency,
                      harvest_receipt_line, harvest_reversal_ref, harvest_reversal_reason
                 FROM farm_revenue_records WHERE tenant_id=$1::uuid AND custody_event_id=$2 FOR UPDATE""",
            tenant_id,
            eid,
        )
        if existing:
            _check(
                (existing["field_id"], existing["season_id"]) == (field_id, season_id),
                "sale_scope_conflict",
            )
        if isinstance(action, Reversal):
            _check(existing, "unknown_sale_posting")
            if existing["harvest_reversal_ref"]:
                _check(
                    (existing["harvest_reversal_ref"], existing["harvest_reversal_reason"])
                    == (action.receipt_line, action.reason),
                    "sale_already_reversed",
                )
                continue
            _check(
                action.receipt_line != existing["harvest_receipt_line"],
                "distinct_reversal_receipt_required",
            )
            updated = await _write_harvest_receipt(conn, scope, user_id, action, sales[eid], None)
            _check(updated, "sale_reversal_conflict")
            reversed_ids.append(eid)
            continue
        row = sales[eid]
        qty = row["quantity_kg"]
        if existing:
            _check(
                not existing["harvest_reversal_ref"]
                and existing["harvest_receipt_line"] == action.receipt_line
                and existing["currency"] == action.currency
                and existing["quantity"] == float(qty)
                and existing["unit_price"] == float(action.unit_price),
                "sale_posting_conflict",
            )
            continue
        amount = qty * action.unit_price
        # The existing ledger is float8. Never round a non-representable receipt silently.
        _check(Decimal(str(float(amount))) == amount, "sale_amount_precision_loss")
        duplicate = await conn.fetchval(
            """SELECT 1 FROM farm_revenue_records
                 WHERE tenant_id=$1::uuid AND season_id=$2 AND custody_event_id IS NULL
                   AND upper(trim(currency))=$3 AND amount::numeric=$4::float8::numeric LIMIT 1""",
            tenant_id,
            season_id,
            action.currency,
            float(amount),
        )
        _check(not duplicate, "possible_manual_revenue_requires_review")
        inserted = await _write_harvest_receipt(conn, scope, user_id, action, row, amount)
        _check(inserted, "sale_or_receipt_already_posted")
        posted.append(eid)
    return posted, reversed_ids


async def read_harvest_economics(conn, *, tenant_id, field_id, season_id, user=None):
    """Caller checks farm + analytics permissions. Never present an incomplete margin as final."""
    if not is_enabled(_FLAG, os.getenv(_FLAG)):
        return {"available": False, "reason": "farm_operations_ledger_disabled"}
    if user is None or str(user.tenant_id) != str(tenant_id):
        return {"available": False, "reason": "harvest_farm_not_authorized"}
    counts = await conn.fetchrow(
        """SELECT count(e.custody_event_id) AS sales,
                  count(e.custody_event_id) FILTER (WHERE r.revenue_id IS NULL) AS pending,
                  count(r.harvest_reversal_ref) AS reversed
             FROM seasons s LEFT JOIN harvest_lots l
               ON l.tenant_id=s.tenant_id AND l.season_id=s.season_id AND l.field_id=s.field_id
             LEFT JOIN custody_chain_events e
               ON e.tenant_id=l.tenant_id AND e.harvest_lot_id=l.harvest_lot_id AND e.event_type='sales'
             LEFT JOIN farm_revenue_records r
               ON r.tenant_id=e.tenant_id AND r.custody_event_id=e.custody_event_id
              AND r.season_id=s.season_id AND r.field_id=s.field_id
            WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.season_id=$3
              AND s.harvest_digest IS NOT NULL GROUP BY s.season_id""",
        tenant_id,
        field_id,
        season_id,
    )
    if not counts:
        return {"available": False, "reason": "harvest_not_reconciled"}
    status = {"season_id": season_id, "scope": "recorded_season_to_date", **dict(counts)}
    try:
        income = await report_income(conn, user, season_id, field_id=field_id)
        currency = income.currency
    except ledger.MixedCurrencyError as exc:
        return {
            **status,
            "available": False,
            "reason": "mixed_currency",
            "currencies": exc.currencies,
        }
    result = {**status, "currency": currency, "source": income.source}
    if income.reason or counts["pending"]:
        return {
            **result,
            "available": False,
            "reason": income.reason or "unpriced_custody",
            "gross_margin": None,
        }
    _, actuals = await ledger.fetch_budget_and_actual(conn, tenant_id, season_id, currency)
    unpriced = await ledger.fetch_unpriced_work(conn, tenant_id, season_id, currency)
    profit = income.with_costs(actuals, unpriced).profitability(season_id, actuals)
    result["revenue"] = income.amount
    if not profit:
        return {**result, "available": False, "reason": "incomplete_costs", "gross_margin": None}
    return {
        **result,
        "available": True,
        "total_cost": profit.total_cost,
        "gross_margin": profit.gross_margin,
    }


async def reconcile_harvest(conn, *, user, field_id, season_id, req):
    """Owns no remote calls. A failure rolls back the reviewed season, receipts and outcomes."""
    if not all(has_permission(user, p) for p in _PERMISSIONS):
        raise HTTPException(403, "harvest_reconciliation_forbidden")
    if (req.sales or req.reversals) and not is_enabled(_FLAG, os.getenv(_FLAG)):
        raise HTTPException(404, "farm_operations_ledger_disabled")
    tenant_id, user_id = str(user.tenant_id), str(user.user_id)
    scope = (tenant_id, field_id, season_id)
    async with conn.transaction():
        await require_server_farm_scope(conn, user)
        season = await conn.fetchrow(
            """SELECT s.season_id,s.field_id,s.crops,s.sowing_date,s.season_end,s.status,s.actual_yield_kg_ha,
                      s.harvest_digest,s.harvest_reconciled_by,f.area_ha,f.farm_id
                 FROM seasons s JOIN fields f ON s.tenant_id=f.tenant_id AND s.field_id=f.field_id
                WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.season_id=$3
                FOR UPDATE OF s FOR SHARE OF f""",
            *scope,
        )
        if not season:
            raise HTTPException(404, "field_season_not_found")
        if not season["farm_id"] or not all(
            allowed_on_server_farm(user, p, season["farm_id"]) for p in _PERMISSIONS
        ):
            raise HTTPException(403, "harvest_farm_not_authorized")
        lots = await conn.fetch(
            """SELECT harvest_lot_id,crop,harvest_date,quantity_kg FROM harvest_lots
               WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
               ORDER BY harvest_lot_id LIMIT 1001 FOR UPDATE""",
            *scope,
        )
        events = await conn.fetch(
            """SELECT * FROM custody_chain_events WHERE tenant_id=$1::uuid
                 AND harvest_lot_id=ANY($2::text[]) AND event_type IN ('harvest','sales')
                 ORDER BY harvest_lot_id, occurred_at, custody_event_id""",
            tenant_id,
            [lot["harvest_lot_id"] for lot in lots],
        )
        result = measure_harvest(season, lots, events, req)
        digest = result["harvest_digest"]
        if not season["harvest_digest"]:
            rv = await conn.fetchval(
                """UPDATE seasons SET actual_yield_kg_ha=$4,harvest_digest=$5,
                      harvested_area_ha=$6,harvest_reconciled_by=$7,harvest_reconciled_at=now()
                    WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3 RETURNING row_version""",
                *scope,
                float(result["actual_yield_kg_ha"]),
                digest,
                req.harvested_area_ha,
                user_id,
            )
            await _emit_domain_event(
                conn,
                user,
                "SEASON_UPDATED",
                "season",
                season_id,
                {
                    "field_id": field_id,
                    "row_version": rv,
                    "changed_fields": ["actual_yield_kg_ha", "harvest_digest"],
                    "harvest_digest": digest,
                    "action": "harvest_reconciled",
                },
                critical=True,
            )
        posted, reversed_ids = await _book_sales(conn, scope, user_id, result.pop("sales"), req)
        economics = await read_harvest_economics(
            conn, user=user, tenant_id=tenant_id, field_id=field_id, season_id=season_id
        )
        from api.harvest_outcomes import reconcile_harvest_outcomes

        outcomes = await reconcile_harvest_outcomes(
            conn,
            user=user,
            field_id=field_id,
            season_id=season_id,
            crop=result["crop"],
            actual_yield_t_ha=result["actual_yield_t_ha"],
            harvest_digest=digest,
        )
        return {
            **result,
            "field_id": field_id,
            "season_id": season_id,
            "harvested_area_ha": req.harvested_area_ha,
            "outcomes": outcomes,
            "economics": economics,
            "harvest_reconciled_by": season["harvest_reconciled_by"] or user_id,
            "posted_sales": posted,
            "reversed_sales": reversed_ids,
            "replayed": bool(season["harvest_digest"]) and not (posted or reversed_ids),
        }
