"""Validation shared by the writes in the farm ledger: amounts, ownership and scope."""

from math import isfinite
from typing import Annotated

from core import farm_operations_ledger as ledger_core
from fastapi import HTTPException
from pydantic import Field, ValidationError, WrapValidator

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
