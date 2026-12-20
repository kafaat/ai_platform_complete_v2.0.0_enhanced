"""Farm-ledger amount validation, tenant scope, and posted expense totals."""

import hashlib
import json
import os
import uuid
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
