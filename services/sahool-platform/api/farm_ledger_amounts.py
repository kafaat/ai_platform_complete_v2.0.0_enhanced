"""Farm-ledger amount validation, tenant scope, posted expense totals and nursery batches."""

import hashlib
import json
import math
import os
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from math import isfinite
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core import farm_operations_ledger as ledger_core
from core.authorization import Permission
from fastapi import HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    TypeAdapter,
    ValidationError,
    WrapValidator,
    field_validator,
    model_validator,
)

from api.command_store import CommandStore
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.feature_registry import is_enabled
from api.idempotency import _idempotent, take_lock
from shared.ai.structured_advisory import digest
from shared.nursery import commands as nursery
from shared.nursery import economics, lifecycle, measurements
from shared.nursery.advice import advice
from shared.nursery.commands import NurseryCommand
from shared.owner_calls import owner_db
from shared.refused_request import short_faults

LedgerNumber = Annotated[float, Field(ge=0, allow_inf_nan=False)]


def checked_ledger_amount(
    amount: float, quantity: float | None, price: float | None, field: str
) -> float:
    """An explicit nonzero amount takes precedence; zero derives it when both factors exist."""
    if amount or quantity is None or price is None:
        return amount
    product = quantity * price
    if not isfinite(product):
        raise ValueError(f"{field} must be finite")
    return product


class BudgetLineIn(BaseModel):
    budget_line_id: str | None = None
    season_id: str
    stage: str = "whole_season"
    category: str
    planned_quantity: LedgerNumber | None = None
    unit: str | None = None
    planned_unit_cost: LedgerNumber | None = None
    planned_cost: LedgerNumber = 0.0
    currency: str = "YER"
    source: str = "manual"
    editable: bool = True
    notes: str | None = None

    @model_validator(mode="after")
    def _resolve_cost(self):
        self.planned_cost = checked_ledger_amount(
            self.planned_cost, self.planned_quantity, self.planned_unit_cost, "planned_cost"
        )
        return self


class BudgetLinesIn(BaseModel):
    lines: list[BudgetLineIn]


class RevenueRecordIn(BaseModel):
    revenue_id: str | None = None
    distinct_receipt_line: (
        Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S+$")] | None
    ) = None
    distinct_from_receipt_line: (
        Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S+$")] | None
    ) = None
    season_id: str
    production_unit_id: str | None = None
    field_id: str | None = None
    revenue_date: date
    product_name: str | None = None
    quantity: LedgerNumber | None = None
    unit: str | None = None
    unit_price: LedgerNumber | None = None
    amount: LedgerNumber = 0.0
    currency: str = "YER"
    source: str = "manual"
    notes: str | None = None

    @field_validator("currency")
    @classmethod
    def _currency_code(cls, value):
        code = ledger_core.normalize_currency(value) or ""
        if not (len(code) == 3 and code.isascii() and code.isalpha()):
            raise ValueError("currency_code_required")
        return code

    @model_validator(mode="after")
    def _resolve_amount(self):
        if self.source.strip().lower() == "harvest_custody" or (
            self.revenue_id and self.revenue_id.strip().lower().startswith("rev_custody_")
        ):
            raise ValueError("reserved_harvest_revenue_source")
        if (self.distinct_receipt_line is None) != (self.distinct_from_receipt_line is None):
            raise ValueError("distinct_receipt_pair_required")
        if self.distinct_receipt_line and (
            not self.field_id or self.distinct_receipt_line == self.distinct_from_receipt_line
        ):
            raise ValueError("distinct_receipt_requires_field_and_new_reference")
        self.amount = checked_ledger_amount(self.amount, self.quantity, self.unit_price, "amount")
        return self

    async def insert_args(self, conn, user, revenue_id):
        """A second equal sum needs a separate receipt and access to the original farm."""
        if self.distinct_receipt_line:
            from core.authorization import Permission

            from api.farm_scope import allowed_on_server_farm, require_server_farm_scope

            await require_server_farm_scope(conn, user)
            farm = await owner_db(conn).fetchval(
                """SELECT f.farm_id FROM seasons s JOIN fields f USING (tenant_id,field_id)
                   WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.season_id=$3
                     AND s.harvest_farm_id=f.farm_id FOR SHARE OF f,s""",
                str(user.tenant_id),
                self.field_id,
                self.season_id,
            )
            if not farm or not allowed_on_server_farm(user, Permission.FINANCE_MANAGE, farm):
                raise HTTPException(403, "farm_access_denied")
        return (
            revenue_id,
            str(user.tenant_id),
            self.season_id,
            self.production_unit_id,
            self.field_id,
            self.revenue_date,
            self.product_name,
            self.quantity,
            self.unit,
            self.unit_price,
            self.amount,
            self.currency,
            self.source,
            self.notes,
            user.user_id,
            self.distinct_receipt_line,
            self.distinct_from_receipt_line,
        )


def _validate_finance_request(value, handler):
    try:
        return handler(value)
    except ValidationError as exc:
        # An invalid input or context may itself contain NaN/Infinity that JSON cannot encode.
        details = exc.errors(include_input=False, include_context=False, include_url=False)
        for detail in details:
            detail["loc"] = ("body", *detail["loc"])
        raise HTTPException(status_code=422, detail=short_faults(details)) from exc


finance_request_errors = WrapValidator(_validate_finance_request)


async def _assert_owned(conn, tenant_id: str, kind: str, value: str | None) -> None:
    if detail := await ledger_core.missing_tenant_scope(conn, tenant_id, kind, value):
        raise HTTPException(status_code=404, detail=detail)


async def _assert_season_in_tenant(conn, tenant_id: str, season_id: str | None) -> None:
    await _assert_owned(conn, tenant_id, "season", season_id)


async def _assert_production_unit_in_tenant(conn, tenant_id: str, unit_id: str | None) -> None:
    await _assert_owned(conn, tenant_id, "production_unit", unit_id)


async def _assert_farm_in_tenant(conn, tenant_id: str, farm_id: str | None) -> None:
    await _assert_owned(conn, tenant_id, "farm", farm_id)


async def assert_scope_consistent(conn, tenant_id: str, req) -> None:
    """409 when the season, field, farm and production unit of a write disagree (DATA-03)."""
    if detail := await ledger_core.scope_conflict(
        conn,
        tenant_id,
        field_id=req.field_id,
        season_id=req.season_id,
        farm_id=getattr(req, "farm_id", None),
        production_unit_id=req.production_unit_id,
    ):
        raise HTTPException(status_code=409, detail=detail)


# Entries written with v245 carry task_id. Historical expense links (v276, read-only here) are
# append-only and apply to the original plus its existing and future children.
BOOK_ENTRY_LINK_JOIN = """LEFT JOIN task_expense_links link ON link.tenant_id=e.tenant_id
    AND link.entry_id=COALESCE(e.reverses_entry_id,e.settles_entry_id,e.entry_id)"""
BOOK_ENTRY_TASK = "COALESCE(e.task_id, link.task_id)"
BOOK_ENTRY_FIELD = "COALESCE(e.field_id, link.field_id)"


_Label = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S(.*\S)?$")]


class _BookPolicy(BaseModel):
    """Deployment configuration, not an API schema or proof of approval."""

    model_config = ConfigDict(extra="forbid", strict=True)
    reference: _Label
    revision: _Label
    valid_from: date
    valid_through: date
    categories: dict[_Label, Literal["CAPEX", "OPEX"]] = Field(min_length=1)

    @model_validator(mode="after")
    def check_range(self):
        if self.valid_through < self.valid_from:
            raise ValueError("invalid accounting policy dates")
        return self


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in accounting policy")
        result[key] = value
    return result


def _book_policy(tenant_id: str) -> tuple[_BookPolicy | None, str | None]:
    raw = os.getenv("SAHOOL_BOOK_POLICY_JSON") or None
    pin = os.getenv("SAHOOL_BOOK_POLICY_SHA256") or None
    if raw is None and pin is None:
        return None, None
    if not raw or hashlib.sha256(raw.encode()).hexdigest() != pin:
        raise ValueError("missing or inconsistent accounting policy configuration")
    tenant = str(uuid.UUID(tenant_id))
    document = json.loads(raw, object_pairs_hook=_unique_pairs)
    if not isinstance(document, dict) or any(str(uuid.UUID(key)) != key for key in document):
        raise ValueError("canonical tenant identifiers required")
    if tenant not in document:
        return None, None
    scoped = json.dumps({tenant: document[tenant]}, sort_keys=True, separators=(",", ":"))
    policy = _BookPolicy.model_validate_json(json.dumps(document[tenant]))
    return policy, hashlib.sha256(scoped.encode()).hexdigest()


async def booked_expenses(conn, tenant_id: str, *, field_id: str, season_id: str) -> dict:
    # Each posted expense contributes exactly once in one statement snapshot.
    # No classification by substring, estimated price, amount or payment method.
    policy, digest = _book_policy(tenant_id)
    rows = await conn.fetch(
        f"""
        WITH posted AS (
            SELECT e.currency, e.amount, e.entry_id, e.request_digest,
                   CASE WHEN e.occurred_on BETWEEN $5::date AND $6::date
                        THEN $4::jsonb ->> e.category END AS bucket
              FROM farm_ledger_entries e {BOOK_ENTRY_LINK_JOIN}
             WHERE e.tenant_id=$1::uuid AND {BOOK_ENTRY_FIELD}=$2 AND e.season_id=$3
               AND e.entry_type='expense' AND e.sync_status='synced'
               AND e.reverses_entry_id IS NULL
               AND EXISTS (SELECT 1 FROM fields f
                           WHERE f.tenant_id=e.tenant_id AND f.field_id={BOOK_ENTRY_FIELD})
               AND NOT EXISTS (SELECT 1 FROM farm_ledger_entries r
                               WHERE r.tenant_id=e.tenant_id AND r.reverses_entry_id=e.entry_id
                                 AND r.sync_status='synced')
        )
        SELECT currency, count(*) AS entries, sum(amount) AS amount,
               (SELECT s.status FROM seasons s WHERE s.tenant_id=$1::uuid
                   AND s.field_id=$2 AND s.season_id=$3) AS season_status,
               encode(sha256(convert_to(jsonb_agg(
                    jsonb_build_array(entry_id, request_digest)
                    ORDER BY entry_id COLLATE "C")::text, 'UTF8')), 'hex') AS entries_digest,
               coalesce(sum(amount) FILTER (WHERE bucket='CAPEX'), 0.00) AS capex,
               coalesce(sum(amount) FILTER (WHERE bucket='OPEX'), 0.00) AS opex,
               coalesce(sum(amount) FILTER (WHERE bucket IS NULL), 0.00) AS unclassified,
               count(*) FILTER (WHERE bucket IS NULL) AS unmapped_entries
          FROM posted GROUP BY currency ORDER BY currency
        """,
        tenant_id,
        field_id,
        season_id,
        json.dumps(policy.categories if policy else {}),
        policy.valid_from if policy else None,
        policy.valid_through if policy else None,
    )
    if any(not row["amount"].is_finite() for row in rows):
        raise ValueError("nonfinite ledger amount")
    status = "empty"
    if rows:
        status = "unclassified"
        if policy:
            unresolved = sum(r["unmapped_entries"] for r in rows)
            if not unresolved:
                status = "classified"
            elif unresolved < sum(r["entries"] for r in rows):
                status = "partial"
    return {
        "field_id": field_id,
        "season_id": season_id,
        "season_status": rows[0]["season_status"] if rows else None,
        "basis": "visible_synced_unreversed_book_expenses",
        "included_in_feasibility": False,
        "totals": [
            {"currency": row["currency"], "entries": row["entries"], "amount": str(row["amount"])}
            for row in rows
        ],
        "effective_entry_digests": {row["currency"]: row["entries_digest"] for row in rows},
        "classification": {
            "status": status,
            "policy_digest": digest,
            "policy_ref": policy.reference if policy else None,
            "revision": policy.revision if policy else None,
            "rows": [
                {
                    "currency": row["currency"],
                    "capex": str(row["capex"]),
                    "opex": str(row["opex"]),
                    "unclassified": str(row["unclassified"]),
                    "unmapped_entries": row["unmapped_entries"],
                }
                for row in rows
            ],
        },
    }


_INCOME_NOTES = {
    "incomplete_costs": "لم تكتمل تكاليف العمليات المسجّلة لهذا الموسم.",
    "missing_revenue": "لا يوجد إيراد مسجّل لهذه العملة والموسم بعد.",
    "unpriced_custody": "توجد مبيعات حصاد بانتظار مطابقة سعر البيع مع الإيصال.",
    "revenue_overlap": "توجد مبيعات في دفتر المزرعة وسجلّ العمليات. يلزم التحقق من تطابقها قبل عرض الهامش.",
    "typed_income_overlap": "في الموسم إيراد مُدخل يدويًّا بجانب مبيعات حصاد لها إيصالات. قد يكون المبلغ نفسه، فلا يُعرض هامش. إن كان بيعًا آخر فسجّل له إيصالًا مستقلًا من شاشة الحصاد.",
    "book_expenses": "في دفتر المزرعة مصروفات لهذا الموسم لا تدخل في التكلفة. قد يتكرر بعضها في سجلّ العمليات، فلا يُعرض هامش قبل مراجعتها.",
    "unverified_income": "تحتاج مبيعات الموسم إلى مراجعة المصدر أو المزامنة قبل عرض الهامش.",
}


def _accounting_day(timezone):
    # A farm's civil entries and its completed costs share a single cut-off.
    # Older farms with no usable IANA zone retain their UTC reporting calendar.
    try:
        zone = ZoneInfo(timezone) if timezone else UTC
    except (ValueError, ZoneInfoNotFoundError):
        zone = UTC
    return datetime.now(zone).date()


@dataclass(frozen=True)
class SeasonIncome:
    currency: str | None
    amount: float | None = None
    source: str | None = None
    reason: str | None = None
    excluded_currencies: tuple[str, ...] = ()
    excluded_entries: tuple[dict, ...] = ()
    custody_review_pending: bool = False
    reversed_custody: bool = False
    as_of: date | None = None
    measured_yield_kg: float | None = None
    field_area_ha: float | None = None
    field_area_source: str | None = None

    async def costs(self, conn, tenant, season):
        budget, actual = await ledger_core.fetch_budget_and_actual(
            conn, tenant, season, self.currency, as_of=self.as_of
        )
        unpriced = await ledger_core.fetch_unpriced_work(
            conn, tenant, season, self.currency, as_of=self.as_of
        )
        return budget, actual, unpriced

    def with_costs(self, actuals, unpriced):
        if self.reason or (actuals and not any(unpriced)):
            return self
        return replace(self, amount=None, reason="incomplete_costs")

    def profitability(self, season_id, actuals, yield_quantity=None, unit=None):
        from core.farm_costing import compute_profitability

        if self.amount is None:
            return None
        # Legacy report query arguments are not evidence of physical production.
        # Only the sealed, immutable lot set can supply an actual unit-cost denominator.
        return compute_profitability(
            season_id,
            revenue=self.amount,
            cost_lines=actuals,
            yield_quantity=self.measured_yield_kg,
            unit="kg" if self.measured_yield_kg is not None else None,
            currency=self.currency,
        )

    def economic_state(self, season_id, summary, actuals, variances, unpriced):
        from core.farm_closed_loop import build_economic_state

        # Unpriced work in either currency scope, work priced in another currency (amounts are
        # never converted) or excluded book expenses prevents a recorded subtotal from
        # establishing a seasonal ratio.
        recorded_costs_complete = (
            bool(actuals)
            and not any(unpriced)
            and not summary.costs_in_other_currencies
            and not any(entry["entry_type"] == "expense" for entry in self.excluded_entries)
        )
        return build_economic_state(
            season_id,
            summary,
            area_ha=self.field_area_ha,
            profitability=self.profitability(season_id, actuals),
            variances=variances,
            recorded_costs_complete=recorded_costs_complete,
        )

    def verdict(self, state: dict) -> dict:
        """No profit or loss is stated while money of the season is outside the margin."""
        outside = any(e["entry_type"] in ("income", "expense") for e in self.excluded_entries)
        return {**state, "profitability_status": None} if outside else state

    @property
    def metadata(self):
        status = (
            {"reason": self.reason, "note_ar": _INCOME_NOTES[self.reason]}
            if self.reason
            else {"revenue_source": self.source}
        )
        return {
            **status,
            "farm_book": {"excluded": list(self.excluded_entries)},
            "excluded_currencies": list(self.excluded_currencies),
            "custody_review_pending": self.custody_review_pending,
            "reversed_custody": self.reversed_custody,
            "yield_evidence": {
                "source": "sealed_harvest_lots" if self.measured_yield_kg is not None else None,
                "quantity_kg": self.measured_yield_kg,
            },
        }

    def profit_metadata(self, yield_quantity, unit):
        """Disclose the legacy query inputs without ever using them as recorded evidence."""
        return {
            **self.metadata,
            "yield_query_ignored": yield_quantity is not None or unit is not None,
        }

    def economic_metadata(self, area_ha, yield_quantity, unit):
        return {
            **self.profit_metadata(yield_quantity, unit),
            "area_query_ignored": area_ha is not None,
            "area_evidence": {"source": self.field_area_source, "area_ha": self.field_area_ha},
        }


# The mobile book's "harvest_sale" is income on the sale date (cash or credit).
# A collection of credit is a payment, never new income. Refunds are append-only.
# There is no shared identity across the two ledgers. Never sum them or infer a match.
# Every other entry of the season, whatever field it names, is stated beside the margin.
_BOOK_SALES = """
    SELECT CASE WHEN e.entry_type='income' AND e.category='harvest_sale'
                  AND e.direction='inflow' AND e.farm_id=$3 AND e.field_id=$4
                 THEN 'farm_ledger_entries' ELSE 'book_excluded' END AS source,
           e.currency, sum(e.amount) AS amount,sum(e.amount)::text AS amount_text,
           e.entry_type,e.category,count(*) AS entries,
           bool_or(e.sync_status <> 'synced' OR e.occurred_on > $5::date
                   OR nullif(btrim(e.created_by),'') IS NULL OR e.settles_entry_id IS NOT NULL
                   OR e.currency !~ '^[A-Z]{3}$' OR r.entry_id IS NOT NULL) AS invalid,
           false AS overlap
      FROM farm_ledger_entries e
      LEFT JOIN farm_ledger_entries r ON r.tenant_id=e.tenant_id AND r.reverses_entry_id=e.entry_id
     WHERE e.tenant_id=$1::uuid AND e.season_id=$2
       AND e.reverses_entry_id IS NULL
       AND NOT (r.entry_id IS NOT NULL AND r.sync_status='synced'
            AND r.entry_type=e.entry_type AND r.amount=e.amount AND r.currency=e.currency
            AND r.season_id IS NOT DISTINCT FROM e.season_id
            AND r.farm_id IS NOT DISTINCT FROM e.farm_id AND r.field_id IS NOT DISTINCT FROM e.field_id
            AND r.occurred_on BETWEEN e.occurred_on AND $5::date)
     GROUP BY 1, e.currency, e.entry_type, e.category
"""
_OPERATIONAL_REVENUE = f"""
    SELECT 'farm_revenue_records' AS source, {ledger_core.currency_sql()} AS currency,
           sum(amount) AS amount, NULL::text AS amount_text,NULL::text AS entry_type,NULL::text AS category,count(*) AS entries,
           bool_or(revenue_date > CASE WHEN custody_event_id IS NULL THEN $5::date
                                     ELSE greatest($5::date,(now() AT TIME ZONE 'UTC')::date) END OR amount < 0 OR {ledger_core.currency_sql()} !~ '^[A-Z]{{3}}$'
                   OR (field_id IS NOT NULL AND $4::text IS NOT NULL AND field_id <> $4)) AS invalid,
           {ledger_core.TYPED_INCOME_OVERLAP_SQL} AS overlap
      FROM farm_revenue_records r
     WHERE tenant_id=$1::uuid AND season_id=$2 AND ($3::text IS NULL OR $3 <> '')
       AND harvest_reversal_ref IS NULL
     GROUP BY {ledger_core.currency_sql()}
"""


async def report_income(conn, user, season_id, requested=None, *, field_id=None):
    """One trusted seasonal revenue source. Missing or ambiguous evidence has no margin."""
    from core.authorization import Permission

    from api.farm_scope import allowed_on_stored_farm, require_server_farm_scope

    tenant = str(user.tenant_id)
    await require_server_farm_scope(conn, user)
    scope = await conn.fetchrow(
        """WITH scope AS (
           SELECT f.farm_id,s.field_id,to_regclass('farm_ledger_entries') IS NOT NULL AS has_book,
                  s.harvest_digest IS NOT NULL AS sealed,
                  CASE WHEN s.harvest_digest IS NOT NULL THEN (
                    SELECT sum(l.quantity_kg) FROM harvest_lots l
                     WHERE l.tenant_id=s.tenant_id AND l.season_id=s.season_id AND l.field_id=s.field_id
                  ) END AS measured_yield_kg,
                  CASE WHEN s.harvest_digest IS NOT NULL THEN s.harvest_field_area_ha
                       ELSE f.area_ha END AS field_area_ha
             FROM seasons s JOIN fields f USING(tenant_id,field_id)
            WHERE s.tenant_id=$1::uuid AND s.season_id=$2
              AND (s.harvest_digest IS NULL OR s.harvest_farm_id=f.farm_id)
            UNION ALL
           SELECT p.farm_id,NULL,to_regclass('farm_ledger_entries') IS NOT NULL,false,NULL::numeric,NULL::double precision
             FROM farm_season_projects p
            WHERE p.tenant_id=$1::uuid AND p.season_id=$2
              AND NOT EXISTS (SELECT 1 FROM seasons s WHERE s.tenant_id=p.tenant_id AND s.season_id=p.season_id)
           )
           SELECT scope.*, to_regclass('farms') IS NOT NULL AS has_farms,
                  EXISTS(SELECT 1 FROM farm_revenue_records r WHERE r.tenant_id=$1::uuid
                      AND r.season_id=$2 AND r.harvest_reversal_ref IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM farm_revenue_records newer
                         WHERE newer.tenant_id=r.tenant_id
                           AND newer.harvest_supersedes_line=r.harvest_receipt_line)
                  ) AS reversed_custody
             FROM scope""",
        tenant,
        season_id,
    )
    if not scope or (field_id is not None and field_id != scope["field_id"]):
        raise HTTPException(404, "season_not_found_for_tenant")
    farm = scope["farm_id"]
    if not allowed_on_stored_farm(user, Permission.ANALYTICS_VIEW, farm):
        raise HTTPException(403, "farm_access_denied")
    query = _OPERATIONAL_REVENUE
    if scope["has_book"]:
        query += " UNION ALL " + _BOOK_SALES
    timezone = None
    if farm and scope.get("has_farms"):
        timezone = await conn.fetchval(
            """SELECT to_jsonb(f)->>'timezone' FROM farms f
                WHERE f.tenant_id=$1::uuid AND f.farm_id=$2""",
            tenant,
            farm,
        )
    as_of = _accounting_day(timezone)
    all_rows = await conn.fetch(query, tenant, season_id, farm, scope["field_id"], as_of)
    rows = [r for r in all_rows if r["source"] != "book_excluded"]
    currencies = await conn.fetch(ledger_core.SEASON_CURRENCIES_SQL, tenant, season_id)
    codes = {
        c for row in [*currencies, *rows] if (c := ledger_core.normalize_currency(row["currency"]))
    }
    try:
        cur = ledger_core.resolve_report_currency(codes, requested)
    except ledger_core.MixedCurrencyError as exc:
        exc.farm_book = {"excluded": list(_excluded_book(all_rows, None))}
        raise
    pending = await conn.fetchval(
        """SELECT EXISTS (
              SELECT 1 FROM harvest_lots l JOIN custody_chain_events e USING(tenant_id,harvest_lot_id)
               WHERE l.tenant_id=$1::uuid AND l.season_id=$2 AND l.field_id=$3 AND e.event_type='sales'
                 AND NOT EXISTS (SELECT 1 FROM farm_revenue_records r
                   WHERE r.tenant_id=l.tenant_id AND r.season_id=l.season_id AND r.field_id=l.field_id
                     AND to_jsonb(r)->>'custody_event_id'=e.custody_event_id::text)
           )""",
        tenant,
        season_id,
        scope["field_id"],
    )
    # Existing manual reports must keep their historical coverage while unsealed.
    # A seal, however, commits the reviewer to resolving every custody sale.
    measured = scope.get("measured_yield_kg")
    # A seal without a finite, positive stored lot total cannot support a unit cost.
    measured = (
        float(measured) if measured is not None and isfinite(measured) and measured > 0 else None
    )
    # v333 freezes the full field area when a harvest is sealed. Do not recover a
    # missing historical snapshot from today's geometry (or the harvested sub-area).
    area = scope.get("field_area_ha")
    area = float(area) if area is not None and isfinite(area) and area > 0 else None
    result = SeasonIncome(
        cur,
        excluded_currencies=tuple(
            sorted((codes | {r["currency"] for r in all_rows if r["currency"]}) - {cur})
        ),
        excluded_entries=_excluded_book(all_rows, cur),
        custody_review_pending=bool(pending),
        reversed_custody=bool(scope.get("reversed_custody")),
        as_of=as_of,
        measured_yield_kg=measured,
        field_area_ha=area,
        field_area_source=(
            ("sealed_harvest_field_area" if scope.get("sealed") else "current_field_area")
            if area is not None
            else None
        ),
    )
    if pending and scope.get("sealed", True):
        return replace(result, reason="unpriced_custody")
    selected = [r for r in rows if r["currency"] == cur]
    if len({r["source"] for r in selected}) > 1:
        return replace(result, reason="revenue_overlap")
    if not selected:
        return replace(result, reason="missing_revenue")
    row = selected[0]
    # A typed row can be the total of the very sales that have receipts, and nothing ties the two.
    if row.get("overlap"):
        return replace(result, reason="typed_income_overlap")
    if row["invalid"] or not isfinite(row["amount"]):
        return replace(result, reason="unverified_income")
    # An expense in the book may repeat a row of the operations ledger and nothing links the two,
    # so it is neither added to the cost nor left out of a margin that looks complete.
    if any(e["entry_type"] == "expense" for e in result.excluded_entries):
        return replace(result, reason="book_expenses")
    return replace(result, amount=float(row["amount"]), source=row["source"])


def _excluded_book(rows, cur):
    """Report side amounts without adding expenses, subsidies or credit payments to sale income."""
    return tuple(
        {
            "currency": r["currency"],
            "entry_type": r.get("entry_type"),
            "category": r.get("category"),
            "entries": r.get("entries"),
            "amount": r.get("amount_text") or str(r["amount"]),
            "reason": "other_currency" if r["currency"] != cur else "outside_harvest_sales",
        }
        for r in rows
        if r["source"] == "book_excluded"
        or (r["source"] == "farm_ledger_entries" and r["currency"] != cur)
    )


# ── Nursery batches ─────────────────────────────────────────────────────────────────────────
# One immutable event per revision holds the command and the state after it. Sowing also deducts
# the seed lot, and every command takes the ledger's own idempotency key, in the one transaction
# of ``platform_runtime.tenant_connection``. The client chooses neither the actor, the tenant, the
# clock nor the state. The rules themselves are in ``shared.nursery``.

_NOT_VOIDED = """NOT EXISTS (SELECT 1 FROM nursery_events v WHERE v.tenant_id=e.tenant_id
                      AND v.kind='void_line' AND v.payload->>'line_ref'=e.payload->>'source_ref')"""


def nursery_enabled() -> bool:
    return is_enabled("FEATURE_NURSERY", os.getenv("FEATURE_NURSERY", ""))


def _nursery_permission(kind):
    if kind in nursery.REVIEW:
        return Permission.DECISION_APPROVE
    if kind in nursery.FINANCE:
        return Permission.FINANCE_MANAGE
    if kind in nursery.IN_THE_FIELD:
        return Permission.FIELD_EDIT
    return Permission.INVENTORY_MANAGE


async def _nursery_farm(conn, user, farm, permission, *, write):
    """The farm's time zone, once the caller may act on it.

    Writers take turns on the farm: trays, defects and dispatches cross its batches. An advisory
    lock, since a lock on the farm's row would hold up everybody who adds a field to it.
    """
    await require_server_farm_scope(conn, user)
    if not allowed_on_server_farm(user, permission, farm):
        raise HTTPException(403, "nursery_access_denied")
    if write:
        await take_lock(
            conn,
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 3))",
            f"nursery:{user.tenant_id}:{farm}",
        )
    row = await conn.fetchrow(
        "SELECT timezone FROM farms WHERE tenant_id=$1::uuid AND farm_id=$2",
        str(user.tenant_id),
        farm,
    )
    if row is None:
        raise HTTPException(404, "nursery_farm_not_found")
    return row["timezone"]


def _nursery_receipt(batch, revision, request_id):
    return {
        "batch_id": batch,
        "revision": revision,
        "request_id": str(request_id),
        "persisted": True,
    }


async def _latest_nursery(conn, scope):
    row = await conn.fetchrow(
        """SELECT revision, snapshot FROM nursery_events
           WHERE tenant_id=$1::uuid AND farm_id=$2 AND batch_id=$3
           ORDER BY revision DESC LIMIT 1""",
        *scope,
    )
    if row:
        return row["revision"], json.loads(row["snapshot"])
    return 0, dict(zip(("tenant_id", "farm_id", "batch_id"), scope, strict=True))


async def _hydrate_tray(conn, scope, state, tray_id):
    # Read the last move across batches, including retirement and sanitization.
    item = await conn.fetchval(
        """SELECT snapshot->'trays'->($3::text) FROM nursery_events
           WHERE tenant_id=$1::uuid AND farm_id=$2
             AND payload ? 'tray_id' AND payload->>'tray_id'=$3
           ORDER BY event_id DESC LIMIT 1""",
        *scope[:2],
        tray_id,
    )
    if item:
        state.setdefault("trays", {})[tray_id] = json.loads(item)


async def _nursery_controls(conn, scope, state, at):
    """The farm's open defects, withdrawn certificates and overdue checks for this batch."""
    defects = await conn.fetch(
        """SELECT payload->>'task' AS task,
                  max(recorded_at) FILTER (WHERE payload->>'action'='damage') AS damaged,
                  max(recorded_at) FILTER (WHERE payload->>'action'='repair') AS repaired
           FROM nursery_events WHERE tenant_id=$1::uuid AND farm_id=$2 AND kind='maintenance'
           GROUP BY batch_id, payload->>'task'""",
        *scope[:2],
    )
    gaps = ["farm_damage"] if nursery.farm_defects(defects, state) else []
    if await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM nursery_events
              WHERE tenant_id=$1::uuid AND snapshot->>'inventory_batch_id'=$2 AND kind='withdraw_seed_certificate'
              AND payload->>'certificate_ref'=$3)""",
        scope[0],
        state["inventory_batch_id"],
        state["certificate_ref"],
    ):
        gaps.append("seed_certificate_withdrawn")
    if date.fromisoformat(state["certificate_expiry"]) < lifecycle.local_day(state, at):
        gaps.append("seed_certificate_expired")
    if state.get("calibrations"):
        revoked = await conn.fetch(
            """SELECT DISTINCT payload->>'certificate_id' AS cert FROM nursery_events
               WHERE tenant_id=$1::uuid AND farm_id=$2 AND kind='revoke_calibration'
                 AND payload->>'certificate_id'=ANY($3::text[])""",
            *scope[:2],
            list(state["calibrations"]),
        )
        for row in revoked:
            state["calibrations"][row["cert"]]["status"] = "revoked"
    gaps.extend(measurements.release_gaps(state, at))
    if (
        state.get("review")
        and state.get("released")
        and at >= datetime.fromisoformat(state["review"]["valid_until"])
    ):
        gaps.append("inspection_required")
    if gaps:
        state["released"] = 0
    return sorted(set(gaps))


async def _check_seed_certificate(conn, tenant, body, batch):
    # The caller already holds the tenant/lot lock. Serialize a certificate's
    # first use on different lots too. A new review can change the grade,
    # never the lot's identity. Quantities and sowing receipts vary by batch.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 1))",
        f"nursery:{tenant}:{body.certificate_ref}",
    )
    receipt = {key: batch[key] for key in ("item_id", "unit", "supplier", "batch_code")}
    receipt["expiry_date"] = batch["expiry_date"].isoformat()
    lot = {"crop_id": body.crop_id, "variety_id": body.variety_id, "inventory_receipt": receipt}
    certificate = body.model_dump(mode="json", exclude={"quantity", "evidence_ref"})
    if await conn.fetchval(
        """SELECT EXISTS (
               SELECT 1 FROM nursery_events
               WHERE tenant_id=$1::uuid AND kind='sow'
                 AND ((payload->>'inventory_batch_id'=$2 AND NOT snapshot @> $3::jsonb)
                   OR (payload->>'certificate_ref'=$4 AND NOT payload @> $5::jsonb))
           )""",
        tenant,
        body.inventory_batch_id,
        json.dumps(lot),
        body.certificate_ref,
        json.dumps(certificate, allow_nan=False),
    ):
        raise HTTPException(409, "seed_certificate_conflict")


async def _seed_stock(conn, scope, body, state, at, key):
    sowing_day = lifecycle.local_day(state, at)
    batch = await conn.fetchrow(
        """SELECT b.item_id, b.batch_code, b.supplier, b.expiry_date, coalesce(b.unit,i.unit) AS unit
           FROM inventory_batches b JOIN inventory_items i ON i.item_id=b.item_id AND i.tenant_id=b.tenant_id
           WHERE b.tenant_id=$1::uuid AND b.batch_id=$2 AND i.category='seed'
           AND b.received_at <= $3 AND b.expiry_date >= $3
           AND btrim(b.supplier) <> '' AND btrim(b.batch_code) <> ''
           FOR UPDATE OF b FOR SHARE OF i""",
        scope[0],
        body.inventory_batch_id,
        sowing_day,
    )
    if not batch or batch["unit"] not in {"unit", "seed", "seeds"}:
        raise HTTPException(409, "verified_counted_seed_lot_required")
    await _check_seed_certificate(conn, scope[0], body, batch)
    line = ledger_core.InventoryDeductionLine(
        body.inventory_batch_id, batch["item_id"], batch["unit"], Decimal(body.quantity)
    )
    try:
        (receipt,) = await ledger_core.apply_inventory_deduction(
            conn, tenant_id=scope[0], operation_id=str(key), operation_date=sowing_day, plan=[line]
        )
    except ledger_core.InventoryDeductionRefused as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    return dict(
        receipt,
        batch_code=batch["batch_code"],
        supplier=batch["supplier"],
        expiry_date=batch["expiry_date"].isoformat(),
    )


async def _planting_record(conn, scope, planting, *, lock):
    """What the field's own completed activity says of this planting now, or None.

    It is an existing field activity, never another consumption of the original stock. Only a
    whole count of this batch's seedlings is accepted.
    """
    row = await conn.fetchrow(
        """SELECT a.version,a.details,a.input_journal,a.performed_on
           FROM activities a JOIN fields f USING(tenant_id,field_id)
           JOIN seasons s ON s.tenant_id=a.tenant_id AND s.field_id=a.field_id AND s.season_id=a.season_id
           WHERE a.tenant_id=$1::uuid AND f.farm_id=$2 AND a.activity_id=$3
             AND a.field_id=$4 AND a.season_id=$5 AND a.status='done' AND a.activity_type='planting'
        """
        + ("FOR SHARE OF a" if lock else ""),
        *scope[:2],
        planting["evidence_ref"],
        planting["field_id"],
        planting["season_id"],
    )
    if not row or row["performed_on"] is None:
        return None
    details, journal = json.loads(row["details"]), json.loads(row["input_journal"])
    if not isinstance(details, dict) or type(details.get("quantity")) not in (int, float):
        return None
    count = details["quantity"]
    if (
        not isfinite(count)
        or count != int(count)
        or count <= 0
        or details.get("unit") != "seedlings"
        or details.get("nursery_batch_id") != scope[2]
        or details.get("inventory_batch_id")
        or any(item.get("inventory_batch_id") for item in journal if isinstance(item, dict))
    ):
        return None
    return {
        "quantity": int(count),
        "performed_on": row["performed_on"].isoformat(),
        "activity_version": row["version"],
    }


async def _changed_plantings(conn, scope, plantings, *, lock) -> bool:
    for planting in plantings:
        record = await _planting_record(conn, scope, planting, lock=lock)
        if not nursery.same_planting(planting, record):
            return True
    return False


async def _lock_expenses(conn, tenant, refs):
    """Farms share an expense, so whoever changes its shares or relies on them waits for the others."""
    for ref in sorted(set(refs)):
        await take_lock(
            conn, "SELECT pg_advisory_xact_lock(hashtextextended($1, 2))", f"nursery:{tenant}:{ref}"
        )


async def _shared_expense_left(conn, tenant, line, *, adding=False):
    """What is left of one documented expense, over every farm of the tenant it is shared by."""
    if adding:
        # One invoice is charged whole or in shares, not both.
        other = "source_ref" if line.get("pool_ref") else "pool_ref"
        if await conn.fetchval(
            f"""SELECT EXISTS (SELECT 1 FROM nursery_events e
                  WHERE e.tenant_id=$1::uuid AND e.kind='cost' AND {_NOT_VOIDED}
                    AND e.payload->>'{other}'=$2
                    AND (e.payload ? 'pool_ref') = $3)""",
            tenant,
            line.get("pool_ref") or line["source_ref"],
            not line.get("pool_ref"),
        ):
            raise HTTPException(409, "expense_already_charged")
        if not line.get("pool_ref"):
            return None
    rows = await conn.fetch(
        f"""SELECT e.payload FROM nursery_events e
            WHERE e.tenant_id=$1::uuid AND e.kind='cost' AND e.payload->>'pool_ref'=$2
              AND {_NOT_VOIDED}""",
        tenant,
        line["pool_ref"],
    )
    charges = [json.loads(row["payload"]) for row in rows]
    if adding:
        charges.append(line)
    try:
        return economics.unallocated(line, charges)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


async def _shared_expenses(conn, tenant, state):
    shared = {
        line["pool_ref"]: line
        for line in state.get("economics", {}).get("costs", [])
        if line.get("pool_ref")
    }
    return {
        ref: str(await _shared_expense_left(conn, tenant, line)) for ref, line in shared.items()
    }


async def append_nursery(conn, user, req: NurseryCommand, idem, *, deduct):
    """Record one command of a nursery batch, in the caller's tenant transaction."""
    if not idem:
        raise HTTPException(428, "nursery_idempotency_key_required")
    key = uuid.UUID(idem)
    owner = nursery.OWNERS.get(req.kind)
    if owner is None:
        raise HTTPException(422, "unknown_nursery_command")
    try:
        body = owner.COMMANDS[req.kind].model_validate(req.body)
    except ValidationError as exc:
        raise HTTPException(422, "invalid_nursery_payload") from exc
    actor = str(user.user_id)
    scope = (str(user.tenant_id), req.farm_id, req.nursery_batch_id)
    zone = await _nursery_farm(conn, user, scope[1], _nursery_permission(req.kind), write=True)
    raw = body.model_dump(mode="json", exclude_none=True)

    # Reserve the same key as every other farm operation in this transaction.
    async def persist():
        return await _record_nursery(conn, scope, actor, req, key, owner, body, raw, deduct, zone)

    return await _idempotent(
        CommandStore(None, conn=conn),
        str(key),
        persist,
        command_type="farm_ledger.nursery.append",
        actor_id=actor,
        tenant_id=scope[0],
        payload={"batch_id": scope[2]},
        request_digest=digest([scope, actor, req.expected_revision, req.kind, raw]),
    )


async def _recorded_before(conn, scope, actor, req, key, raw):
    previous = await conn.fetchrow(
        """SELECT actor_id,farm_id,batch_id,revision,kind,payload FROM nursery_events
           WHERE tenant_id=$1::uuid AND request_id=$2""",
        scope[0],
        key,
    )
    if previous and (
        previous["actor_id"],
        previous["farm_id"],
        previous["batch_id"],
        previous["revision"],
        previous["kind"],
        json.loads(previous["payload"]),
    ) != (actor, *scope[1:], req.expected_revision + 1, req.kind, raw):
        raise HTTPException(409, "nursery_idempotency_conflict")
    return previous


async def _nursery_preconditions(conn, scope, state, req, body, raw, actor, at):
    """What the other batches, the lot, the expense and the field say before the command."""
    kind = req.kind
    if kind.startswith("tray_"):
        await _hydrate_tray(conn, scope, state, body.tray_id)
    if kind in nursery.ON_THE_LOT:
        lot = body.inventory_batch_id if kind == "sow" else state["inventory_batch_id"]
        await take_lock(
            conn,
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            f"nursery:{scope[0]}:{lot}",
        )
    if kind in {"release", "dispatch", "clear_hold"}:
        if kind != "dispatch":
            state["released"] = 0
        if gaps := await _nursery_controls(conn, scope, state, at):
            raise HTTPException(409, {"reason": "nursery_inspection_incomplete", "gaps": gaps})
        if kind != "dispatch" and not nursery.independent(state, actor):
            raise HTTPException(409, "independent_review_required")
    if kind in {"sale", "free"}:
        # Plants are not handed to others on a hold or on withdrawn evidence. What was already
        # delivered can still be kept by its grower, planted and closed.
        if state.get("hold"):
            raise HTTPException(409, "batch_on_hold")
        gaps = await _nursery_controls(conn, scope, state, at)
        if "seed_certificate_withdrawn" in gaps or any(
            state["calibrations"][row["certificate_id"]]["status"] == "revoked"
            for row in state.get("measurements", {}).values()
        ):
            raise HTTPException(409, "withdrawn_evidence")
    if kind in {"cost", "void_line", "close"}:
        lines = state.get("economics", {}).get("costs", [])
        if kind == "cost":
            lines = [raw]
        elif kind == "void_line":
            lines = [line for line in lines if line["source_ref"] == body.line_ref]
        await _lock_expenses(
            conn, scope[0], [line.get("pool_ref") or line["source_ref"] for line in lines]
        )
    if kind == "cost":
        await _shared_expense_left(conn, scope[0], raw, adding=True)
    if kind == "close" and any(
        Decimal(left) for left in (await _shared_expenses(conn, scope[0], state)).values()
    ):
        raise HTTPException(409, "shared_expense_unallocated")
    plantings = state.get("plantings", {})
    concerned = []
    if kind == "census":
        concerned = [p for ref, p in plantings.items() if ref == body.planting_id]
    if kind == "transplant":
        concerned = [
            p
            for ref, p in plantings.items()
            if p["shipment_id"] == body.shipment_id or ref == body.replacement_for
        ]
    if await _changed_plantings(conn, scope, concerned, lock=True):
        raise HTTPException(409, "planting_evidence_changed")


async def _record_nursery(conn, scope, actor, req, key, owner, body, raw, deduct, zone):
    if previous := await _recorded_before(conn, scope, actor, req, key, raw):
        return _nursery_receipt(scope[2], previous["revision"], key)
    revision, state = await _latest_nursery(conn, scope)
    if req.expected_revision != revision:
        raise HTTPException(409, "nursery_revision_conflict")
    at = (await conn.fetchval("SELECT clock_timestamp()")).astimezone(UTC)
    if req.kind != "sow" and revision == 0:
        raise HTTPException(409, "sow_first")
    if req.kind == "sow" and not deduct:
        raise HTTPException(409, "inventory_deduction_disabled")
    state["timezone"] = zone
    await _nursery_preconditions(conn, scope, state, req, body, raw, actor, at)
    corrected = {}
    if req.kind == "reconcile_planting":
        planting = state.get("plantings", {}).get(body.planting_id)
        corrected["record"] = planting and await _planting_record(conn, scope, planting, lock=True)
    try:
        owner.apply(state, req.kind, body, actor, at, **corrected)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

    if req.kind in {"release", "clear_hold"}:
        state["review"] = {
            "checklist": "NUR-11.v1",
            "revision": revision,
            "at": at.isoformat(),
            "reviewer": actor,
            "evidence_ref": body.evidence_ref,
            "valid_until": (at + measurements.FRESHNESS).isoformat(),
        }
    if req.kind == "sow":
        if "seed_certificate_withdrawn" in await _nursery_controls(conn, scope, state, at):
            raise HTTPException(409, "seed_certificate_withdrawn")
        state["inventory_receipt"] = await _seed_stock(conn, scope, body, state, at, key)
    if req.kind in {"transplant", "reconcile_planting"}:
        planting = state["plantings"][body.planting_id]
        if req.kind == "transplant":
            record = await _planting_record(conn, scope, planting, lock=True)
            if not record or record["quantity"] != planting["quantity"]:
                raise HTTPException(409, "planting_evidence_mismatch")
            planting.update(record)
        try:
            lifecycle.validate_planting_dates(
                state, planting["shipment_id"], lifecycle.local_day(state, at)
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    inserted = await conn.fetchval(
        """INSERT INTO nursery_events (tenant_id,farm_id,batch_id,revision,request_id,
                 actor_id,recorded_at,kind,payload,snapshot)
           VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb)
           ON CONFLICT DO NOTHING RETURNING revision""",
        *scope,
        revision + 1,
        key,
        actor,
        at,
        req.kind,
        json.dumps(raw, allow_nan=False),
        json.dumps(state, allow_nan=False),
    )
    # A conflict must abort the whole tenant transaction, including a sow deduction.
    if not inserted:
        raise HTTPException(409, "nursery_duplicate_reference")
    return _nursery_receipt(scope[2], inserted, key)


async def read_nursery(conn, user, farm, batch, compare_to=None):
    """One batch: its state, what stands in its way, its evidence and, for finance, its costs."""
    if not farm or not batch:
        raise HTTPException(422, "farm_and_nursery_batch_required")
    zone = await _nursery_farm(conn, user, farm, Permission.INVENTORY_VIEW, write=False)
    finance = allowed_on_server_farm(user, Permission.FINANCE_MANAGE, farm)
    if compare_to and not finance:
        raise HTTPException(403, "nursery_finance_permission_required")
    scope = (str(user.tenant_id), farm, batch)
    revision, state = await _latest_nursery(conn, scope)
    if not revision:
        raise HTTPException(404, "nursery_batch_not_found")
    state["timezone"] = zone
    at = (await conn.fetchval("SELECT clock_timestamp()")).astimezone(UTC)
    gaps = await _nursery_controls(conn, scope, state, at)
    moved = await _changed_plantings(conn, scope, state.get("plantings", {}).values(), lock=False)
    if moved:
        gaps = sorted({*gaps, "planting_evidence_changed"})
    metrics = economics.metrics(state) if finance else None
    result = {
        "revision": revision,
        "state": state,
        "gaps": gaps,
        "advice": advice(state, at, gaps, metrics),
    }
    if finance:
        if moved:  # a survival counted on a planting that is no longer recorded so
            metrics["cost_per_established"] = None
        result["metrics"] = metrics
        result["unallocated_expenses"] = await _shared_expenses(conn, scope[0], state)
    else:
        state.pop("economics", None)
    if compare_to:
        other = (*scope[:2], compare_to)
        other_revision, baseline = await _latest_nursery(conn, other)
        if not other_revision:
            raise HTTPException(404, "nursery_batch_not_found")
        if moved or await _changed_plantings(
            conn, other, baseline.get("plantings", {}).values(), lock=False
        ):
            raise HTTPException(409, "planting_evidence_changed")
        try:
            result["comparison"] = economics.compare(baseline, state)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        result["baseline_revision"] = other_revision
    return result


def _request_digest(req) -> str:
    """بصمةُ الحمولة الكاملة (JSON مرتَّب) — تُميِّز الإعادةَ الصادقة عن إعادة استعمال المفتاح."""
    # Without a task link the digest matches receipts created before the optional task_id.
    payload = req.model_dump(mode="json", exclude={"task_id"} if req.task_id is None else None)
    for row in payload["inputs"]:  # likewise for inputs naming no inventory batch (F-D11)
        if row.get("inventory_batch_id") is None:
            row.pop("inventory_batch_id", None)
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def nursery_or_operation(value, handler):
    """The operations route takes a nursery command too, and only while that ledger is on.

    With the ledger off nothing here looks at the body, so every answer stays as it was.
    """
    if isinstance(value, dict) and "commercial" in value:
        # Legacy operation payloads ignore extras. Never let a malformed commercial
        # command fall through to a regular write, even if it supplies both shapes.
        return CommercialCommand.model_validate(value)
    if not nursery_enabled() or not isinstance(value, dict) or "nursery_batch_id" not in value:
        return handler(value)
    try:
        return NurseryCommand.model_validate(value)
    except ValidationError as exc:
        raise HTTPException(422, "invalid_nursery_command") from exc


nursery_command = WrapValidator(nursery_or_operation)


class _GridFactor(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    source: str = Field(pattern=r"^\S.*$")
    valid_from: date
    valid_through: date
    kg_co2e_per_kwh: float = Field(ge=0)


class _PumpReading(BaseModel):
    """Attested cumulative pump and grid registers for exactly one withdrawal bundle."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    field_id: str
    season_id: str
    meter_ref: str
    device_ref: str = Field(pattern=r"^\S.*$")
    starts_on: date
    ends_on: date
    start_kwh: float = Field(ge=0)
    end_kwh: float = Field(ge=0)
    grid_start_kwh: float = Field(ge=0)
    grid_end_kwh: float = Field(ge=0)
    factor_ref: str | None = None
    task_id: UUID | None = None


class _EmissionActivity(BaseModel):
    """One recorded diesel combustion or applied nitrogen quantity with a sourced factor."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    evidence_id: UUID
    task_id: UUID
    field_id: str
    season_id: str
    occurred_on: date
    kind: Literal["diesel", "fertilizer"]
    unit: Literal["L", "kg_N"]
    quantity: float = Field(ge=0)
    factor_ref: UUID
    source: str = Field(pattern=r"^\S.*$")
    valid_from: date
    valid_through: date
    kg_co2e_per_unit: float = Field(gt=0)


class _PumpRegistry(BaseModel):
    _source_pin: str | None = PrivateAttr(default=None)
    model_config = ConfigDict(strict=True, extra="forbid")
    tenant_id: UUID
    farm_id: str
    revision: str = Field(pattern=r"^[^\s\p{Cc}][^\p{Cc}]*$")
    factors: dict[str, _GridFactor]
    readings: dict[str, _PumpReading]
    activities: list[_EmissionActivity] = Field(default_factory=list)


def _pinned_registry(tenant_id, farm_id, *, required):
    """Deployment pins the registry bytes. No activity or factor comes from a request."""
    raw = os.getenv("SAHOOL_EXTENSION_PUMP_JSON", "")
    pin = hashlib.sha256(raw.encode()).hexdigest()
    if not required and not raw and not os.getenv("SAHOOL_EXTENSION_PUMP_SHA256"):
        return None
    if not raw or pin != os.getenv("SAHOOL_EXTENSION_PUMP_SHA256"):
        raise ValueError("pinned_pump_registry_required")
    try:
        document = json.loads(raw, object_pairs_hook=_unique_pairs)
        registries = TypeAdapter(list[_PumpRegistry]).validate_json(json.dumps(document))
    except ValueError:
        raise ValueError("invalid_pump_registry") from None
    tenant = [r for r in registries if r.tenant_id == UUID(str(tenant_id))]
    scopes = [r for r in tenant if r.farm_id == farm_id]
    if not scopes and not required:
        return None
    if len(scopes) != 1:
        raise ValueError("unique_pump_registry_required")
    evidence, factors = set(), {}
    for registry in tenant:
        for a in registry.activities:
            factor = (a.kind, a.unit, a.kg_co2e_per_unit, a.source, a.valid_from, a.valid_through)
            if (
                a.evidence_id in evidence
                or a.unit != {"diesel": "L", "fertilizer": "kg_N"}[a.kind]
                or not a.valid_from <= a.occurred_on <= a.valid_through
                or factors.setdefault(a.factor_ref, factor) != factor
            ):
                raise ValueError("invalid_activity_evidence")
            evidence.add(a.evidence_id)
    scopes[0]._source_pin = pin
    return scopes[0]


def _pump_evidence(rows, registry, *, windows=None, meter_spans=None, recorded_sha256=None):
    measured = [row for row in rows if row.energy_ref or row.factor_ref]
    if not measured:
        return None
    seen = set()
    for row in measured:
        period = windows[(row.field_id, row.season_id)] if windows is not None else None
        zone = ZoneInfo(period["timezone"]) if period is not None else UTC
        reading = registry.readings.get(row.energy_ref)
        if not (
            reading
            and row.meter_ref
            and row.metered_m3 is not None
            and reading.meter_ref == row.meter_ref
            and reading.field_id == row.field_id
            and reading.season_id == row.season_id
            and reading.starts_on <= reading.ends_on <= row.observed_at.astimezone(zone).date()
            and reading.factor_ref == row.factor_ref
            and row.energy_kwh is not None
            and row.grid_pumping_kwh is not None
        ):
            raise ValueError("pump_scope_mismatch")
        if period is not None:
            if (
                not period["sowing_date"]
                <= reading.starts_on
                <= reading.ends_on
                <= period["season_end"]
            ):
                raise ValueError("pump_outside_season")
            span = (meter_spans or {}).get((row.field_id, row.season_id))
            if not span or tuple(t.astimezone(zone).date() for t in span) != (
                reading.starts_on,
                reading.ends_on,
            ):
                raise ValueError("pump_meter_window_mismatch")
        identity = (reading.device_ref, reading.starts_on, reading.ends_on)
        total = reading.end_kwh - reading.start_kwh
        grid = reading.grid_end_kwh - reading.grid_start_kwh
        if not (
            not any(
                device == reading.device_ref
                and start <= reading.ends_on
                and reading.starts_on <= end
                for device, start, end in seen
            )
            and 0 <= grid <= total
            and math.isclose(total, row.energy_kwh, rel_tol=1e-12)
            and math.isclose(grid, row.grid_pumping_kwh, rel_tol=1e-12)
        ):
            raise ValueError("pump_register_mismatch")
        seen.add(identity)
        if row.factor_ref:
            factor = registry.factors.get(row.factor_ref)
            if not (
                factor
                and factor.valid_from <= reading.starts_on
                and reading.ends_on <= factor.valid_through
                and row.grid_kg_co2e_per_kwh == factor.kg_co2e_per_kwh
            ):
                raise ValueError("grid_factor_mismatch")
    # Pin the complete input above, but only record evidence used by this study.
    scoped = registry.model_dump(
        mode="json",
        exclude={
            "readings": {k: {"task_id"} for k, v in registry.readings.items() if v.task_id is None}
        },
        include={
            "tenant_id": True,
            "farm_id": True,
            "revision": True,
            "readings": {r.energy_ref for r in measured},
            "factors": {r.factor_ref for r in measured if r.factor_ref},
        },
    )
    digest = hashlib.sha256(
        json.dumps(scoped, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    # R9 pinned the complete document. Replay only the exact pin verified above,
    # after all current checks. New receipts always use the study-specific digest.
    if recorded_sha256 is not None and recorded_sha256 == registry._source_pin:
        digest = registry._source_pin
    return {"revision": registry.revision, "sha256": digest, "matched_readings": len(measured)}


def _task_emissions(registry, row, task, period, cutoff, pump):
    """Only explicitly attributed activity counts. Missing components stay unknown."""
    if not registry:
        return None
    selected = sorted(
        (a for a in registry.activities if a.task_id == task), key=lambda a: a.evidence_id
    )
    amounts = {"diesel": [], "fertilizer": []}
    for a in selected:
        if (
            a.field_id != row.field_id
            or a.season_id != row.season_id
            or not period["sowing_date"] <= a.occurred_on <= min(period["season_end"], cutoff)
        ):
            raise ValueError("activity_scope_mismatch")
        kg = a.quantity * a.kg_co2e_per_unit
        # A recorded zero is evidence. A positive product rounded down to zero is not.
        if a.quantity > 0 and kg == 0:
            raise ValueError("invalid_emissions_total")
        amounts[a.kind].append(kg)
    grid = None
    reading = registry.readings.get(row.energy_ref)
    if reading and reading.task_id == task and row.factor_ref:
        grid = row.grid_pumping_kwh * row.grid_kg_co2e_per_kwh
    if not selected and grid is None:
        return None
    components = {
        f"{kind}_kg_co2e": sum(values) if values else None for kind, values in amounts.items()
    }
    components["grid_kg_co2e"] = grid
    total = sum(x for x in components.values() if x is not None)
    if not math.isfinite(total):
        raise ValueError("invalid_emissions_total")
    scoped = [
        str(registry.tenant_id),
        registry.farm_id,
        registry.revision,
        [a.model_dump(mode="json") for a in selected],
        pump["sha256"] if grid is not None else None,
    ]
    return {
        **components,
        "basis": "recorded_activities_only",
        "covered_total_kg_co2e": total,
        "matched_activities": len(selected),
        "sha256": hashlib.sha256(
            json.dumps(scoped, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    }


async def owner_economics(
    conn, study, farm_id, task_id, now, *, windows, meter_spans=None, recorded_pump_sha256=None
):
    """Task bookings only. Payments settle existing amounts and are never additional costs."""
    row = study.current
    rows = (study.baseline, study.control_baseline, row, study.control)
    periods = {(r.field_id, r.season_id): window for r, window in zip(rows, windows, strict=True)}
    cutoff = min(now, row.observed_at).astimezone(ZoneInfo(windows[2]["timezone"])).date()
    registry = _pinned_registry(
        row.tenant_id, farm_id, required=any(r.energy_ref or r.factor_ref for r in rows)
    )
    pump = _pump_evidence(
        rows,
        registry,
        windows=periods,
        meter_spans=meter_spans,
        recorded_sha256=recorded_pump_sha256,
    )
    emissions = _task_emissions(registry, row, UUID(str(task_id)), windows[2], cutoff, pump)
    entries = await conn.fetch(
        f"""SELECT e.currency,
            sum(e.amount) FILTER (WHERE e.entry_type='income') AS income,
            sum(e.amount) FILTER (WHERE e.entry_type='expense') AS cost,
            encode(sha256(convert_to(jsonb_agg(jsonb_build_array(
                e.entry_id, e.request_digest, e.entry_type, e.amount, e.occurred_on)
                ORDER BY e.entry_id COLLATE "C")::text,'UTF8')), 'hex') AS digest
            FROM farm_ledger_entries e {BOOK_ENTRY_LINK_JOIN}
            WHERE e.tenant_id=$1::uuid AND e.farm_id=$2 AND {BOOK_ENTRY_FIELD}=$3
              AND e.season_id=$4 AND {BOOK_ENTRY_TASK}=$5::uuid
              AND e.occurred_on BETWEEN $7::date AND $6::date AND e.entry_type IN ('income','expense')
              AND e.sync_status='synced' AND e.reverses_entry_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM farm_ledger_entries r
                  WHERE r.tenant_id=e.tenant_id AND r.reverses_entry_id=e.entry_id
                    AND r.sync_status='synced'
                    AND r.occurred_on BETWEEN e.occurred_on AND $6::date)
            GROUP BY e.currency ORDER BY e.currency""",
        UUID(str(row.tenant_id)),
        farm_id,
        row.field_id,
        row.season_id,
        UUID(str(task_id)),
        cutoff,
        windows[2]["sowing_date"],
    )
    if not entries and not pump and not emissions:
        raise ValueError("owner_evidence_required")
    bookings = []
    for entry in entries:
        income, cost = entry["income"], entry["cost"]
        # Never collapse currencies or treat absent bookings as zero. Preserve decimal precision.
        margin = income - cost if income is not None and cost is not None else None
        bookings.append(
            {
                "currency": entry["currency"],
                "income": str(income) if income is not None else None,
                "cost": str(cost) if cost is not None else None,
                "booked_margin": str(margin) if margin is not None else None,
                "booked_return_on_cost_pct": f"{margin * 100 / cost:.4f}"
                if margin is not None and cost > 0
                else None,
                "entries_sha256": entry["digest"],
            }
        )
    return {
        "task_bookings": bookings,
        "pump_registry": pump,
        "causal_attribution": False,
        **({"emissions": emissions} if emissions else {}),
    }


# Farm-level commercial records share the ledger's idempotent command boundary.
# The auth subject is the farmer identity. Cooperative and factory identifiers
# are tenant records supplied by the owner, never cross-tenant access grants.
_Party = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[\w.:-]+$")]
_Evidence = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S+$")]


class _Document(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    evidence_ref: _Evidence

    @field_validator("valid_from", "valid_until", mode="before", check_fields=False)
    @classmethod
    def calendar_day(cls, value):
        if type(value) is date:
            return value
        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
            raise ValueError("commercial_calendar_day_required")
        return value


class _Term(_Document):
    valid_from: date
    valid_until: date

    @model_validator(mode="after")
    def ordered(self):
        if self.valid_until < self.valid_from:
            raise ValueError("invalid_commercial_term")
        return self


class CooperativeMembership(_Term):
    kind: Literal["membership"]
    farmer_id: _Party
    cooperative_id: _Party


class FactorySupply(_Term):
    kind: Literal["supply"]
    membership_id: UUID
    factory_id: _Party
    crop: str = Field(min_length=1, max_length=50, pattern=r"^\S.*$")


class BrandEntitlement(_Term):
    kind: Literal["brand_entitlement"]
    supply_id: UUID
    harvest_lot_id: str = Field(min_length=1, max_length=50)
    brand_id: _Party
    brand_name: str = Field(min_length=1, max_length=100, pattern=r"^\S[^\x00-\x1f]*$")
    brand_owner: Literal["farmer", "cooperative", "factory"]


class FinanceReferral(_Document):
    kind: Literal["finance_referral"]
    membership_id: UUID
    provider_id: _Party
    purpose: Literal["inputs", "equipment", "working_capital"]
    consent: bool = Field(strict=True)
    valid_until: date

    @model_validator(mode="after")
    def consent_required(self):
        if not self.consent:
            raise ValueError("farmer_consent_required")
        return self


class WithdrawReferral(_Document):
    kind: Literal["withdraw_referral"]
    referral_id: UUID


class CommercialCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    farm_id: str = Field(min_length=1, max_length=50)
    commercial: Annotated[
        CooperativeMembership
        | FactorySupply
        | BrandEntitlement
        | FinanceReferral
        | WithdrawReferral,
        Field(discriminator="kind"),
    ]


async def _commercial_scope(conn, user, farm, permission):
    await require_server_farm_scope(conn, user)
    if not farm or not allowed_on_server_farm(user, permission, farm):
        raise HTTPException(403, "commercial_farm_access_denied")
    if not await conn.fetchval(
        "SELECT 1 FROM farms WHERE tenant_id=$1::uuid AND farm_id=$2", str(user.tenant_id), farm
    ):
        raise HTTPException(404, "commercial_farm_not_found")
    return str(user.tenant_id), farm


async def _record_commercial(conn, scope, key, body):
    from api.idempotency import short_lock_waits
    from shared.owner_calls import platform_caller

    async with short_lock_waits(conn), platform_caller(conn, scope[0]):
        receipt = await conn.fetchval(
            "SELECT public.field_record_commercial($1::uuid, $2::text, $3::uuid, $4::jsonb)",
            *scope,
            key,
            body.model_dump_json(),
        )
    if receipt != str(key):
        if receipt in {"commercial_record_not_found", "farmer_only"}:
            raise HTTPException(404 if receipt == "commercial_record_not_found" else 403, receipt)
        if receipt in {
            "duplicate_commercial_record",
            "outside_commercial_term",
            "brand_requires_sealed_supply_lot",
            "brand_identity_conflict",
        }:
            raise HTTPException(409, receipt)
        raise HTTPException(503, "commercial_write_unconfirmed")
    # Keep private references out of command receipts, events and ERP projections.
    return {
        "commercial_id": str(key),
        "kind": body.kind,
        "persisted": True,
        "external_delivery": False,
        "credit_scoring": False,
    }


async def append_commercial(conn, user, req: CommercialCommand, idem):
    from core.canonical_schemas import UserRole

    from api.idempotency import model_digest

    if not idem:
        raise HTTPException(428, "commercial_idempotency_key_required")
    body = req.commercial
    personal = isinstance(body, FinanceReferral | WithdrawReferral)
    if not personal and user.role != UserRole.OWNER:
        raise HTTPException(403, "commercial_owner_required")
    scope = await _commercial_scope(
        conn,
        user,
        req.farm_id,
        Permission.ACTIVITY_EXECUTE if personal else Permission.FINANCE_MANAGE,
    )
    actor, key = str(user.user_id), UUID(idem)
    return await _idempotent(
        CommandStore(None, conn=conn),
        str(key),
        lambda: _record_commercial(conn, scope, key, body),
        command_type="farm_ledger.commercial.append",
        actor_id=actor,
        tenant_id=scope[0],
        payload={"farm_id": scope[1]},
        request_digest=model_digest(req, [*scope, actor]),
    )


async def read_commercial(conn, user, farm, key):
    scope = await _commercial_scope(conn, user, farm, Permission.ACTIVITY_VIEW)
    row = await conn.fetchrow(
        """SELECT kind, payload, actor_id, valid_from, valid_until, recorded_at,
                  (statement_timestamp() AT TIME ZONE 'UTC')::date BETWEEN valid_from AND valid_until AS current,
                  EXISTS(SELECT FROM farm_commercial_records w
                    WHERE w.tenant_id=r.tenant_id AND w.farm_id=r.farm_id
                      AND w.kind='withdraw_referral' AND w.payload->>'referral_id'=r.record_id::text) AS withdrawn
           FROM farm_commercial_records r WHERE tenant_id=$1::uuid AND farm_id=$2 AND record_id=$3""",
        *scope,
        key,
    )
    if not row:
        raise HTTPException(404, "commercial_record_not_found")
    personal = row["kind"] in {"finance_referral", "withdraw_referral"}
    if (personal and row["actor_id"] != str(user.user_id)) or (
        not personal and not allowed_on_server_farm(user, Permission.FINANCE_MANAGE, farm)
    ):
        raise HTTPException(404, "commercial_record_not_found")
    return {
        "commercial_id": str(key),
        "farm_id": farm,
        "commercial": json.loads(row["payload"]),
        "recorded_at": row["recorded_at"],
        "valid_from": row["valid_from"],
        "valid_until": row["valid_until"],
        "withdrawn": row["withdrawn"],
        "active": row["current"] and not row["withdrawn"] and row["kind"] != "withdraw_referral",
        "external_delivery": False,
        "credit_scoring": False,
    }
