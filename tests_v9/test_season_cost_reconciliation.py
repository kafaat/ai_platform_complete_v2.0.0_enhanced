"""Owner-export contract. Synthetic examples are not financial records."""

from copy import deepcopy

import pytest

from scripts.audit.season_cost_reconciliation import reconcile

pytestmark = pytest.mark.unit
BASE = dict(tenant_id="t", season_id="s", currency="YER", amount="1000.00")
BILL = dict(
    BASE,
    entry_id="invoice",
    entry_type="expense",
    payment_method="credit",
    direction="outflow",
    party_id="supplier",
    field_id="f",
)
COST = dict(BASE, id="c", linked_event_id="invoice")
PAY = dict(
    BILL, entry_id="cash", entry_type="payment", payment_method="cash", settles_entry_id="invoice"
)
LINK = dict(cost_id="c", entry_id="invoice")


def check(entries, costs=None, links=None):
    records = dict(
        tenant_id="t", season_id="s", entries=entries, costs=costs or [], links=links or []
    )
    before = deepcopy(records)
    result = reconcile(records)
    assert before == records
    return result


def test_bill_settlement_and_confirmed_cost_count_once():
    result = check([PAY, BILL], [COST], [LINK])
    assert result["ledger_expense"] == {"YER": "1000.00"}
    assert result["matched"] == [LINK]
    assert result["unlinked_costs"] == []
    assert result["profit"] is None


def test_equal_amount_and_event_id_are_not_cross_owner_proof():
    result = check([BILL], [COST])
    assert result["unlinked_costs"] == ["c"]
    assert result["unlinked_expenses"] == ["invoice"]
    assert result["matched"] == []


def test_reversal_and_currency_separation():
    usd = dict(BILL, currency="USD", entry_id="us", amount="0.10")
    rev = dict(BILL, entry_id="rev", reverses_entry_id="invoice")
    assert check([rev, BILL, usd])["ledger_expense"] == {"USD": "0.10"}
    assert check([BILL, usd])["ledger_expense"] == {"USD": "0.10", "YER": "1000.00"}


@pytest.mark.parametrize(
    "entries,costs,links",
    [
        ([BILL, PAY, dict(PAY, entry_id="over")], [], []),
        ([BILL, dict(PAY, party_id="other")], [], []),
        ([BILL, dict(PAY, currency="USD")], [], []),
        ([BILL, dict(PAY, field_id="other")], [], []),
        ([BILL, dict(BILL, entry_id="rev", reverses_entry_id="invoice"), PAY], [], []),
        ([BILL, BILL], [], []),
        ([dict(BILL, tenant_id="other")], [], []),
        ([BILL], [dict(COST, season_id="other")], []),
        ([BILL], [dict(COST, amount="999.99")], [LINK]),
        ([BILL], [dict(COST, currency="USD")], [LINK]),
        ([BILL], [COST], [LINK, LINK]),
        ([BILL], [COST], [dict(LINK, entry_id="unknown")]),
        ([dict(BILL, amount="NaN")], [], []),
        ([dict(BILL, amount="0.001")], [], []),
        ([dict(BILL, amount="1.000000000000000000000000000001")], [], []),
        ([dict(BILL, sync_status="conflict")], [], []),
    ],
)
def test_unresolved_export_fails_closed(entries, costs, links):
    with pytest.raises(ValueError):
        check(entries, costs, links)


@pytest.mark.parametrize("key", ["field_id", "farm_id"])
def test_cross_scope_mapping_is_not_valid(key):
    with pytest.raises(ValueError):
        check([{**BILL, key: "left"}], [{**COST, key: "right"}], [LINK])
