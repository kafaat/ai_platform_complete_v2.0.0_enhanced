"""Management costs and physical disposition, on synthetic closed batches."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from shared.nursery import economics as ec

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 30, tzinfo=UTC)


def batch():
    return dict(
        tenant_id="t",
        batch_id="a",
        crop_id="tomato",
        variety_id="1",
        sown_at="2026-11-01T00:00:00+00:00",
        germinated_at="2026-11-10T00:00:00+00:00",
        seeded=110,
        emerged=100,
        lost=20,
        shipped=90,
        accepted=85,
        rejected=5,
        rejection_loss=5,
        available=0,
        in_transit=0,
        planted=0,
        established=None,
    )


def post(state, kind, **data):
    body = ec.COMMANDS[kind].model_validate(data)
    ec.apply(state, kind, body, "finance", NOW)


def pay(s, amount="100.00"):
    post(s, "cost", category="seed", source_ref="invoice:1", amount=amount, currency="YER")


def sell(s, qty=85):
    post(s, "sale", source_ref="sale:1", quantity=qty, unit_price="2.00", currency="YER")


def close(s):
    post(s, "close", costs_confirmed=True)


def test_real_sold_denominator_applies_loss_once_without_surcharge():
    s = batch()
    pay(s)
    sell(s)
    assert ec.metrics(s)["margin"] is None
    close(s)
    data = ec.metrics(json.loads(json.dumps(s)))
    assert data["total_cost"] == "100.00000000"
    assert data["cost_per_produced"] == "1.00000000"
    assert data["cost_per_sold"] == "1.17647059"
    assert data["revenue"] == "170.00000000"
    assert data["margin"] == "70.00000000"
    assert data["margin_percent"] == "41.17647059"
    assert data["seedling_loss"] == 15
    assert data["unproductive_seeds"] == 10
    assert data["not_sold"] == 25
    assert data["cost_per_established"] is None
    s.update(planted=80, established=80)
    assert ec.metrics(s)["cost_per_established"] is None
    s.update(planted=85, established=80)
    assert ec.metrics(s)["cost_per_established"] == "1.25000000"
    s["established"] = 0
    assert ec.metrics(s)["cost_per_established"] is None
    with pytest.raises(ValueError, match="closed"):
        pay(s)


def test_annual_structure_cost_and_equal_tray_uses_do_not_round_intermediate_values():
    s = batch()
    post(
        s,
        "cost",
        category="structure",
        useful_years=10,
        annual_output=3500000,
        amount="1000000.00",
        currency="INR",
        source_ref="structure:year:line",
    )
    s["trays"] = {"tray": {"batch_id": "a", "max_uses": 3}}
    post(s, "cost", category="trays", uses=3, amount="3.00", currency="INR", source_ref="tray:1")
    post(s, "sale", source_ref="sale:1", quantity=85, unit_price="0.50", currency="INR")
    close(s)
    data = ec.metrics(s)
    assert data["fixed_cost"] == "2.85714286"
    assert data["variable_cost"] == "1.00000000"
    assert data["cost_per_produced"] == "0.03857143"
    assert data["cost_per_sold"] == "0.04537815"


def test_duplicate_cross_kind_currency_and_excess_refused_without_change():
    s = batch()
    pay(s)
    before = deepcopy(s)
    with pytest.raises(ValueError, match="duplicate_source"):
        post(s, "free", source_ref="invoice:1", quantity=1)
    with pytest.raises(ValueError, match="currency_mismatch"):
        post(s, "sale", source_ref="r", quantity=5, unit_price="2", currency="USD")
    with pytest.raises(ValueError, match="exceeds_accepted"):
        sell(s, 86)
    with pytest.raises(ValueError, match="balanced"):
        close(s)
    assert s == before


def test_free_replacements_are_not_revenue_or_a_second_loss():
    s = batch()
    pay(s, "8.00")
    sell(s, 80)
    post(s, "free", quantity=5, source_ref="gift:1")
    close(s)
    m = ec.metrics(s)
    assert m["free"] == 5 and m["not_sold"] == 30
    assert m["cost_per_sold"] == "0.10000000"
    assert m["margin"] == "152.00000000"


def test_transfer_keeps_accepted_cost_without_imagined_sale():
    s = batch()
    pay(s, "85")
    post(s, "transfer", quantity=85, source_ref="internal:1")
    close(s)
    m = ec.metrics(s)
    assert m["cost_per_sold"] is m["margin"] is m["margin_percent"] is None
    assert m["cost_per_accepted"] == "1.00000000"


def test_zero_emergence_accounts_for_loss_without_unit_price():
    s = batch()
    s.update(emerged=0, lost=110, shipped=0, accepted=0, rejected=0, rejection_loss=0)
    with pytest.raises(ValueError, match="cost_evidence"):
        close(s)
    pay(s)
    close(s)
    m = ec.metrics(s)
    assert m["cost_per_produced"] is m["cost_per_sold"] is m["margin_percent"] is None
    assert m["margin"] is None


@pytest.mark.parametrize(
    "changes",
    [
        dict(available=1),
        dict(in_transit=2),
        dict(shipped=84),
        dict(lost=25),
        dict(rejected=4),
        dict(rejection_loss=4),
        dict(emerged=0),
        dict(germinated_at=None),
    ],
)
def test_close_refuses_unresolved_or_impossible_counts(changes):
    s = batch()
    pay(s)
    sell(s)
    s.update(changes)
    with pytest.raises(ValueError):
        close(s)


@pytest.mark.parametrize("bad", ["NaN", "-1", "1.0000001", "2e6", "0.1 ", 1.23, True, "Infinity"])
def test_cost_requires_plain_nonnegative_decimal_strings(bad):
    with pytest.raises(ValidationError):
        pay(batch(), bad)


@pytest.mark.parametrize("bad", [1.5, True, 0, "15", -1])
def test_sales_count_is_a_positive_integer(bad):
    with pytest.raises(ValidationError):
        sell(batch(), bad)


def test_no_loss_markup_or_unverified_allocation_basis():
    s = batch()
    for data in [
        dict(category="loss"),
        dict(category="trays", uses=0),
        dict(category="structure"),
        dict(category="land", annual_output=200, uses=1),
        dict(category="labor", markup=0.15),
    ]:
        with pytest.raises(ValidationError):
            post(s, "cost", amount="1", currency="YER", source_ref="x", **data)
    for data in [dict(category="land", annual_output=99), dict(category="trays", uses=3)]:
        with pytest.raises(ValueError):
            post(s, "cost", amount="1", currency="YER", source_ref="x", **data)
    assert "economics" not in s


def test_compare_only_closed_like_batches_and_same_basis():
    a, b = batch(), batch()
    b["batch_id"] = "b"
    pay(a, "85")
    pay(b, "170")
    sell(a)
    sell(b)
    close(a)
    with pytest.raises(ValueError, match="closed"):
        ec.compare(a, b)
    close(b)
    delta = ec.compare(a, b)["delta"]
    assert Decimal(delta["cost_per_sold"]) == 1
    assert delta["cost_per_established"] is None
    for changes in (
        dict(tenant_id="t2"),
        dict(crop_id="wheat"),
        dict(variety_id="x"),
        dict(batch_id="a"),
    ):
        with pytest.raises(ValueError):
            ec.compare(a, b | changes)
    b["economics"]["currency"] = "USD"
    with pytest.raises(ValueError, match="currency"):
        ec.compare(a, b)


def test_shared_expense_allocation_preserves_source_total():
    line = dict(
        source_ref="r1",
        pool_ref="invoice",
        pool_amount="100",
        amount="50",
        category="seed",
        currency="YER",
    )
    ec.Cost.model_validate(line)
    assert ec.unallocated(line, [line]) == 50
    assert ec.unallocated(line, [line, dict(line, source_ref="r2")]) == 0
    with pytest.raises(ValueError, match="overallocated"):
        ec.unallocated(line, [dict(line, amount="80"), dict(line, source_ref="r2", amount="80")])
    with pytest.raises(ValueError, match="inconsistent"):
        ec.unallocated(line, [dict(line, currency="USD")])
    with pytest.raises(ValidationError):
        ec.Cost.model_validate(dict(line, pool_amount=None))


def test_establishment_comparison_needs_the_same_documented_census_window():
    a = batch()
    a.update(planted=85, established=80, plantings={"p": {"census_window_days": 14}})
    pay(a)
    sell(a)
    close(a)
    b = deepcopy(a)
    b["batch_id"] = "other"
    assert Decimal(ec.compare(a, b)["delta"]["cost_per_established"]) == 0
    for window in (7, None):
        b["plantings"]["p"]["census_window_days"] = window
        with pytest.raises(ValueError, match="census_window"):
            ec.compare(a, b)


def test_a_wrong_line_is_taken_back_before_closing_and_stays_on_the_record():
    s = batch()
    pay(s, "900.00")
    sell(s, 80)
    post(s, "void_line", line_ref="sale:1", reason="wrong count")
    assert s["economics"]["sold"] == 0 and s["economics"]["currency"] == "YER"
    post(s, "void_line", line_ref="invoice:1", reason="wrong amount")
    assert s["economics"]["currency"] is None
    for gone in ("sale:1", "nothing"):
        with pytest.raises(ValueError, match="line_unknown"):
            post(s, "void_line", line_ref=gone, reason="again")
    with pytest.raises(ValueError):
        pay(s)  # the number of a removed line names that line for good
    post(s, "cost", category="seed", source_ref="invoice:1b", amount="100.00", currency="USD")
    post(s, "sale", source_ref="sale:1b", quantity=85, unit_price="2.00", currency="USD")
    close(s)
    assert ec.metrics(s)["total_cost"] == ec._amount(Decimal(100))
    removed = [(row["source_ref"], row["reason"]) for row in s["economics"]["voided"]]
    assert removed == [("sale:1", "wrong count"), ("invoice:1", "wrong amount")]
    with pytest.raises(ValueError, match="closed"):
        post(s, "void_line", line_ref="invoice:1b", reason="late")


def test_every_command_asks_for_the_permission_of_its_own_kind(monkeypatch):
    """Roles that hold one of these hold the others today; the day one does not, this matters."""
    monkeypatch.syspath_prepend(str(ROOT / "services" / "sahool-platform"))
    from api.farm_ledger_amounts import Permission, _nursery_permission

    from shared.nursery.commands import OWNERS

    asked = {}
    for kind in OWNERS:
        asked.setdefault(_nursery_permission(kind), set()).add(kind)
    assert asked == {
        Permission.DECISION_APPROVE: {
            "approve_calibration",
            "clear_hold",
            "release",
            "resolve_rejection",
            "revoke_calibration",
            "withdraw_seed_certificate",
        },
        Permission.FINANCE_MANAGE: {"close", "cost", "free", "sale", "transfer", "void_line"},
        Permission.FIELD_EDIT: {"census", "reconcile_planting", "transplant"},
        Permission.INVENTORY_MANAGE: {
            "calibrate",
            "dispatch",
            "germinate",
            "hold",
            "loss",
            "maintenance",
            "measure",
            "receive",
            "sow",
            "tray_retire",
            "tray_return",
            "tray_sanitize",
            "tray_use",
        },
    }


@pytest.mark.parametrize(
    "basis",
    [
        dict(category="land", annual_output=200),
        dict(category="structure", annual_output=200, useful_years=10),
        dict(category="trays", uses=3),
    ],
    ids=lambda basis: basis["category"],
)
def test_a_shared_expense_has_no_other_basis(basis):
    line = dict(source_ref="x", amount="1", currency="YER", **basis)
    ec.Cost.model_validate(line)
    with pytest.raises(ValidationError, match="invalid_shared_expense"):
        ec.Cost.model_validate(dict(line, pool_ref="invoice", pool_amount="2"))


@pytest.mark.parametrize(
    "category,needs_it",
    [
        ("land", True),
        ("permanent_labor", True),
        ("administration", True),
        ("structure", True),
        ("seed", False),
    ],
)
def test_a_yearly_cost_and_only_it_says_the_yearly_output(category, needs_it):
    line = dict(source_ref="x", amount="1", currency="YER", category=category)
    if category == "structure":
        line["useful_years"] = 10
    with_output = dict(line, annual_output=200)
    right, wrong = (with_output, line) if needs_it else (line, with_output)
    ec.Cost.model_validate(right)
    with pytest.raises(ValidationError, match="annual_output_basis_required"):
        ec.Cost.model_validate(wrong)


@pytest.mark.parametrize("kind", ["sale", "free", "transfer"])
def test_a_seedling_already_sold_is_not_disposed_of_again(kind):
    s = batch()
    sell(s, 84)
    price = dict(unit_price="2.00", currency="YER") if kind == "sale" else {}
    before = deepcopy(s)
    with pytest.raises(ValueError, match="quantity_exceeds_accepted"):
        post(s, kind, source_ref="again", quantity=2, **price)
    assert s == before
    post(s, kind, source_ref="again", quantity=1, **price)


def test_no_margin_is_given_while_the_grower_kept_part_of_the_batch():
    s = batch()
    pay(s)
    sell(s, 80)
    post(s, "transfer", source_ref="own", quantity=5)
    close(s)
    data = ec.metrics(s)
    assert data["margin"] is data["margin_percent"] is data["cost_per_sold"] is None
    assert (data["revenue"], data["total_cost"]) == ("160.00000000", "100.00000000")
