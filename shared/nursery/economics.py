"""Nursery costs, disposition and comparable batch results (NUR-09, 10, 15).

These are attributed management costs through delivery. The farm's sealed harvest
weight and its financial books are separate. A source_ref names one allocated
document line, not a document total or a percentage surcharge for lost plants.
"""

from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Count = Annotated[int, Field(gt=0, le=1_000_000_000)]
Money = Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,6})?$")]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
_ANNUAL = {"structure", "permanent_labor", "administration", "land"}


class _Command(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _Line(_Command):
    source_ref: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class Cost(_Line):
    category: Literal[
        "structure",
        "permanent_labor",
        "administration",
        "land",
        "trays",
        "seed",
        "labor",
        "media",
        "fertilizer",
        "pesticide",
        "maintenance",
        "water",
        "energy",
        "packaging",
        "transport",
        "disposal",
    ]
    amount: Money
    currency: Currency
    pool_ref: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    pool_amount: Money | None = None
    annual_output: Count | None = None
    useful_years: int | None = Field(default=None, gt=0, le=200)
    uses: int | None = Field(default=None, gt=0, le=4)

    @model_validator(mode="after")
    def check_basis(self):
        if (self.pool_ref is None) != (self.pool_amount is None):
            raise ValueError("incomplete_pool_basis")
        if self.pool_amount is not None and (
            self.category in _ANNUAL
            or self.uses
            or not 0 < Decimal(self.amount) <= Decimal(self.pool_amount)
        ):
            raise ValueError("invalid_shared_expense")
        if (self.annual_output is not None) != (self.category in _ANNUAL):
            raise ValueError("annual_output_basis_required_only_for_annual_costs")
        if (self.useful_years is not None) != (self.category == "structure"):
            raise ValueError("useful_years_required_only_for_structure")
        if (self.uses is not None) != (self.category == "trays"):
            raise ValueError("uses_required_only_for_trays")
        return self


class Disposition(_Line):
    quantity: Count


class Sale(Disposition):
    unit_price: Money
    currency: Currency

    @model_validator(mode="after")
    def paid_sale(self):
        if Decimal(self.unit_price) <= 0:
            raise ValueError("positive_unit_price_required")
        return self


class Close(_Command):
    costs_confirmed: bool

    @model_validator(mode="after")
    def confirmed(self):
        if not self.costs_confirmed:
            raise ValueError("cost_confirmation_required")
        return self


class VoidLine(_Command):
    """Take back a wrong line before closing. A corrected one is a new line with its own ref."""

    line_ref: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    reason: str = Field(
        min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]*\S[^\x00-\x1f\x7f]*$"
    )


COMMANDS: dict[str, type[BaseModel]] = {
    "void_line": VoidLine,
    "cost": Cost,
    "sale": Sale,
    "free": Disposition,
    "transfer": Disposition,
    "close": Close,
}


def _check_closure(state, book, assigned):
    if not state.get("germinated_at"):
        raise ValueError("germination_record_required")
    if state["available"] or state["in_transit"]:
        raise ValueError("stock_or_delivery_pending")
    if (
        state["shipped"] + state["lost"] != state["seeded"]
        or state["accepted"] + state["rejected"] != state["shipped"]
        or not state["shipped"] <= state["emerged"] <= state["seeded"]
        or assigned != state["accepted"]
    ):
        raise ValueError("disposition_not_balanced")
    if state["rejected"] != state.get("rejection_loss", 0):
        raise ValueError("rejection_disposition_pending")
    if not book.get("costs"):
        raise ValueError("cost_evidence_required")


_BOOKED = {"sale": "sold", "free": "free", "transfer": "transferred"}


def _void(book, body, actor, at):
    for rows in ("costs", "dispositions"):
        for row in book[rows]:
            if row["source_ref"] == body.line_ref:
                book[rows].remove(row)
                if rows == "dispositions":
                    book[_BOOKED[row["kind"]]] -= row["quantity"]
                book.setdefault("voided", []).append(
                    {**row, "voided_at": at.isoformat(), "voided_by": actor, "reason": body.reason}
                )
                if not (book["costs"] or book["dispositions"]):
                    book["currency"] = None
                return
    raise ValueError("line_unknown")


def apply(state: dict, kind: str, body: BaseModel, actor: str, at: datetime) -> None:
    """One local posting per source line. The repository enforces tenant-wide uniqueness."""
    if type(body) is not COMMANDS.get(kind):
        raise ValueError("invalid_economic_command")
    if "seeded" not in state:
        raise ValueError("sow_first")
    if not actor or not actor.strip() or at.utcoffset() is None:
        raise ValueError("actor_and_aware_time_required")
    at = at.astimezone(UTC)
    if at < datetime.fromisoformat(state["sown_at"]):
        raise ValueError("event_before_sowing")
    book = state.get("economics") or {
        "closed": False,
        "currency": None,
        "costs": [],
        "dispositions": [],
        "sold": 0,
        "free": 0,
        "transferred": 0,
    }
    if book["closed"]:
        raise ValueError("economics_closed")
    assigned = book["sold"] + book["free"] + book["transferred"]
    if isinstance(body, Close):
        _check_closure(state, book, assigned)
        book.update(closed=True, closed_at=at.isoformat(), closed_by=actor)
        return
    if isinstance(body, VoidLine):
        _void(book, body, actor, at)
        state["economics"] = book
        return
    if not isinstance(body, _Line):
        raise ValueError("invalid_economic_line")
    if any(
        row["source_ref"] == body.source_ref
        for rows in ("costs", "dispositions", "voided")
        for row in book.get(rows, [])
    ):
        raise ValueError("duplicate_source_ref")
    currency = getattr(body, "currency", book["currency"])
    if book["currency"] and currency != book["currency"]:
        raise ValueError("currency_mismatch")
    row = {"kind": kind, **body.model_dump(exclude_none=True)}
    if isinstance(body, Cost):
        if body.uses is not None and not any(
            item.get("batch_id") == state["batch_id"] and item["max_uses"] == body.uses
            for item in state.get("trays", {}).values()
        ):
            raise ValueError("tray_cost_basis_unconfirmed")
        if body.annual_output is not None:
            if not state.get("germinated_at") or not 0 < state["emerged"] <= body.annual_output:
                raise ValueError("annual_output_inconsistent")
            if any(
                x.get("annual_output", body.annual_output) != body.annual_output
                for x in book["costs"]
            ):
                raise ValueError("annual_output_mismatch")
        book["costs"].append(row)
    else:
        if assigned + body.quantity > state["accepted"]:
            raise ValueError("quantity_exceeds_accepted")
        book[_BOOKED[kind]] += body.quantity
        book["dispositions"].append(row)
    book["currency"] = currency
    state["economics"] = book


def unallocated(line, previous):
    """Remaining value of a documented expense shared between nursery batches."""
    total = Decimal(line["pool_amount"])
    for row in previous:
        if (row["category"], row["currency"], Decimal(row["pool_amount"])) != (
            line["category"],
            line["currency"],
            total,
        ):
            raise ValueError("inconsistent_expense_basis")
    balance = total - sum(Decimal(row["amount"]) for row in previous)
    if balance < 0:
        raise ValueError("shared_expense_overallocated")
    return balance


def _amount(value: Decimal) -> str:
    return format(value, ".8f")


def _unit(amount: Decimal, count: int | Decimal | None) -> str | None:
    return _amount(amount / count) if count else None


def _charges(line, produced):
    # Straight-line annualization. Equal-use trays do not get charged again per seedling.
    value = Decimal(line["amount"])
    if "annual_output" in line:
        return value * produced / (line.get("useful_years", 1) * line["annual_output"])
    return value / line.get("uses", 1)


def metrics(state: dict) -> dict:
    """No final margin until costs are confirmed and all units have exactly one disposition."""
    book = state.get("economics") or {}
    closed = book.get("closed", False)
    sold = book.get("sold", 0)
    free = book.get("free", 0)
    transferred = book.get("transferred", 0)
    result = {
        "currency": book.get("currency"),
        "closed": closed,
        "sold": sold,
        "free": free,
        "transferred": transferred,
        "unassigned": state.get("accepted", 0) - sold - free - transferred,
        "pending_rejections": state.get("rejected", 0) - state.get("rejection_loss", 0),
        "total_cost": None,
        "fixed_cost": None,
        "variable_cost": None,
        "revenue": None,
        "margin": None,
        "margin_percent": None,
        "cost_per_produced": None,
        "cost_per_accepted": None,
        "cost_per_sold": None,
        "cost_per_established": None,
    }
    if not closed:
        return result
    _check_closure(state, book, sold + free + transferred)
    produced, accepted = state["emerged"], state["accepted"]
    established = state.get("established")
    with localcontext() as ctx:
        ctx.prec = 50
        ctx.rounding = ROUND_HALF_EVEN
        fixed = variable = revenue = Decimal(0)
        for line in book["costs"]:
            if line["category"] in _ANNUAL:
                fixed += _charges(line, produced)
            else:
                variable += _charges(line, produced)
        total = fixed + variable
        for line in book["dispositions"]:
            if line["kind"] == "sale":
                revenue += Decimal(line["unit_price"]) * line["quantity"]
        result.update(
            fixed_cost=_amount(fixed),
            variable_cost=_amount(variable),
            total_cost=_amount(total),
            revenue=_amount(revenue),
            cost_per_produced=_unit(total, produced),
            cost_per_accepted=_unit(total, accepted),
            not_sold=state["lost"] + state["rejected"] + free + transferred,
            unproductive_seeds=state["seeded"] - produced,
            seedling_loss=produced - state["shipped"] + state.get("rejection_loss", 0),
        )
        # Partial field follow-up must not stand in for every accepted plant.
        if established is not None and 0 < established <= state.get("planted") == accepted:
            result["cost_per_established"] = _unit(total, established)
        # A transfer retains value for the grower. No assumed price or hidden subsidy.
        if not transferred and sold:
            result.update(
                margin=_amount(revenue - total),
                margin_percent=_unit((revenue - total) * 100, revenue),
                cost_per_sold=_unit(total, sold),
            )
    return result


def compare(left: dict, right: dict) -> dict:
    """Caller supplies two authorized states. Compare like crops and commercial scopes."""
    if left.get("tenant_id") != right.get("tenant_id"):
        raise ValueError("batch_scope_mismatch")
    if (
        not left.get("batch_id")
        or not right.get("batch_id")
        or left["batch_id"] == right["batch_id"]
    ):
        raise ValueError("distinct_batches_required")
    for key in ("crop_id", "variety_id"):
        if not left.get(key) or left[key] != right.get(key):
            raise ValueError("incomparable_crop_or_variety")
    a, b = metrics(left), metrics(right)
    if not a["closed"] or not b["closed"]:
        raise ValueError("closed_batches_required")
    if a["currency"] != b["currency"] or bool(a["transferred"]) != bool(b["transferred"]):
        raise ValueError("incomparable_currency_or_disposition")
    if a["cost_per_established"] is not None and b["cost_per_established"] is not None:
        windows = {
            p.get("census_window_days")
            for batch in (left, right)
            for p in batch.get("plantings", {}).values()
        }
        if len(windows) != 1 or None in windows:
            raise ValueError("incomparable_census_window")
    keys = (
        "cost_per_produced",
        "cost_per_accepted",
        "cost_per_sold",
        "cost_per_established",
        "margin_percent",
    )
    with localcontext() as ctx:
        ctx.prec = 50
        return {
            "currency": a["currency"],
            "baseline": left["batch_id"],
            "candidate": right["batch_id"],
            "delta": {
                k: _amount(Decimal(b[k]) - Decimal(a[k]))
                if a[k] is not None and b[k] is not None
                else None
                for k in keys
            },
        }
