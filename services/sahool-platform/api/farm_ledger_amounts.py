"""Farm-ledger amount validation, tenant scope, and posted expense totals."""

import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import date
from math import isfinite
from typing import Annotated, Literal

from core import farm_operations_ledger as ledger_core
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, WrapValidator, model_validator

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

    @model_validator(mode="after")
    def _resolve_amount(self):
        if self.source.strip().lower() == "harvest_custody" or (
            self.revenue_id and self.revenue_id.strip().lower().startswith("rev_custody_")
        ):
            raise ValueError("reserved_harvest_revenue_source")
        self.amount = checked_ledger_amount(self.amount, self.quantity, self.unit_price, "amount")
        return self


def _validate_finance_request(value, handler):
    try:
        return handler(value)
    except ValidationError as exc:
        # An invalid input or context may itself contain NaN/Infinity that JSON cannot encode.
        details = exc.errors(include_input=False, include_context=False, include_url=False)
        for detail in details:
            detail["loc"] = ("body", *detail["loc"])
        raise HTTPException(status_code=422, detail=details) from exc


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


async def season_book_totals(conn, tenant_id: str, season_id: str, counted_sales=None) -> list:
    """The season's farm-book money that is in no margin, per currency.

    ``counted_sales``: the farm, field and currency whose harvest sales are already the margin's
    revenue.
    An expense in the book may repeat a row of the operations ledger and nothing links the two, so
    it is neither added nor left unsaid.
    """
    rows = await conn.fetch(
        """SELECT e.currency, count(*)::int AS entries,
                  coalesce(sum(e.amount) FILTER (WHERE e.entry_type='income'), 0.00) AS income,
                  coalesce(sum(e.amount) FILTER (WHERE e.entry_type='expense'), 0.00) AS expense
             FROM farm_ledger_entries e
            WHERE e.tenant_id=$1::uuid AND e.season_id=$2 AND e.sync_status='synced'
              AND e.entry_type IN ('income', 'expense') AND e.reverses_entry_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM farm_ledger_entries r
                              WHERE r.tenant_id=e.tenant_id AND r.reverses_entry_id=e.entry_id
                                AND r.sync_status='synced')
              AND (e.entry_type='income' AND e.category='harvest_sale'
                   AND e.farm_id=$3 AND e.field_id=$4 AND e.currency=$5) IS NOT TRUE
            GROUP BY e.currency ORDER BY e.currency""",
        tenant_id,
        season_id,
        *(counted_sales or (None, None, None)),
    )
    return [
        {**r, "income": str(r["income"]), "expense": str(r["expense"])} for r in map(dict, rows)
    ]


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
    "book_expenses": "في دفتر المزرعة مصروفات لهذا الموسم لا تدخل في التكلفة. قد يتكرر بعضها في سجلّ العمليات، فلا يُعرض هامش قبل مراجعتها.",
    "unverified_income": "تحتاج مبيعات الموسم إلى مراجعة المصدر أو المزامنة قبل عرض الهامش.",
}


@dataclass(frozen=True)
class SeasonIncome:
    currency: str | None
    amount: float | None = None
    source: str | None = None
    reason: str | None = None
    outside: list = field(default_factory=list)  # season_book_totals
    unpriced_sales: int = 0

    def with_costs(self, actuals, unpriced):
        if self.reason or (actuals and not any(unpriced)):
            return self
        return replace(self, amount=None, source=None, reason="incomplete_costs")

    def profitability(self, season_id, actuals, yield_quantity=None, unit=None):
        from core.farm_costing import compute_profitability

        if self.amount is None:
            return None
        return compute_profitability(
            season_id,
            revenue=self.amount,
            cost_lines=actuals,
            yield_quantity=yield_quantity,
            unit=unit,
            currency=self.currency,
        )

    def verdict(self, state: dict) -> dict:
        """No profit or loss is stated while money of the season is outside the margin."""
        return {**state, "profitability_status": None} if self.outside else state

    @property
    def metadata(self):
        book = {"farm_book": {"included_in_profitability": False, "totals": self.outside}}
        if self.unpriced_sales:
            book["unpriced_custody_sales"] = self.unpriced_sales
        if self.reason:
            return {"reason": self.reason, "note_ar": _INCOME_NOTES[self.reason], **book}
        return {"revenue_source": self.source, **book}


# The mobile book's "harvest_sale" is income on the sale date (cash or credit).
# A collection of credit is a payment, never new income. Refunds are append-only.
# There is no shared identity across the two ledgers. Never sum them or infer a match.
_BOOK_SALES = """
    SELECT 'farm_ledger_entries' AS source, e.currency, sum(e.amount) AS amount,
           bool_or(e.sync_status <> 'synced' OR e.occurred_on > CURRENT_DATE
                   OR nullif(btrim(e.created_by),'') IS NULL OR e.settles_entry_id IS NOT NULL
                   OR e.currency !~ '^[A-Z]{3}$' OR r.entry_id IS NOT NULL) AS invalid
      FROM farm_ledger_entries e
      LEFT JOIN farm_ledger_entries r ON r.tenant_id=e.tenant_id AND r.reverses_entry_id=e.entry_id
     WHERE e.tenant_id=$1::uuid AND e.season_id=$2 AND e.farm_id=$3 AND e.field_id=$4
       AND e.entry_type='income' AND e.category='harvest_sale' AND e.direction='inflow'
       AND e.reverses_entry_id IS NULL
       AND NOT (r.entry_id IS NOT NULL AND r.sync_status='synced'
            AND r.entry_type='income' AND r.amount=e.amount AND r.currency=e.currency
            AND r.season_id IS NOT DISTINCT FROM e.season_id
            AND r.farm_id IS NOT DISTINCT FROM e.farm_id AND r.field_id IS NOT DISTINCT FROM e.field_id
            AND r.occurred_on BETWEEN e.occurred_on AND CURRENT_DATE)
     GROUP BY e.currency
"""
_OPERATIONAL_REVENUE = """
    SELECT 'farm_revenue_records' AS source, upper(trim(currency)) AS currency,
           sum(amount) AS amount,
           bool_or(revenue_date > CURRENT_DATE OR amount < 0 OR upper(trim(currency)) !~ '^[A-Z]{3}$'
                   OR (field_id IS NOT NULL AND $4::text IS NOT NULL AND field_id <> $4)) AS invalid
      FROM farm_revenue_records
     WHERE tenant_id=$1::uuid AND season_id=$2 AND ($3::text IS NULL OR $3 <> '')
     GROUP BY upper(trim(currency))
"""


async def report_income(conn, user, season_id, requested=None, *, field_id=None):
    """One trusted seasonal revenue source. Missing or ambiguous evidence has no margin."""
    from core.authorization import Permission

    from api.farm_scope import allowed_on_stored_farm, require_server_farm_scope

    tenant = str(user.tenant_id)
    await require_server_farm_scope(conn, user)
    scope = await conn.fetchrow(
        """SELECT f.farm_id,s.field_id,to_regclass('farm_ledger_entries') IS NOT NULL AS has_book
             FROM seasons s JOIN fields f USING(tenant_id,field_id)
            WHERE s.tenant_id=$1::uuid AND s.season_id=$2
              AND (s.harvest_digest IS NULL OR s.harvest_farm_id=f.farm_id)
            UNION ALL
           SELECT p.farm_id,NULL,false FROM farm_season_projects p
            WHERE p.tenant_id=$1::uuid AND p.season_id=$2
              AND NOT EXISTS (SELECT 1 FROM seasons s WHERE s.tenant_id=p.tenant_id AND s.season_id=p.season_id)""",
        tenant,
        season_id,
    )
    if not scope or (field_id is not None and field_id != scope["field_id"]):
        raise HTTPException(404, "season_not_found_for_tenant")
    farm = scope["farm_id"]
    if not allowed_on_stored_farm(user, Permission.ANALYTICS_VIEW, farm):
        raise HTTPException(403, "farm_access_denied")
    query = _OPERATIONAL_REVENUE
    if farm and scope["field_id"] and scope["has_book"]:
        query += " UNION ALL " + _BOOK_SALES
    rows = await conn.fetch(query, tenant, season_id, farm, scope["field_id"])
    currencies = await conn.fetch(ledger_core.SEASON_CURRENCIES_SQL, tenant, season_id)
    cur = ledger_core.resolve_report_currency(
        [r["currency"] for r in [*currencies, *rows]], requested
    )
    # A sealed season's sales are priced one by one, so one left without a receipt withholds the
    # margin. Before the seal, or while the income is typed by hand, nobody posts receipts and the
    # number of sales without one is only stated.
    sales = await conn.fetchrow(
        """SELECT count(*) FILTER (WHERE r.revenue_id IS NULL) AS unpriced,
                  count(r.revenue_id) AS posted, bool_or(s.harvest_digest IS NOT NULL) AS sealed,
                  EXISTS (SELECT 1 FROM farm_revenue_records m WHERE m.tenant_id=$1::uuid
                             AND m.season_id=$2 AND m.custody_event_id IS NULL) AS typed
             FROM harvest_lots l JOIN custody_chain_events e USING(tenant_id,harvest_lot_id)
             JOIN seasons s USING(tenant_id,season_id,field_id)
             LEFT JOIN LATERAL (SELECT p.revenue_id FROM farm_revenue_records p
                WHERE p.tenant_id=l.tenant_id AND p.season_id=l.season_id AND p.field_id=l.field_id
                  AND p.custody_event_id=e.custody_event_id LIMIT 1) r ON true
            WHERE l.tenant_id=$1::uuid AND l.season_id=$2 AND l.field_id=$3
              AND e.event_type='sales'""",
        tenant,
        season_id,
        scope["field_id"],
    )
    pending = sales["unpriced"] and sales["sealed"] and (sales["posted"] or not sales["typed"])
    selected = [r for r in rows if r["currency"] == cur]
    income = SeasonIncome(cur, unpriced_sales=sales["unpriced"])
    if pending:
        income = replace(income, reason="unpriced_custody")
    elif len({r["source"] for r in rows}) > 1:
        income = replace(income, reason="revenue_overlap")
    elif not selected:
        income = replace(income, reason="missing_revenue")
    elif selected[0]["invalid"] or not isfinite(selected[0]["amount"]):
        income = replace(income, reason="unverified_income")
    else:
        amount, source = float(selected[0]["amount"]), selected[0]["source"]
        income = replace(income, amount=amount, source=source)
    counted = None
    if income.source == "farm_ledger_entries":
        counted = (farm, scope["field_id"], cur)
    outside = await season_book_totals(conn, tenant, season_id, counted)
    if income.reason is None and any(float(t["expense"]) for t in outside):
        income = replace(income, amount=None, source=None, reason="book_expenses")
    return replace(income, outside=outside)
