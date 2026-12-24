"""api/harvest_models.py — نماذج ومساعدات تتبّع سلسلة الإمداد (farm-to-market) — v65.

مُستخرَجة من main.py ضمن تفكيك الوحدة الضخمة (B1): نماذج Pydantic + مُطبِّعات الصفوف
(DB→نموذج) + أعمدة SELECT لدفعات الحصاد وسلسلة الحيازة. يستهلكها
routers/harvest_traceability مباشرةً (لا عبر main.py)، فيُقلّل اقتران الراوتر بالوحدة
المركزيّة. لا تبعيّة على main.py.

After the models: sealing a season's weighed lots, booking the sales a person evidences, and
linking the measured yield to the recommendation it answers. They live here, not in modules of
their own, because the platform's module count does not grow.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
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
from core.outcome_reconciler import find_stored_value, reconcile_recommendation_outcome_labels
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api.api_models import OutcomeRecordRequest
from api.decision_sor_mode import get_platform_decision_sor_mode
from api.farm_ledger_amounts import report_income
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.feature_registry import is_enabled
from api.platform_runtime import _emit_domain_event

logger = logging.getLogger(__name__)

# حدود event_details (JSONB حرّ): الحجم مُسلسَلاً (UTF-8) والعمق — يمنعان حمولةً بلا سقف
# تُخزَّن وتُبصَم وتُعاد في كلّ قراءة أثر.
EVENT_DETAILS_MAX_BYTES = 8 * 1024
EVENT_DETAILS_MAX_DEPTH = 4
# أقصى ما تحمله NUMERIC(12,2).
_MAX_KG = 9_999_999_999.99


def _json_depth(value, level: int = 1) -> int:
    """عمق التداخل: dict/list في القمّة = 1، وكلّ حاوية متداخلة +1."""
    if not isinstance(value, (dict, list)):
        return level - 1
    children = value.values() if isinstance(value, dict) else value
    return max([level, *(_json_depth(c, level + 1) for c in children)])


def validate_event_details(details: dict) -> dict:
    """يرفض event_details فوق 8 KB مُسلسَلةً أو أعمق من 4 أو بقيم NaN/Infinity (ليست JSON
    صالحاً لـJSONB)."""
    try:
        raw = json.dumps(details, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as e:
        raise ValueError("event_details: قيمة غير قابلة للتمثيل JSON") from e
    if len(raw.encode("utf-8")) > EVENT_DETAILS_MAX_BYTES:
        raise ValueError(f"event_details أكبر من {EVENT_DETAILS_MAX_BYTES} بايت مُسلسَلةً")
    if _json_depth(details) > EVENT_DETAILS_MAX_DEPTH:
        raise ValueError(f"event_details أعمق من {EVENT_DETAILS_MAX_DEPTH} مستويات")
    return details


class HarvestLotCreateRequest(BaseModel):
    """طلب إنشاء دفعة حصاد — تُربط بحقل (إلزاميّ) وموسم (اختياريّ)."""

    field_id: str = Field(max_length=50)
    season_id: str | None = Field(default=None, max_length=50)
    crop: str | None = Field(default=None, max_length=50)
    harvest_date: str  # ISO date (يُتحقَّق في المسار)
    quantity_kg: float = Field(ge=0)
    moisture_pct: float | None = Field(default=None, ge=0, le=100)
    quality_grade: str | None = Field(default=None, pattern="^(A|B|C|reject)$")
    notes_ar: str | None = Field(default=None, max_length=2000)
    # تجاوز بوّابة PHI (حصاد داخل فترة أمان آخر رشّ): صريح + سبب + صلاحيّة المالك فقط.
    phi_override: bool = False
    phi_override_reason: str | None = Field(default=None, max_length=500)


class HarvestLotSummary(BaseModel):
    harvest_lot_id: str
    field_id: str
    season_id: str | None = None
    crop: str | None = None
    harvest_date: str | None = None
    quantity_kg: float | None = None
    moisture_pct: float | None = None
    quality_grade: str | None = None
    notes_ar: str | None = None
    status: str
    created_at: str | None = None
    # نتيجة بوّابة PHI عند الإنشاء (تجاوز/قيد phi_unknown)؛ تُحفَظ في حدث HARVEST_LOT_CREATED
    # لا في الجدول (لا عمود تفاصيل في harvest_lots) ⇒ None في القراءات اللاحقة.
    phi_check: dict | None = None


class CustodyEventCreateRequest(BaseModel):
    """طلب تسجيل حدث حيازة على دفعة (append-only) — يُحرّك حالة الدفعة تطبيقيّاً."""

    event_type: str = Field(pattern="^(harvest|storage|quality_check|transport|sales)$")
    handler: str | None = Field(default=None, max_length=120)
    handler_role: str | None = Field(
        default=None, pattern="^(farmer|storage|transporter|trader|buyer|inspector|system)$"
    )
    location_name: str | None = Field(default=None, max_length=120)
    quantity_kg: float | None = Field(default=None, ge=0, le=_MAX_KG, allow_inf_nan=False)
    event_details: dict = Field(default_factory=dict)
    occurred_at: str = Field(max_length=64)  # ISO datetime (يُتحقَّق في المسار)

    @field_validator("event_details")
    @classmethod
    def _bounded_details(cls, v: dict) -> dict:
        return validate_event_details(v)


class CustodyEventSummary(BaseModel):
    custody_event_id: int
    harvest_lot_id: str
    event_type: str
    handler: str | None = None
    handler_role: str | None = None
    location_name: str | None = None
    quantity_kg: float | None = None
    event_details: dict = Field(default_factory=dict)
    occurred_at: str | None = None
    recorded_at: str | None = None
    content_hash: str | None = None


def _row_to_harvest_lot(r) -> HarvestLotSummary:
    """صفّ DB → HarvestLotSummary. NUMERIC(Decimal)→float، DATE/TIMESTAMPTZ→ISO نصّ."""

    def _f(key):
        v = r[key]
        return float(v) if v is not None else None

    return HarvestLotSummary(
        harvest_lot_id=r["harvest_lot_id"],
        field_id=r["field_id"],
        season_id=r["season_id"],
        crop=r["crop"],
        harvest_date=r["harvest_date"].isoformat() if r["harvest_date"] else None,
        quantity_kg=_f("quantity_kg"),
        moisture_pct=_f("moisture_pct"),
        quality_grade=r["quality_grade"],
        notes_ar=r["notes_ar"],
        status=r["status"],
        created_at=r["created_at"].isoformat() if r["created_at"] else None,
    )


def _row_to_custody_event(r) -> CustodyEventSummary:
    """صفّ DB → CustodyEventSummary. event_details (JSONB) قد يأتي نصّاً من asyncpg."""
    import json as _json

    details = r["event_details"]
    if isinstance(details, str):
        try:
            details = _json.loads(details)
        except (ValueError, TypeError):
            details = {}
    qty = r["quantity_kg"]
    return CustodyEventSummary(
        custody_event_id=int(r["custody_event_id"]),
        harvest_lot_id=r["harvest_lot_id"],
        event_type=r["event_type"],
        handler=r["handler"],
        handler_role=r["handler_role"],
        location_name=r["location_name"],
        quantity_kg=float(qty) if qty is not None else None,
        event_details=details or {},
        occurred_at=r["occurred_at"].isoformat() if r["occurred_at"] else None,
        recorded_at=r["recorded_at"].isoformat() if r["recorded_at"] else None,
        content_hash=r["content_hash"],
    )


_HARVEST_LOT_SELECT = (
    "harvest_lot_id, field_id, season_id, crop, harvest_date, quantity_kg, "
    "moisture_pct, quality_grade, notes_ar, status, created_at"
)
_CUSTODY_EVENT_SELECT = (
    "custody_event_id, harvest_lot_id, event_type, handler, handler_role, "
    "location_name, quantity_kg, event_details, occurred_at, recorded_at, content_hash"
)

# ── Sealing a harvest and booking its evidenced sales ──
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


# ── Linking the measured yield to the recommendation it answers ──
def harvest_payload(row, actual, digest):
    """Use the first harvest date, never the retry date, for the maturity window."""
    raw = find_stored_value(row["recommendation"], "predicted_yield_t_ha")
    if (
        row["match_count"] != 1
        or not row["issued_at"]
        or not row["harvest_date"]
        or not isinstance(raw, (float, int))
        or isinstance(raw, bool)
        or not 0 <= raw <= 99999.999
        or not math.isfinite(raw)
        or not 0 < actual <= 99999.999
        or not 0 < len(row["rec_id"]) <= 64
    ):
        return None
    labels = reconcile_recommendation_outcome_labels(
        stored=dict(row),
        client_predicted=None,
        client_matured=False,
        actual=float(actual),
        crop=row["crop"],
        field_id=row["field_id"],
        now=row["harvest_date"].isoformat(),
    )
    if not labels["matured_within_lag"]:
        return None
    scope = [str(row["tenant_id"]), row["field_id"], row["season_id"], row["rec_id"], digest]
    key = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
    return dict(
        recommendation_id=row["rec_id"],
        field_id=row["field_id"],
        season_id=row["season_id"],
        outcome="actual_recorded",
        idempotency_key="harvest:" + key,
        metadata={
            **labels,
            "source": "verified_harvest",
            "harvest_digest": digest,
            "farm_id": row["farm_id"],
            "crop": row["crop"],
            "actual_yield_t_ha": float(actual),
        },
    )


async def reconcile_harvest_outcomes(
    conn, *, user, field_id, season_id, crop, actual_yield_t_ha, harvest_digest
):
    """Caller owns the season lock and transaction including lot and financial evidence."""
    from api.routers.recommendations import _record_platform_outcome

    tenant = str(user.tenant_id)
    remote = get_platform_decision_sor_mode().strict_decision_service_required
    owner = "decision-service" if remote else "sahool-platform"
    rows = await conn.fetch(
        """SELECT r.tenant_id,r.field_id,s.season_id,f.farm_id,r.crop,r.rec_id,r.issued_at,
                  r.recommendation, (SELECT count(*) FROM recommendations x
                    WHERE x.tenant_id=r.tenant_id AND x.rec_id=r.rec_id) AS match_count,
                  (SELECT min(harvest_date) FROM harvest_lots l WHERE l.tenant_id=r.tenant_id
                    AND l.field_id=r.field_id AND l.season_id=s.season_id) AS harvest_date
           FROM recommendations r JOIN fields f USING(tenant_id,field_id)
           JOIN seasons s USING(tenant_id,field_id)
           WHERE r.tenant_id=$1::uuid AND r.field_id=$2 AND s.season_id=$3 AND r.crop=$4
             AND r.delivered AND (r.farm_id IS NULL OR r.farm_id=f.farm_id)
             AND r.provenance #>> '{input_snapshot,canonical_agronomic_context,season_id}'=$3
             AND s.harvest_digest=$5 AND (r.issued_at AT TIME ZONE 'UTC')::date >= s.sowing_date
             AND (s.season_end IS NULL OR (r.issued_at AT TIME ZONE 'UTC')::date <= s.season_end)
           ORDER BY r.rec_id FOR SHARE OF r""",
        tenant,
        field_id,
        season_id,
        crop,
        harvest_digest,
    )
    counts = dict(recorded=0, pending=0, replayed=0, ineligible=0, missing_prediction=0)
    for row in rows:
        payload = harvest_payload(row, actual_yield_t_ha, harvest_digest)
        if payload is None:
            counts["ineligible"] += 1
            if find_stored_value(row["recommendation"], "predicted_yield_t_ha") is None:
                counts["missing_prediction"] += 1
            continue
        key = payload["idempotency_key"]
        # The unique key remains in force across writer cutovers.
        created = await conn.fetchval(
            """INSERT INTO harvest_outcome_links
                (tenant_id,field_id,season_id,recommendation_id,harvest_digest,owner,delivery_key,payload)
               VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8::jsonb)
               ON CONFLICT (tenant_id,recommendation_id) DO NOTHING RETURNING TRUE""",
            tenant,
            field_id,
            season_id,
            row["rec_id"],
            harvest_digest,
            owner,
            key,
            json.dumps(payload, allow_nan=False),
        )
        if not created:
            old = await conn.fetchrow(
                """SELECT delivery_key,outcome_id FROM harvest_outcome_links
                   WHERE tenant_id=$1::uuid AND recommendation_id=$2""",
                tenant,
                row["rec_id"],
            )
            if not old or old["delivery_key"] != key:
                raise HTTPException(409, "harvest_outcome_link_conflict")
            counts["replayed" if old["outcome_id"] else "pending"] += 1
        elif remote:
            counts["pending"] += 1
        else:
            req = OutcomeRecordRequest(
                field_id=field_id,
                season_id=season_id,
                farm_id=row["farm_id"],
                crop=crop,
                recommendation_id=row["rec_id"],
                actual_yield_t_ha=float(actual_yield_t_ha),
                predicted_yield_t_ha=payload["metadata"]["predicted_yield_t_ha"],
            )
            result = await _record_platform_outcome(
                conn, req, user, measured_at=row["harvest_date"].isoformat()
            )
            if result.get("season_id") != season_id or not result.get("matured_within_lag"):
                raise HTTPException(409, "harvest_outcome_unverified")
            await conn.execute(
                """UPDATE harvest_outcome_links SET outcome_id=$3, delivered_at=now()
                   WHERE tenant_id=$1::uuid AND delivery_key=$2""",
                tenant,
                key,
                result["outcome_id"],
            )
            counts["replayed" if result.get("replayed") else "recorded"] += 1
    return counts


async def send_verified(job, send):
    payload = job["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    receipt = await send(payload, tenant_id=str(job["tenant_id"]))
    if not isinstance(receipt, dict):
        return None
    oid = receipt.get("outcome_id")
    if (
        receipt.get("authoritative") is True
        and receipt.get("persisted") is True
        and receipt.get("tenant_id") == str(job["tenant_id"])
        and receipt.get("recommendation_id") == job["recommendation_id"]
        and type(oid) is int
        and oid > 0
    ):
        return oid
    return None


async def dispatch_harvest(pool, send):
    """One scoped pool claims in one statement. No open transaction during HTTP."""
    if not get_platform_decision_sor_mode().strict_decision_service_required:
        return 0
    async with pool.acquire() as conn:
        jobs = await conn.fetch(
            """WITH claim AS (
                 SELECT tenant_id,delivery_key FROM harvest_outcome_links
                 WHERE owner='decision-service' AND outcome_id IS NULL AND next_attempt_at<=now()
                 ORDER BY next_attempt_at,tenant_id,delivery_key LIMIT 8 FOR UPDATE SKIP LOCKED)
               UPDATE harvest_outcome_links l SET attempts=attempts+1,
                 next_attempt_at=now()+make_interval(secs=>LEAST(3600,120*power(2,LEAST(attempts,5)))::int)
               FROM claim c WHERE l.tenant_id=c.tenant_id AND l.delivery_key=c.delivery_key
               RETURNING l.tenant_id,l.delivery_key,l.recommendation_id,l.payload,l.attempts"""
        )
    delivered = 0
    for job in jobs:
        try:
            oid = await send_verified(job, send)
        except Exception as exc:
            logger.warning("harvest delivery deferred: %s", type(exc).__name__)
            continue
        if not oid:
            logger.warning("harvest receipt unconfirmed")
            continue
        async with pool.acquire() as conn:
            ack = await conn.fetchval(
                """UPDATE harvest_outcome_links SET outcome_id=$4,delivered_at=now()
                   WHERE tenant_id=$1 AND delivery_key=$2 AND attempts=$3 AND outcome_id IS NULL
                   RETURNING TRUE""",
                job["tenant_id"],
                job["delivery_key"],
                job["attempts"],
                oid,
            )
        delivered += int(bool(ack))
    return delivered


async def dispatch_pending_tenants(pool, send):
    """Use the jobs role for discovery only. No payloads read outside tenant RLS."""
    from core.canonical_schemas import UserRole, UserSchema

    from api.platform_runtime import tenant_connection

    if not get_platform_decision_sor_mode().strict_decision_service_required:
        return 0
    async with pool.acquire() as discovery:
        tenants = await discovery.fetch("""SELECT tenant_id FROM harvest_outcome_links
            WHERE owner='decision-service' AND outcome_id IS NULL AND next_attempt_at<=now()
            GROUP BY tenant_id ORDER BY min(next_attempt_at),tenant_id LIMIT 8""")

    class ScopedPool:
        def __init__(self, tenant):
            self.actor = UserSchema("system-scheduler", str(tenant), UserRole.OWNER, "نظام الجدولة")

        def acquire(self):
            return tenant_connection(self.actor)

    delivered = 0
    for tenant in tenants:
        try:
            delivered += await dispatch_harvest(ScopedPool(tenant["tenant_id"]), send)
        except Exception as exc:
            logger.warning("harvest tenant dispatch deferred: %s", type(exc).__name__)
    return delivered


def register_harvest_dispatch(scheduler, cluster_singleton):
    from api.decision_service_client import record_recommendation_outcome

    def pool_getter():
        from api import main

        return main._JOBS_POOL

    async def sweep():
        pool = pool_getter()
        if pool is not None:
            await dispatch_pending_tenants(pool, record_recommendation_outcome)
        elif get_platform_decision_sor_mode().strict_decision_service_required:
            logger.warning("harvest dispatch requires the jobs pool")

    name = "harvest_outcome_dispatch"
    scheduler.register(name, 30, cluster_singleton(sweep, task_name=name, pool_getter=pool_getter))


async def read_harvest_context(conn, user, field_id, *, with_economics=False):
    """Last sealed harvest, separate from the current crop and active season."""
    from core.authorization import Permission

    from api.farm_scope import allowed_on_server_farm, require_server_farm_scope

    unavailable = {"available": False, "reason": "harvest_unavailable"}
    try:
        async with conn.transaction():
            await require_server_farm_scope(conn, user)
            row = await conn.fetchrow(
                """SELECT s.season_id,f.farm_id,s.actual_yield_kg_ha,s.harvested_area_ha,s.harvest_digest,
                          max(l.harvest_date) AS harvest_date, min(l.crop) AS crop
                   FROM seasons s JOIN fields f USING(tenant_id,field_id)
                   JOIN harvest_lots l USING(tenant_id,field_id,season_id)
                   WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.harvest_digest IS NOT NULL
                   GROUP BY s.season_id,f.farm_id,s.actual_yield_kg_ha,s.harvested_area_ha,s.harvest_digest
                   ORDER BY max(l.harvest_date) DESC, s.season_id LIMIT 1""",
                str(user.tenant_id),
                field_id,
            )
        if (
            not row
            or not row["farm_id"]
            or not allowed_on_server_farm(user, Permission.FIELD_VIEW, row["farm_id"])
        ):
            return unavailable, unavailable
        measure = {
            "available": True,
            "source": "verified_harvest",
            "harvest_digest": row["harvest_digest"],
            "season_id": row["season_id"],
            "crop": row["crop"],
            "harvest_date": row["harvest_date"].isoformat(),
            "actual_yield_kg_ha": float(row["actual_yield_kg_ha"]),
            "harvested_area_ha": float(row["harvested_area_ha"]),
        }
    except Exception as exc:
        logger.warning("harvest history unavailable: %s", type(exc).__name__)
        return unavailable, unavailable
    if with_economics and allowed_on_server_farm(user, Permission.ANALYTICS_VIEW, row["farm_id"]):
        try:
            async with conn.transaction():
                return measure, await read_harvest_economics(
                    conn,
                    user=user,
                    tenant_id=str(user.tenant_id),
                    field_id=field_id,
                    season_id=row["season_id"],
                )
        except Exception as exc:
            logger.warning("harvest economics unavailable: %s", type(exc).__name__)
    return measure, unavailable
