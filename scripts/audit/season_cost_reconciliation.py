"""Read-only comparison of one season's two owner exports, from JSON on stdin.

Required: tenant_id, season_id, entries (farm_ledger_entries expense rows with
all related reversals and settlements), costs (season_cost_items), and links
(explicitly reviewed cost_id / entry_id pairs in this scope, possibly []).
Never infer links from amount, date, or linked_event_id. Never add the two
exports. Inputs must use exact decimal strings or JSON numbers. Coverage and
the authenticity of supplied links are the exporter's responsibility.
"""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from decimal import Decimal, InvalidOperation


def _key(row, key):
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing {key}")
    return value


def _cents(row):
    try:
        value = Decimal(str(row["amount"]))
    except (KeyError, InvalidOperation) as exc:
        raise ValueError("invalid amount") from exc
    if (
        not value.is_finite()
        or not Decimal("0.01") <= value < 10**16
        or value != value.quantize(Decimal("0.01"))
    ):
        raise ValueError("require a positive two-decimal ledger amount")
    return int(value * 100)


def reconcile(data):
    scope = (_key(data, "tenant_id"), _key(data, "season_id"))

    def index(rows, name):
        items = {}
        for row in rows:
            key = _key(row, name)
            if key in items or (row.get("tenant_id"), row.get("season_id")) != scope:
                raise ValueError("duplicate or out-of-scope record")
            if not re.fullmatch("[A-Z]{3}", _key(row, "currency")):
                raise ValueError("invalid currency")
            _cents(row)
            items[key] = row
        return items

    entries = index(data["entries"], "entry_id")
    costs = index(data["costs"], "id")
    bills, reversed_ids, paid = {}, set(), defaultdict(int)
    for key, row in entries.items():
        if row.get("sync_status", "synced") != "synced":
            raise ValueError("unsettled export status")
        reversal, settlement = row.get("reverses_entry_id"), row.get("settles_entry_id")
        if row.get("direction") != "outflow" or row.get("payment_method") not in {"cash", "credit"}:
            raise ValueError("expected outgoing expense export")
        if row.get("entry_type") == "expense" and settlement is None:
            if row["payment_method"] == "credit":
                _key(row, "party_id")
            if reversal is None:
                bills[key] = row
                continue
            original = entries.get(reversal)
            if (
                not original
                or reversal in reversed_ids
                or original.get("payment_method") != row["payment_method"]
                or _cents(original) != _cents(row)
            ):
                raise ValueError("invalid reversal")
            reversed_ids.add(reversal)
        elif row.get("entry_type") == "payment" and reversal is None:
            original = entries.get(settlement)
            if (
                not original
                or original.get("payment_method") != "credit"
                or row["payment_method"] != "cash"
            ):
                raise ValueError("invalid settlement")
            paid[settlement] += _cents(row)
        else:
            raise ValueError("unsupported record")
        if any(
            original.get(k) != row.get(k) for k in ("currency", "party_id", "field_id", "farm_id")
        ):
            raise ValueError("related record mismatch")
    if not reversed_ids <= bills.keys() or not paid.keys() <= bills.keys() - reversed_ids:
        raise ValueError("invalid or reversed target")
    totals = defaultdict(int)
    for key in reversed_ids:
        del bills[key]
    for key, bill in bills.items():
        amount = _cents(bill)
        if paid[key] > amount:
            raise ValueError("overpayment")
        totals[bill["currency"]] += amount

    matched = []
    for link in data["links"]:
        cid, eid = _key(link, "cost_id"), _key(link, "entry_id")
        cost, bill = costs.pop(cid, None), bills.pop(eid, None)
        if (
            not cost
            or not bill
            or any(
                cost.get(k) is not None and bill.get(k) is not None and cost[k] != bill[k]
                for k in ("field_id", "farm_id")
            )
            or cost["currency"] != bill["currency"]
            or _cents(cost) != _cents(bill)
        ):
            raise ValueError("unverified or repeated link")
        matched.append({"cost_id": cid, "entry_id": eid})
    return {
        "ledger_expense": {k: f"{v // 100}.{v % 100:02d}" for k, v in totals.items()},
        "matched": matched,
        "unlinked_costs": sorted(costs),
        "unlinked_expenses": sorted(bills),
        "profit": None,
    }


if __name__ == "__main__":
    print(json.dumps(reconcile(json.load(sys.stdin, parse_float=Decimal)), sort_keys=True))
