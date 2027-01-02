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
from statistics import median
from typing import Annotated, Any, Literal
from uuid import UUID

from core import farm_operations_ledger as ledger
from core.authorization import Permission, farm_restriction, has_permission
from core.engines.harvest_traceability import (
    HASH_VERIFIED,
    _earliest_after_harvest,
    custody_event_refusal,
    parse_occurred_at,
    verify_event_hash,
)
from core.outcome_reconciler import find_stored_value, reconcile_recommendation_outcome_labels
from fastapi import HTTPException
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from api.api_models import OutcomeRecordRequest
from api.decision_sor_mode import get_platform_decision_sor_mode
from api.farm_ledger_amounts import report_income
from api.farm_scope import (
    allowed_on_server_farm,
    allowed_on_stored_farm,
    enforcement_requested,
    require_server_farm_scope,
)
from api.feature_registry import is_enabled
from api.idempotency import short_lock_waits, take_lock
from api.platform_runtime import _emit_domain_event
from api.recommendations_hub import recommendation_issued_at
from shared.owner_calls import owner_db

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


_TraceId = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[\w.:\-/]+$")]
_Mass = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2, allow_inf_nan=False)]


class ScaleTicket(BaseModel):
    """A reported ticket. Validating it does not authenticate a scale or its calibration."""

    model_config = ConfigDict(extra="forbid")
    scale_id: _TraceId
    ticket_id: _TraceId
    calibration_ref: _TraceId
    calibrated_at: AwareDatetime
    calibration_valid_until: AwareDatetime
    net_kg: _Mass
    source: Literal["manual_transcription", "scale_export"]
    evidence_ref: _TraceId

    def check_reading(self, at, quantity):
        if not self.calibrated_at <= at < self.calibration_valid_until:
            raise ValueError("outside_scale_calibration")
        if quantity is None or self.net_kg != Decimal(str(quantity)):
            raise ValueError("scale_net_mass_mismatch")


class ManufacturingBatch(BaseModel):
    """One harvest lot consumed in one recorded production batch."""

    model_config = ConfigDict(extra="forbid")
    batch_id: _TraceId
    supply_id: UUID
    factory_id: _TraceId
    input_kg: _Mass
    output_batch_id: _TraceId
    product: _TraceId
    output_kg: _Mass
    waste_kg: Decimal = Field(ge=0, max_digits=12, decimal_places=2, allow_inf_nan=False)
    evidence_ref: _TraceId

    @model_validator(mode="after")
    def balance(self):
        if self.output_kg + self.waste_kg != self.input_kg:
            raise ValueError("manufacturing_mass_imbalance")
        if self.batch_id.casefold() == self.output_batch_id.casefold():
            raise ValueError("distinct_output_batch_required")
        return self


async def check_manufacturing_supply(conn, user, lot_id, details, occurred_at):
    """Under the lot lock, verify membership-backed supply and immutable farm snapshot."""
    row = await conn.fetchrow(
        """SELECT f.farm_id FROM harvest_lots l JOIN fields f USING(tenant_id,field_id)
           JOIN seasons s USING(tenant_id,field_id,season_id)
           JOIN farm_commercial_records r ON r.tenant_id=f.tenant_id AND r.farm_id=f.farm_id
           WHERE l.tenant_id=$1::uuid AND l.harvest_lot_id=$2
             AND s.harvest_digest IS NOT NULL AND s.harvest_farm_id=f.farm_id
             AND r.kind='supply' AND r.record_id=$3::uuid
             AND r.payload->>'factory_id'=$4 AND r.payload->>'crop'=l.crop
             AND l.harvest_date BETWEEN r.valid_from AND r.valid_until
             AND ($5::timestamptz AT TIME ZONE 'UTC')::date BETWEEN r.valid_from AND r.valid_until
             AND $5::timestamptz <= statement_timestamp()""",
        str(user.tenant_id),
        lot_id,
        details["supply_id"],
        details["factory_id"],
        occurred_at,
    )
    if not row:
        raise HTTPException(409, "manufacturing_requires_sealed_supply_lot")
    if not allowed_on_server_farm(user, Permission.INVENTORY_MANAGE, row["farm_id"]):
        raise HTTPException(403, "manufacturing_not_authorized")
    if details["output_batch_id"].casefold() == lot_id.casefold():
        raise HTTPException(422, "distinct_output_batch_required")


async def create_branded_listing(conn, params, lot_id, entitlement_id):
    """Resolve the identity from a lot-specific owner grant. No caller-supplied label."""
    row = await conn.fetchrow(
        """INSERT INTO market_sales_listings
           (tenant_id,batch_id,crop_type,quantity_kg,price_per_kg_usd,quality_grade,
            certifications,available_from,available_until,pickup_location,notes,status,
            harvest_lot_id,brand_entitlement_id,brand_id,brand_name,brand_owner,brand_owner_id)
           SELECT r.tenant_id,$2::uuid,$3::text,$4::numeric,$5::numeric,$6::text,$7::text[],COALESCE($8::date,CURRENT_DATE),
                  COALESCE($9::date,r.valid_until),$10::text,$11::text,'active',$12::text,r.record_id,
                  r.payload->>'brand_id',r.payload->>'brand_name',
                  r.payload->>'brand_owner',r.payload->>'brand_owner_id'
           FROM farm_commercial_records r JOIN harvest_lots l
             ON l.tenant_id=r.tenant_id AND l.harvest_lot_id=r.payload->>'harvest_lot_id'
           JOIN fields f ON f.field_id=l.field_id AND f.tenant_id=l.tenant_id
           JOIN seasons s ON s.tenant_id=l.tenant_id AND s.field_id=l.field_id AND s.season_id=l.season_id
           WHERE r.tenant_id=$1::uuid AND r.record_id=$13::uuid AND r.kind='brand_entitlement'
             AND s.harvest_digest IS NOT NULL AND s.harvest_farm_id=f.farm_id AND f.farm_id=r.farm_id
             AND l.harvest_lot_id=$12::text AND l.crop=$3::text AND l.crop=r.payload->>'crop'
             AND CURRENT_DATE BETWEEN r.valid_from AND r.valid_until
             AND COALESCE($8::date,CURRENT_DATE) BETWEEN r.valid_from AND COALESCE($9::date,r.valid_until)
             AND COALESCE($9::date,r.valid_until) BETWEEN CURRENT_DATE AND r.valid_until
           RETURNING listing_id,brand_id,brand_name,brand_owner,brand_owner_id,brand_entitlement_id,available_until""",
        *params,
        lot_id,
        entitlement_id,
    )
    if not row:
        raise HTTPException(409, "brand_entitlement_not_valid_for_lot")
    return {**{k: str(v) for k, v in row.items()}, "status": "active"}


class CustodyEventCreateRequest(BaseModel):
    """طلب تسجيل حدث حيازة على دفعة (append-only) — يُحرّك حالة الدفعة تطبيقيّاً."""

    model_config = ConfigDict(extra="forbid")
    event_type: str = Field(
        pattern="^(harvest|storage|quality_check|transport|sales|manufacturing)$"
    )
    handler: str | None = Field(default=None, max_length=120)
    handler_role: str | None = Field(
        default=None, pattern="^(farmer|storage|transporter|trader|buyer|inspector|system)$"
    )
    location_name: str | None = Field(default=None, max_length=120)
    quantity_kg: float | None = Field(
        default=None, strict=True, ge=0, le=_MAX_KG, allow_inf_nan=False
    )
    event_details: dict = Field(default_factory=dict)
    occurred_at: str = Field(max_length=64)  # ISO datetime (يُتحقَّق في المسار)

    @field_validator("event_details")
    @classmethod
    def _bounded_details(cls, v: dict) -> dict:
        return validate_event_details(v)

    @model_validator(mode="after")
    def checked_evidence(self):
        if "scale_ticket" in self.event_details:
            if self.event_type != "harvest":
                raise ValueError("scale_ticket_requires_harvest")
            ticket = ScaleTicket.model_validate(self.event_details["scale_ticket"])
            ticket.check_reading(parse_occurred_at(self.occurred_at), self.quantity_kg)
            self.event_details = {
                **self.event_details,
                "scale_ticket": ticket.model_dump(mode="json"),
            }
        elif self.event_type == "manufacturing":
            batch = ManufacturingBatch.model_validate(self.event_details)
            if self.quantity_kg is None or batch.input_kg != Decimal(str(self.quantity_kg)):
                raise ValueError("manufacturing_input_mismatch")
            self.event_details = batch.model_dump(mode="json")
        validate_event_details(self.event_details)
        return self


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
    replaces_receipt_line: _REF | None = None
    manual_revenue_id: _REF | None = None

    @model_validator(mode="after")
    def distinct_evidence(self):
        if self.replaces_receipt_line and (
            self.replaces_receipt_line == self.receipt_line or self.manual_revenue_id
        ):
            raise ValueError("replacement_requires_distinct_receipt")
        return self

    def posting_args(self, scope, user_id, sale, amount):
        tenant_id, field_id, season_id = scope
        return (
            tenant_id,
            field_id,
            season_id,
            sale["occurred_at"].astimezone(UTC).date(),
            float(sale["quantity_kg"]),
            float(self.unit_price),
            float(amount),
            self.currency,
            user_id,
            self.custody_event_id,
            self.receipt_line,
            sale["harvest_lot_id"],
        )


class Reversal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    custody_event_id: int = Field(strict=True, gt=0, le=2**63 - 1)
    receipt_line: _REF
    reason: str = Field(min_length=1, max_length=500)
    posted_receipt_line: _REF | None = None


class OwnReceipt(BaseModel):
    """Typed income declared to be another sale than the one whose receipt it names."""

    model_config = ConfigDict(extra="forbid")
    revenue_id: _REF
    receipt_line: _REF
    distinct_from_receipt_line: _REF

    @model_validator(mode="after")
    def another_receipt(self):
        if self.receipt_line == self.distinct_from_receipt_line:
            raise ValueError("distinct_receipt_requires_new_reference")
        return self


class HarvestReconciliationRequest(BaseModel):
    """The reviewed unique area is counted once for the complete, final set of lots."""

    model_config = ConfigDict(extra="forbid")
    harvested_area_ha: Decimal = Field(gt=0, max_digits=14, decimal_places=6, allow_inf_nan=False)
    lot_ids: list[Annotated[str, Field(min_length=1, max_length=50)]] = Field(
        min_length=1, max_length=1000
    )
    adoption_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    require_scale_tickets: bool = Field(default=False, strict=True)
    sales: list[Receipt] = Field(default_factory=list, max_length=1000)
    reversals: list[Reversal] = Field(default_factory=list, max_length=1000)
    typed_income: list[OwnReceipt] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def unique_keys(self):
        actions = [*self.sales, *self.reversals]
        if len(set(self.lot_ids)) != len(self.lot_ids):
            raise ValueError("duplicate_harvest_lot")
        lines = [a.receipt_line for a in [*actions, *self.typed_income]]
        if (
            len({a.custody_event_id for a in actions}) != len(actions)
            or len(set(lines)) != len(lines)
            or len({i.revenue_id for i in self.typed_income}) != len(self.typed_income)
        ):
            raise ValueError("duplicate_sale_or_receipt")
        return self


def _check(ok, reason):
    if not ok:
        raise HTTPException(409, reason)


def _verified_events(events):
    by_lot = defaultdict(list)
    for row in events:
        event = dict(row)
        if isinstance(event["event_details"], str):
            event["event_details"] = json.loads(event["event_details"])
        _check(verify_event_hash(event) == HASH_VERIFIED, "custody_hash_not_verified")
        by_lot[event["harvest_lot_id"]].append(event)
    return by_lot


def _weighing_provenance(event):
    details = event["event_details"]
    if "scale_ticket" not in details:
        return {"source": "manual", "device_verified": False}
    try:
        ticket = ScaleTicket.model_validate(details["scale_ticket"])
        ticket.check_reading(parse_occurred_at(event["occurred_at"]), event["quantity_kg"])
    except ValueError as exc:
        raise HTTPException(409, "invalid_scale_ticket") from exc
    return {
        "source": "reported_scale_ticket",
        "ticket": ticket.model_dump(mode="json"),
        "device_verified": False,
    }


def _validate_chain(lot, chain):
    kg = lot["quantity_kg"]
    sales = {}
    _check(
        chain and chain[0]["event_type"] == "harvest" and chain[0]["quantity_kg"] == kg,
        "matching_weighed_harvest_required",
    )
    # A local calendar day may already have started east of UTC. The scale reading
    # itself is still an instant and cannot come from the future.
    now = datetime.now(UTC)
    _check(parse_occurred_at(chain[0]["occurred_at"]) <= now, "future_weighing")
    outgoing = Decimal(0)
    last = None
    for i, event in enumerate(chain):
        invalid = custody_event_refusal(
            event_type=event["event_type"],
            occurred_at=event["occurred_at"],
            quantity_kg=event["quantity_kg"],
            lot_quantity_kg=kg,
            harvest_date=lot["harvest_date"],
            last_occurred_at=last,
            outgoing_kg_so_far=outgoing,
            now=now,
        )
        _check(
            not invalid and event["quantity_kg"] is not None and event["quantity_kg"] > 0,
            "invalid_custody_mass_or_time",
        )
        if i:
            outgoing += event["quantity_kg"]
            if event["event_type"] == "manufacturing":
                try:
                    batch = ManufacturingBatch.model_validate(event["event_details"])
                except ValidationError as exc:
                    raise HTTPException(409, "invalid_manufacturing_evidence") from exc
                _check(batch.input_kg == event["quantity_kg"], "manufacturing_input_mismatch")
            else:
                _check(event["event_type"] == "sales", "duplicate_weighing")
                sales[event["custody_event_id"]] = event
        last = event["occurred_at"]
    return outgoing, sales


def _single_crop(season):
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
    return crops[0]


def measure_harvest(season, lots, events, req):
    """Rebuild the proof from stored facts. A sale never changes the yield digest."""
    crop = _single_crop(season)
    _check(
        season["status"] in ("active", "closed") and season["sowing_date"], "dated_season_required"
    )
    area = Decimal(str(season["area_ha"] or 0))
    _check(area.is_finite() and req.harvested_area_ha <= area, "harvest_area_exceeds_field")
    _check(
        sorted(req.lot_ids) == sorted(x["harvest_lot_id"] for x in lots), "harvest_lot_set_changed"
    )
    by_lot = _verified_events(events)
    weighted = []
    provenance, tickets = {}, set()
    quantity = Decimal(0)
    outgoing = Decimal(0)
    sales = {}
    for lot in sorted(lots, key=lambda x: x["harvest_lot_id"]):
        lot_id = lot["harvest_lot_id"]
        kg = lot["quantity_kg"]
        _check(lot["crop"] == crop and kg.is_finite() and kg > 0, "lot_crop_or_mass_mismatch")
        _check(
            season["sowing_date"] <= lot["harvest_date"]
            and _earliest_after_harvest(lot["harvest_date"]) <= datetime.now(UTC)
            and (not season.get("season_end") or lot["harvest_date"] <= season["season_end"]),
            "lot_date_outside_harvest_window",
        )
        chain = by_lot[lot_id]
        consumed, current_sales = _validate_chain(lot, chain)
        proof = provenance[lot_id] = _weighing_provenance(chain[0])
        if "ticket" in proof:
            ticket_id = proof["ticket"]["ticket_id"].casefold()
            _check(ticket_id not in tickets, "duplicate_scale_ticket")
            tickets.add(ticket_id)
        else:
            _check(not req.require_scale_tickets, "scale_ticket_required")
        sales.update(current_sales)
        quantity += kg
        outgoing += consumed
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
    sold = sum((sale["quantity_kg"] for sale in sales.values()), Decimal(0))
    return dict(
        crop=crop,
        quantity_kg=quantity,
        sold_quantity_kg=sold,
        manufacturing_input_kg=outgoing - sold,
        weighing_provenance=provenance,
        actual_yield_kg_ha=kg_ha,
        actual_yield_t_ha=tonnes,
        harvest_digest=digest,
        sales=sales,
    )


# One leaf per sale. Reversed rows remain auditable after a replacement.
_CURRENT_RECEIPT = """NOT EXISTS (
    SELECT 1 FROM farm_revenue_records newer WHERE newer.tenant_id=r.tenant_id
       AND newer.harvest_supersedes_line=r.harvest_receipt_line
)"""


async def _book_sales(conn, scope, user_id, sales, req):
    from api.routers.farm_operations_ledger import _write_harvest_receipt

    tenant_id, field_id, season_id = scope
    posted = []
    reversed_ids = []
    for action in sorted([*req.sales, *req.reversals], key=lambda x: x.receipt_line):
        eid = action.custody_event_id
        existing = await ledger.record_farm(conn, "lock_receipt", tenant_id, eid)
        if existing:
            _check(
                (existing["field_id"], existing["season_id"]) == (field_id, season_id),
                "sale_scope_conflict",
            )
        if isinstance(action, Reversal):
            _check(existing, "unknown_sale_posting")
            # An old draft must never reverse the replacement. Older clients
            # without a target reference can reverse only an original posting.
            if existing.get("harvest_supersedes_line") or action.posted_receipt_line:
                _check(
                    action.posted_receipt_line == existing["harvest_receipt_line"],
                    "reversal_target_changed",
                )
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
        if existing and not existing["harvest_reversal_ref"]:
            _check(
                existing["harvest_receipt_line"] == action.receipt_line
                and existing.get("harvest_supersedes_line") == action.replaces_receipt_line
                and (existing["revenue_id"] if existing.get("harvest_linked_by") else None)
                == action.manual_revenue_id
                and existing["currency"] == action.currency
                and existing["quantity"] == float(qty)
                and existing["unit_price"] == float(action.unit_price),
                "sale_posting_conflict",
            )
            continue
        _check(
            action.replaces_receipt_line
            == (existing["harvest_receipt_line"] if existing else None),
            "sale_posting_conflict",
        )
        amount = qty * action.unit_price
        # The existing ledger is float8. Never round a non-representable receipt silently.
        _check(Decimal(str(float(amount))) == amount, "sale_amount_precision_loss")
        duplicate = await conn.fetchval(
            f"""SELECT 1 FROM farm_revenue_records manual
                 WHERE manual.tenant_id=$1::uuid AND manual.season_id=$2 AND manual.custody_event_id IS NULL
                   AND {ledger.currency_sql("manual.currency")}=$3 AND manual.amount::numeric=$4::float8::numeric
                   AND manual.revenue_id IS DISTINCT FROM $5::text
                   AND NOT EXISTS (
                     SELECT 1 FROM farm_revenue_records prior
                     WHERE prior.tenant_id=manual.tenant_id AND prior.custody_event_id=$6
                       AND prior.harvest_receipt_line=manual.distinct_from_receipt_line
                   ) LIMIT 1""",
            tenant_id,
            season_id,
            action.currency,
            float(amount),
            action.manual_revenue_id,
            eid,
        )
        _check(not duplicate, "possible_manual_revenue_requires_review")
        inserted = await _write_harvest_receipt(conn, scope, user_id, action, row, amount)
        _check(inserted, "sale_or_receipt_already_posted")
        posted.append(eid)
    return posted, reversed_ids


async def _declare_typed_income(conn, scope, user_id, req):
    """Give typed rows their own receipts. The amount, date and author stay as they were typed."""
    tenant_id, _, season_id = scope
    declared = []
    for item in sorted(req.typed_income, key=lambda x: x.receipt_line):
        row = await ledger.record_farm(conn, "lock_typed", tenant_id, season_id, item.revenue_id)
        _check(row, "typed_income_not_found")
        evidence = (item.receipt_line, item.distinct_from_receipt_line)
        if row["harvest_receipt_line"]:
            _check(
                (row["harvest_receipt_line"], row["distinct_from_receipt_line"]) == evidence,
                "typed_income_already_declared",
            )
            continue
        # The database repeats this check for a writer that does not come through here.
        sales = await conn.fetch(
            f"""SELECT r.harvest_receipt_line,r.amount::numeric=typed.amount::numeric AS equal
                  FROM farm_revenue_records r JOIN farm_revenue_records typed
                    ON typed.tenant_id=r.tenant_id AND typed.season_id=r.season_id
                 WHERE r.tenant_id=$1::uuid AND r.season_id=$2 AND r.custody_event_id IS NOT NULL
                   AND r.harvest_reversal_ref IS NULL AND typed.revenue_id=$3
                   AND r.currency={ledger.currency_sql("typed.currency")}""",
            tenant_id,
            season_id,
            item.revenue_id,
        )
        named = {r["harvest_receipt_line"] for r in sales}
        _check(item.distinct_from_receipt_line in named, "posted_sale_receipt_required")
        # A sale of the same amount is the likely repeat, so it is the one to be told apart.
        equal = {r["harvest_receipt_line"] for r in sales if r["equal"]}
        _check(
            not equal or item.distinct_from_receipt_line in equal,
            "same_amount_sale_receipt_required",
        )
        try:
            async with conn.transaction():
                await ledger.record_farm(
                    conn,
                    "declare",
                    tenant_id,
                    item.revenue_id,
                    *evidence,
                    user_id,
                )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) not in ("23505", "55000"):
                raise
            raise HTTPException(409, "harvest_receipt_conflict") from exc
        declared.append(item.revenue_id)
    return declared


async def read_harvest_economics(conn, *, tenant_id, field_id, season_id, user=None):
    """Caller checks farm + analytics permissions. Never present an incomplete margin as final."""
    if not is_enabled(_FLAG, os.getenv(_FLAG)):
        return {"available": False, "reason": "farm_operations_ledger_disabled"}
    if user is None or str(user.tenant_id) != str(tenant_id):
        return {"available": False, "reason": "harvest_farm_not_authorized"}
    counts = await conn.fetchrow(
        f"""SELECT count(e.custody_event_id) AS sales,
                  count(e.custody_event_id) FILTER (WHERE r.revenue_id IS NULL) AS pending,
                  count(r.harvest_reversal_ref) AS reversed
             FROM seasons s JOIN fields f USING(tenant_id,field_id) LEFT JOIN harvest_lots l
               ON l.tenant_id=s.tenant_id AND l.season_id=s.season_id AND l.field_id=s.field_id
             LEFT JOIN custody_chain_events e
               ON e.tenant_id=l.tenant_id AND e.harvest_lot_id=l.harvest_lot_id AND e.event_type='sales'
             LEFT JOIN farm_revenue_records r
               ON r.tenant_id=e.tenant_id AND r.custody_event_id=e.custody_event_id
              AND r.season_id=s.season_id AND r.field_id=s.field_id AND {_CURRENT_RECEIPT}
            WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.season_id=$3
              AND s.harvest_digest IS NOT NULL AND s.harvest_farm_id=f.farm_id GROUP BY s.season_id""",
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
            "farm_book": getattr(exc, "farm_book", {"excluded": []}),
        }
    result = {**status, **income.metadata, "currency": currency, "source": income.source}
    if income.reason or counts["pending"]:
        return {
            **result,
            "available": False,
            "reason": income.reason or "unpriced_custody",
            "gross_margin": None,
        }
    _, actuals, unpriced = await income.costs(conn, tenant_id, season_id)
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


async def lot_scope(conn, user, args, *, lock=False):
    """Filter before pagination and before replaying a cached receipt.

    The owner reads every lot. Anyone else reads the lots of the farms the server grants them
    (``allowed_on_stored_farm``'s rule for a field with no farm), and not a season sealed for
    another farm before the field moved. ``lock`` is a write: a sealed season then takes nothing
    under another farm, from anybody.
    """
    await require_server_farm_scope(conn, user)
    conditions = []
    if lock or not user.farm_access_all:
        conditions.append(
            "(harvest_lots.season_id IS NULL OR (s.season_id IS NOT NULL AND"
            " (s.harvest_digest IS NULL OR s.harvest_farm_id=f.farm_id)))"
        )
    farms = farm_restriction(user)
    if farms is not None:
        args.append(sorted(farm for farm in farms if farm))
        granted = f"f.farm_id=ANY(${len(args)}::text[])"
        conditions.append(
            granted if enforcement_requested() else f"(f.farm_id IS NULL OR {granted})"
        )
    allowed = "".join(f" AND {condition}" for condition in conditions)
    return f"""EXISTS (
        SELECT 1 FROM fields f
        LEFT JOIN seasons s ON s.tenant_id=f.tenant_id AND s.field_id=f.field_id
                           AND s.season_id=harvest_lots.season_id
        WHERE f.tenant_id=harvest_lots.tenant_id AND f.field_id=harvest_lots.field_id{allowed}
          {"FOR SHARE OF f" if lock else ""}
    )"""


async def check_lot_write(conn, user, *, field_id=None, lot_id=None):
    if lot_id is not None:
        args = [lot_id]
        scope = await lot_scope(conn, user, args, lock=True)
        if not await owner_db(conn).fetchval(
            f"SELECT 1 FROM harvest_lots WHERE harvest_lot_id=$1 AND {scope}", *args
        ):
            raise HTTPException(404, "harvest_lot_not_found")
        return
    await require_server_farm_scope(conn, user)
    field = await owner_db(conn).fetchrow(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE",
        str(user.tenant_id),
        field_id,
    )
    if not field:
        raise HTTPException(404, "field_not_found")
    if not allowed_on_stored_farm(user, Permission.FIELD_EDIT, field["farm_id"]):
        raise HTTPException(403, "harvest_farm_not_authorized")


async def _harvest_records(conn, user, scope, *, lock):
    tenant_id = scope[0]
    await require_server_farm_scope(conn, user)
    if lock:
        # The field before the season, as its deletion does; the query below locks the season first.
        # Each is waited for only a short time: a waiter keeps a connection others need.
        await take_lock(
            conn,
            "SELECT 1 FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE",
            *scope[:2],
        )
        await take_lock(
            conn,
            "SELECT 1 FROM seasons WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3"
            " FOR UPDATE",
            *scope,
        )
    season = await (owner_db(conn) if lock else conn).fetchrow(
        """SELECT s.season_id,s.field_id,s.crops,s.sowing_date,s.season_end,s.status,s.actual_yield_kg_ha,
                  s.harvest_digest,s.harvested_area_ha,s.harvest_reconciled_by,s.row_version,f.farm_id,
                  CASE WHEN s.harvest_digest IS NULL THEN f.area_ha
                       ELSE s.harvest_field_area_ha END AS area_ha
             FROM seasons s JOIN fields f ON s.tenant_id=f.tenant_id AND s.field_id=f.field_id
            WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.season_id=$3
              AND (s.harvest_digest IS NULL OR s.harvest_farm_id=f.farm_id)
            """
        + (" FOR UPDATE OF s FOR SHARE OF f" if lock else ""),
        *scope,
    )
    if not season:
        raise HTTPException(404, "field_season_not_found")
    if not season["farm_id"] or not all(
        allowed_on_server_farm(user, p, season["farm_id"]) for p in _PERMISSIONS
    ):
        raise HTTPException(403, "harvest_farm_not_authorized")
    lots_of_season = """SELECT l.harvest_lot_id,l.crop,l.harvest_date,l.quantity_kg,l.status,
                  l.season_id IS NULL AS unassigned
           FROM harvest_lots l
           WHERE l.tenant_id=$1::uuid AND l.field_id=$2 AND (
               l.season_id=$3 OR (l.season_id IS NULL AND EXISTS (
                 SELECT 1 FROM seasons s WHERE s.tenant_id=l.tenant_id AND s.field_id=l.field_id
                   AND s.season_id=$3 AND harvest_in_season_window(s, l.harvest_date, l.crop)
               ))
           ) ORDER BY l.harvest_lot_id LIMIT 1001""" + (" FOR UPDATE" if lock else "")
    if lock:
        await take_lock(conn, lots_of_season, *scope)
    lots = await conn.fetch(lots_of_season, *scope)
    _check(len(lots) <= 1000, "harvest_lot_limit_exceeded")
    season = dict(season)
    rows = [dict(row) for row in lots]
    lots, season["unassigned_lots"] = [], []
    for lot in rows:
        (season["unassigned_lots"] if lot.pop("unassigned", None) else lots).append(lot)
    events = await conn.fetch(
        """SELECT * FROM custody_chain_events WHERE tenant_id=$1::uuid
             AND harvest_lot_id=ANY($2::text[]) AND event_type IN ('harvest','sales','manufacturing')
             ORDER BY harvest_lot_id, occurred_at, custody_event_id""",
        tenant_id,
        [lot["harvest_lot_id"] for lot in rows],
    )
    return season, lots, events


def _adoption_digest(scope, season, lots, events):
    """Fingerprint what was reviewed. This does not replace authorization or custody checks."""
    pending = season["unassigned_lots"]
    if not pending or season["harvest_digest"] is not None:
        return None

    def snapshot(rows):
        return [
            [lot[k] for k in ("harvest_lot_id", "crop", "harvest_date", "quantity_kg", "status")]
            for lot in sorted(rows, key=lambda row: row["harvest_lot_id"])
        ]

    crops = season["crops"]
    proof = [
        "harvest-adoption-v1",
        scope,
        season["farm_id"],
        season["row_version"],
        season["area_ha"],
        season["status"],
        season["sowing_date"],
        season["season_end"],
        json.loads(crops) if isinstance(crops, str) else crops,
        snapshot(lots),
        snapshot(pending),
        [[e["harvest_lot_id"], e["custody_event_id"], e["content_hash"]] for e in events],
    ]
    return hashlib.sha256(
        json.dumps(proof, default=str, separators=(",", ":")).encode()
    ).hexdigest()


async def _adopt_named_lots(conn, scope, season, lots, events, req):
    """Only the complete set named at first seal can claim eligible, locked lots."""
    pending = season["unassigned_lots"]
    financial = req.sales or req.reversals or req.typed_income
    if req.adoption_digest:
        _check(not financial, "adoption_requires_separate_seal")
    if season["harvest_digest"] is not None:
        # A retry after a lost response has no pending lots. The immutable seal
        # and full set/area checks in measure_harvest still have to match.
        return lots, []
    if not pending:
        _check(not req.adoption_digest, "harvest_adoption_review_changed")
        return lots, []
    ids = {row["harvest_lot_id"] for row in pending}
    named = set(req.lot_ids)
    _check(ids <= named, "unassigned_harvest_lots_require_review")
    _check(named == ids | {row["harvest_lot_id"] for row in lots}, "harvest_lot_set_changed")
    _check(not financial, "adoption_requires_separate_seal")
    _check(
        req.adoption_digest == _adoption_digest(scope, season, lots, events),
        "harvest_adoption_review_changed",
    )
    crop = _single_crop(season)
    _check(len(crop) <= 50, "lot_crop_or_mass_mismatch")
    # Use the same blank test as harvest_in_season_window. Return the actual
    # row values, so measurement never relies on a second normalization in Python.
    rows = await conn.fetch(
        """UPDATE harvest_lots SET season_id=$3, crop=$5
           WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id IS NULL
             AND harvest_lot_id=ANY($4::text[])
             AND (crop=$5 OR NULLIF(btrim(crop),'') IS NULL)
           RETURNING harvest_lot_id, season_id, crop, harvest_date, quantity_kg, status""",
        *scope,
        sorted(ids),
        crop,
    )
    _check(
        {row["harvest_lot_id"] for row in rows} == ids
        and all(row["season_id"] == scope[2] and row["crop"] == crop for row in rows),
        "harvest_lot_set_changed",
    )
    return [*lots, *(dict(row) for row in rows)], sorted(ids)


async def read_harvest_review(conn, *, user, field_id, season_id):
    """Informational only. The POST repeats all checks under locks on the actual records."""
    if not all(has_permission(user, p) for p in _PERMISSIONS):
        raise HTTPException(403, "harvest_reconciliation_forbidden")
    scope = (str(user.tenant_id), field_id, season_id)
    season, lots, events = await _harvest_records(conn, user, scope, lock=False)
    grouped = _verified_events(events)
    enabled = is_enabled(_FLAG, os.getenv(_FLAG))
    receipts = {}
    typed = []
    if enabled:
        # Typed income beside a live receipt of the same currency withholds the margin.
        typed = await conn.fetch(
            f"""SELECT r.revenue_id,r.revenue_date,r.product_name,r.amount,
                      {ledger.currency_sql("r.currency")} AS currency,
                      sale.harvest_receipt_line AS beside_receipt_line
                 FROM farm_revenue_records r JOIN LATERAL (
                   SELECT s.harvest_receipt_line FROM farm_revenue_records s
                    WHERE s.tenant_id=r.tenant_id AND s.season_id=r.season_id
                      AND s.custody_event_id IS NOT NULL AND s.harvest_reversal_ref IS NULL
                      AND s.currency={ledger.currency_sql("r.currency")}
                    ORDER BY s.amount::numeric=r.amount::numeric DESC,s.harvest_receipt_line
                    LIMIT 1) sale ON true
                WHERE r.tenant_id=$1::uuid AND r.season_id=$2 AND r.custody_event_id IS NULL
                  AND r.distinct_from_receipt_line IS NULL AND r.amount<>0
                ORDER BY r.revenue_date,r.revenue_id LIMIT 1000""",
            scope[0],
            season_id,
        )
        rows = await conn.fetch(
            f"""SELECT custody_event_id,harvest_receipt_line,harvest_reversal_ref
           FROM farm_revenue_records r WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
           AND custody_event_id IS NOT NULL AND {_CURRENT_RECEIPT}""",
            *scope,
        )
        receipts = {r["custody_event_id"]: r for r in rows}
    view = []
    sales = []

    def seen(lot):
        chain = grouped[lot["harvest_lot_id"]]
        count = sum(e["event_type"] == "harvest" for e in chain)
        provenance = None
        try:
            _validate_chain(lot, chain)
            provenance = _weighing_provenance(chain[0])
            weighed = True
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            weighed = False
        return {
            **lot,
            "weighed": weighed,
            "harvest_events": count,
            "weighing_provenance": provenance,
        }

    for lot in lots:
        lid = lot["harvest_lot_id"]
        view.append(seen(lot))
        for e in grouped[lid]:
            if e["event_type"] != "sales":
                continue
            eid = e["custody_event_id"]
            rec = receipts.get(eid)
            status = None
            if enabled:
                status = (
                    "unpriced"
                    if not rec
                    else "reversed"
                    if rec["harvest_reversal_ref"]
                    else "posted"
                )
            sales.append(
                dict(
                    custody_event_id=eid,
                    harvest_lot_id=lid,
                    quantity_kg=e["quantity_kg"],
                    occurred_at=e["occurred_at"],
                    status=status,
                    receipt_line=rec["harvest_receipt_line"] if rec else None,
                )
            )
    crops = season["crops"]
    return dict(
        field_id=field_id,
        season_id=season_id,
        status=season["status"],
        crops=json.loads(crops) if isinstance(crops, str) else crops,
        sowing_date=season["sowing_date"],
        season_end=season["season_end"],
        area_ha=season["area_ha"],
        harvested_area_ha=season["harvested_area_ha"],
        sealed=season["harvest_digest"] is not None,
        ledger_enabled=enabled,
        lots=view,
        unassigned_lots=[seen(lot) for lot in season["unassigned_lots"]],
        adoption_digest=_adoption_digest(scope, season, lots, events),
        sales=sales,
        typed_income=[dict(r) for r in typed],
    )


async def reconcile_harvest(conn, *, user, field_id, season_id, req):
    """Owns no remote calls. A failure rolls back the reviewed season, receipts and outcomes."""
    if not all(has_permission(user, p) for p in _PERMISSIONS):
        raise HTTPException(403, "harvest_reconciliation_forbidden")
    if (req.sales or req.reversals or req.typed_income) and not is_enabled(_FLAG, os.getenv(_FLAG)):
        raise HTTPException(404, "farm_operations_ledger_disabled")
    tenant_id, user_id = str(user.tenant_id), str(user.user_id)
    scope = (tenant_id, field_id, season_id)
    async with conn.transaction():
        season, lots, events = await _harvest_records(conn, user, scope, lock=True)
        # What follows also waits: for a recommendation, and in triggers for a receipt or the
        # tenant's learning pool.
        async with short_lock_waits(conn):
            lots, adopted = await _adopt_named_lots(conn, scope, season, lots, events, req)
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
            declared = await _declare_typed_income(conn, scope, user_id, req)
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
                "declared_income": declared,
                "adopted_lot_ids": adopted,
                "replayed": bool(season["harvest_digest"])
                and not (posted or reversed_ids or declared),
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
    tenant = str(user.tenant_id)
    remote = get_platform_decision_sor_mode().strict_decision_service_required
    owner = "decision-service" if remote else "sahool-platform"
    rows = await owner_db(conn).fetch(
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
             AND s.harvest_digest=$5 AND s.harvest_farm_id=f.farm_id AND (r.issued_at AT TIME ZONE 'UTC')::date >= s.sowing_date
             AND (s.season_end IS NULL OR (r.issued_at AT TIME ZONE 'UTC')::date <= s.season_end)
           ORDER BY r.rec_id FOR SHARE OF r""",
        tenant,
        field_id,
        season_id,
        crop,
        harvest_digest,
    )
    counts = dict(recorded=0, pending=0, replayed=0, conflict=0, ineligible=0, missing_prediction=0)
    eligible = []
    for row in rows:
        payload = harvest_payload(row, actual_yield_t_ha, harvest_digest)
        if payload is None:
            counts["ineligible"] += 1
            if find_stored_value(row["recommendation"], "predicted_yield_t_ha") is None:
                counts["missing_prediction"] += 1
            continue
        # The outcome trigger acquires the tenant's learning pool lock. Acquire
        # every recommendation lock in rec_id order before the first write, so
        # a concurrent tap holding the next recommendation never waits on us.
        if not remote:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"reco-outcome:{tenant}:{row['rec_id']}",
            )
        eligible.append((row, payload))
    for row, payload in eligible:
        try:
            async with conn.transaction():
                state = await _record_link(conn, user, row, payload, owner)
        except HTTPException as exc:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else exc.detail
            if exc.status_code != 409 or code not in {
                "outcome_already_recorded",
                "existing_outcome_labels_unverified",
                "existing_outcome_prediction_mismatch",
                "existing_outcome_scope_mismatch",
                "ambiguous_outcome",
                "harvest_outcome_link_conflict",
            }:
                raise
            # Roll back only this recommendation and its provisional link.
            state = "conflict"
        counts[state] += 1
    return counts


async def _record_link(conn, user, row, payload, owner):
    from api.routers.recommendations import _record_platform_outcome

    tenant = str(user.tenant_id)
    field_id, season_id, crop = row["field_id"], row["season_id"], row["crop"]
    harvest_digest = payload["metadata"]["harvest_digest"]
    actual_yield_t_ha = payload["metadata"]["actual_yield_t_ha"]
    remote = owner == "decision-service"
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
            """SELECT delivery_key,outcome_id,refused_status FROM harvest_outcome_links
               WHERE tenant_id=$1::uuid AND recommendation_id=$2""",
            tenant,
            row["rec_id"],
        )
        if not old or old["delivery_key"] != key:
            raise HTTPException(409, "harvest_outcome_link_conflict")
        return (
            "conflict"
            if old["refused_status"]
            else ("replayed" if old["outcome_id"] else "pending")
        )
    elif remote:
        return "pending"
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
        return "replayed" if result.get("replayed") else "recorded"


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
                 WHERE owner='decision-service' AND outcome_id IS NULL AND refused_status IS NULL AND next_attempt_at<=now()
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
            if isinstance(exc, HTTPException) and exc.status_code in (409, 422):
                # The same immutable payload cannot resolve a definitive refusal.
                # Preserve the job for review; a stale attempt cannot overwrite an acknowledgement.
                async with pool.acquire() as conn:
                    await conn.execute(
                        """UPDATE harvest_outcome_links SET refused_status=$4
                           WHERE tenant_id=$1 AND delivery_key=$2 AND attempts=$3
                             AND outcome_id IS NULL AND refused_status IS NULL""",
                        job["tenant_id"],
                        job["delivery_key"],
                        job["attempts"],
                        exc.status_code,
                    )
                logger.warning("harvest delivery needs review: HTTP %s", exc.status_code)
            else:
                logger.warning("harvest delivery deferred: %s", type(exc).__name__)
            continue
        if not oid:
            logger.warning("harvest receipt unconfirmed")
            continue
        async with pool.acquire() as conn:
            ack = await conn.fetchval(
                """UPDATE harvest_outcome_links SET outcome_id=$4,delivered_at=now()
                   WHERE tenant_id=$1 AND delivery_key=$2 AND attempts=$3 AND outcome_id IS NULL AND refused_status IS NULL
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
            WHERE owner='decision-service' AND outcome_id IS NULL AND refused_status IS NULL AND next_attempt_at<=now()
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


async def read_sealed_season_harvest(conn, user, field_id, season_id):
    """The season owner, not a recommendation feedback row, supplies measured mass."""
    import asyncpg

    if season_id is None:
        return None  # field-wide inputs do not correspond to a single harvest
    try:
        async with conn.transaction():
            row = await conn.fetchrow(
                """SELECT s.harvest_digest,s.harvested_area_ha,s.harvest_field_area_ha,
                          s.actual_yield_kg_ha,s.harvest_farm_id,
                          (SELECT SUM(l.quantity_kg) FROM harvest_lots l
                            WHERE l.tenant_id=s.tenant_id AND l.field_id=s.field_id
                              AND l.season_id=s.season_id) AS quantity_kg
                   FROM seasons s JOIN fields f USING(tenant_id,field_id)
                   WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.season_id=$3
                     AND s.harvest_digest ~ '^[0-9a-f]{64}$'
                     AND s.harvest_reconciled_at IS NOT NULL AND s.harvest_snapshot_at IS NOT NULL
                     AND NULLIF(btrim(s.harvest_reconciled_by),'') IS NOT NULL
                     AND s.harvest_farm_id=f.farm_id""",
                str(user.tenant_id),
                field_id,
                season_id,
            )
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError):
        return None  # partial schema: never fall back to unverified yield labels
    if row is None:
        return None
    try:
        async with conn.transaction():
            await require_server_farm_scope(conn, user)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        return None  # no grant authority => no harvest evidence
    if not allowed_on_server_farm(user, Permission.FIELD_VIEW, row["harvest_farm_id"]):
        return None
    values = (
        row["quantity_kg"],
        row["harvested_area_ha"],
        row["harvest_field_area_ha"],
        row["actual_yield_kg_ha"],
    )
    if any(v is None or not math.isfinite(v) or v <= 0 for v in values):
        return None
    kg, harvested, field_area, yield_kg_ha = values
    if harvested > field_area or (kg / harvested).quantize(
        Decimal("0.001"), rounding=ROUND_HALF_UP
    ) != Decimal(str(yield_kg_ha)):
        return None
    return {
        "source_authority": "sahool-platform",
        "source": "verified_harvest",
        "harvest_digest": row["harvest_digest"],
        "season_id": season_id,
        "farm_id": row["harvest_farm_id"],
        "quantity_kg": float(kg),
        "harvested_area_ha": float(harvested),
        "field_area_ha": float(field_area),
        "actual_yield_t_ha": float(yield_kg_ha) / 1000,
    }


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
                     AND s.harvest_farm_id=f.farm_id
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


# ── A yield baseline from the field's own sealed harvests ──
# Issued apart from the agronomic action gate. Only complete, reviewed harvests qualify: the
# median of the last three disjoint growing seasons resists one extreme year. The range describes
# past observations, never a confidence interval, and nothing adjusts for this year's conditions.
_METHOD = "verified_harvest_median.v1"
_SEASONS = 3


def _verify_history(rows, lots, events, *, target, issued_at):
    """Validate all three seasons in descending sowing order, including custody hashes."""
    if len(rows) != _SEASONS or len({s["harvest_digest"] for s in rows}) != _SEASONS:
        return None
    seen = {target["season_id"]}
    before = target["sowing_date"]
    history = []
    for season in rows:
        sid = season["season_id"]
        area = season["harvested_area_ha"]
        sealed_at = season["harvest_snapshot_at"]
        season_lots = [lot for lot in lots if lot["season_id"] == sid]
        ids = {lot["harvest_lot_id"] for lot in season_lots}
        weights = [e for e in events if e["harvest_lot_id"] in ids]
        if (
            sid in seen
            or not season_lots
            or not season["harvest_digest"]
            or season["actual_yield_kg_ha"] is None
            or area != season["area_ha"]
            or area != target["area_ha"]
            or not season["harvest_reconciled_at"] <= sealed_at < issued_at
            or any(lot["created_at"] > sealed_at for lot in season_lots)
            or any(
                max(e["occurred_at"], e["recorded_at"], e["created_at"]) > sealed_at
                for e in weights
            )
        ):
            return None
        last = max(lot["harvest_date"] for lot in season_lots)
        if last > sealed_at.date() or max(last, season["season_end"] or last) >= before:
            return None
        # The seal covers the full set of lots and initial weighings. Later sales have
        # no bearing on the original yield. Reuse the writer's exact rounding and proof.
        req = HarvestReconciliationRequest(lot_ids=sorted(ids), harvested_area_ha=area)
        result = measure_harvest(season, season_lots, weights, req)
        history.append(
            {
                "season_id": sid,
                "sowing_date": season["sowing_date"].isoformat(),
                "harvest_date": last.isoformat(),
                "sealed_at": sealed_at.isoformat(),
                "harvest_digest": result["harvest_digest"],
                "actual_yield_t_ha": float(result["actual_yield_t_ha"]),
            }
        )
        seen.add(sid)
        before = season["sowing_date"]
    return history


async def _load_history(conn, user, req, season_id, issued_at):
    tenant = str(user.tenant_id)
    target = await owner_db(conn).fetchrow(
        """SELECT s.season_id,s.sowing_date,s.cultivar,f.area_ha,f.region
             FROM seasons s JOIN fields f USING(tenant_id,field_id)
            WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND f.farm_id=$3 AND s.season_id=$4
              AND s.status='active' AND s.crops=jsonb_build_array($5::text)
              AND s.harvest_digest IS NULL AND s.actual_yield_kg_ha IS NULL
              AND s.sowing_date<=($6::timestamptz AT TIME ZONE 'UTC')::date
              AND (s.season_end IS NULL OR s.season_end>=($6 AT TIME ZONE 'UTC')::date)
              AND s.created_at<=$6 AND s.updated_at<=$6 AND f.updated_at<=$6 AND $6<=clock_timestamp()
              AND NOT EXISTS (SELECT FROM seasons a WHERE a.tenant_id=s.tenant_id
                    AND a.field_id=s.field_id AND a.status='active' AND a.season_id<>s.season_id)
              AND NOT EXISTS (SELECT FROM harvest_lots l WHERE l.tenant_id=s.tenant_id
                    AND l.field_id=s.field_id AND (l.season_id=s.season_id
                      OR (l.harvest_date>=s.sowing_date AND (l.crop IS NULL OR l.crop=$5))))
            FOR SHARE OF f,s""",
        tenant,
        req.field_id,
        req.farm_id,
        season_id,
        req.crop,
        issued_at,
    )
    if not target or not target["area_ha"] or not target["area_ha"].is_finite():
        return None
    rows = await conn.fetch(
        """SELECT season_id,field_id,status,crops,sowing_date,season_end,actual_yield_kg_ha,
                  harvest_digest,harvested_area_ha,harvest_field_area_ha AS area_ha,
                  harvest_reconciled_at,harvest_snapshot_at
             FROM seasons
            WHERE tenant_id=$1::uuid AND field_id=$2 AND harvest_farm_id=$3
              AND crops=jsonb_build_array($4::text) AND status='closed'
              AND sowing_date<$5 AND harvest_digest IS NOT NULL
              AND NULLIF(btrim(harvest_reconciled_by),'') IS NOT NULL
              AND harvest_snapshot_at<$6 AND updated_at<=$6 AND created_at<=$6
            ORDER BY sowing_date DESC,season_id LIMIT $7 FOR SHARE""",
        tenant,
        req.field_id,
        req.farm_id,
        req.crop,
        target["sowing_date"],
        issued_at,
        _SEASONS,
    )
    if len(rows) < _SEASONS:
        return None
    # Bound reads by the writer's 1000-lot limit per seal. A truncated page is invalid.
    limit = _SEASONS * 1000
    lots = await conn.fetch(
        """SELECT season_id,harvest_lot_id,crop,harvest_date,quantity_kg,created_at
             FROM harvest_lots WHERE tenant_id=$1::uuid AND field_id=$2
              AND season_id=ANY($3::text[]) LIMIT $4""",
        tenant,
        req.field_id,
        [s["season_id"] for s in rows],
        limit + 1,
    )
    if not lots or len(lots) > limit:
        return None
    weights = await conn.fetch(
        """SELECT * FROM custody_chain_events WHERE tenant_id=$1::uuid
              AND harvest_lot_id=ANY($2::text[]) AND event_type='harvest' LIMIT $3""",
        tenant,
        [lot["harvest_lot_id"] for lot in lots],
        len(lots) + 1,
    )
    if len(weights) != len(lots):
        return None
    history = _verify_history(rows, lots, weights, target=target, issued_at=issued_at)
    return history and (history, target)


def yield_prediction_scope(
    *, crop_id: str, region: str, cultivar: str | None, model_version: str
) -> dict[str, Any]:
    """What one yield prediction speaks for: written with it, and asked for by its calibration."""
    return {
        "crop_id": crop_id,
        "region": " ".join(region.split()).casefold(),
        "cultivar": cultivar,
        "model_version": model_version,
    }


async def attach_yield_forecast(conn, user, req, enriched, season_id):
    """Prepare a separate, audit-linked prediction before the recommendation insert.

    Never authorise an action, fabricate a grade or replace an existing forecast. An
    unavailable history must not abort the surrounding recommendation transaction.
    """
    base = enriched.get("base_recommendation")
    issued = recommendation_issued_at(enriched.get("timestamp"))
    if (
        enriched.get("delivered") is not True
        or not isinstance(base, dict)
        or base.get("status") not in {"issued", "limited", "pending_lab", "blocked"}
        or find_stored_value(base, "predicted_yield_t_ha") is not None
        or not issued
        or not season_id
        or not req.farm_id
        or not allowed_on_server_farm(user, Permission.FIELD_VIEW, req.farm_id)
    ):
        return
    issued = issued.astimezone(UTC)
    provenance = enriched["provenance"]
    loaded = None
    reason = "insufficient_verified_history"
    try:
        async with conn.transaction():
            loaded = await _load_history(conn, user, req, season_id, issued)
    except (HTTPException, ValueError, ArithmeticError):
        reason = "invalid_harvest_evidence"
    except Exception as exc:
        logger.warning("yield history unavailable: %s", type(exc).__name__)
        reason = "yield_history_unavailable"
    if not loaded:
        provenance["yield_forecast"] = {"status": "unavailable", "reason": reason}
        return
    history, target = loaded
    if (target["region"] or "").strip():  # a field of no known region is in no region's calibration
        provenance["yield_prediction_context"] = yield_prediction_scope(
            crop_id=req.crop,
            region=target["region"],
            cultivar=target["cultivar"],
            model_version=_METHOD,
        )
    values = [item["actual_yield_t_ha"] for item in history]
    summary = {
        "method": _METHOD,
        "informational_only": True,
        "calibrated": False,
        "sample_size": len(values),
        "observed_min_t_ha": min(values),
        "observed_max_t_ha": max(values),
        "limitations": ["historical_range_only", "current_conditions_not_modelled"],
    }
    enriched["base_recommendation"] = {
        **base,
        "predicted_yield_t_ha": median(values),
        "yield_forecast": summary,
    }
    provenance["yield_forecast"] = {
        **summary,
        "as_of": issued.isoformat(),
        "field_id": req.field_id,
        "farm_id": req.farm_id,
        "crop": req.crop,
        "season_id": season_id,
        "history": history,
    }
