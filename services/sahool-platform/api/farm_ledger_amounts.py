"""Farm-ledger amount validation, tenant scope, and posted expense totals."""

import hashlib
import json
import os
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from math import isfinite
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core import farm_operations_ledger as ledger_core
from fastapi import HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    WrapValidator,
    field_validator,
    model_validator,
)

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
