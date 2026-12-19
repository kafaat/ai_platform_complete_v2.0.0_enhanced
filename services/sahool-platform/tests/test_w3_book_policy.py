import hashlib
import json
from uuid import uuid4

import pytest
from api.farm_ledger_amounts import _book_policy


@pytest.mark.parametrize(
    "kind", ["bad_pin", "duplicate", "bad_dates", "other_class", "unknown_key", "no_json", "no_pin"]
)
def test_invalid_classification_policy(monkeypatch, kind):
    tenant = str(uuid4())
    data = {
        "reference": "synthetic",
        "revision": "R1",
        "valid_from": "2026-01-01",
        "valid_through": "2026-12-31",
        "categories": {"fuel": "OPEX"},
    }
    if kind == "bad_dates":
        data["valid_from"] = "2027-01-01"
    if kind == "unknown_key":
        data["approved"] = True
    if kind == "other_class":
        data["categories"]["fuel"] = "other"
    raw = json.dumps({tenant: data})
    if kind == "duplicate":
        raw = raw.replace('"fuel":', '"fuel":"CAPEX","fuel":')
    monkeypatch.setenv("SAHOOL_BOOK_POLICY_JSON", raw)
    monkeypatch.setenv(
        "SAHOOL_BOOK_POLICY_SHA256",
        "0" * 64 if kind == "bad_pin" else hashlib.sha256(raw.encode()).hexdigest(),
    )
    if kind == "no_json":
        monkeypatch.setenv("SAHOOL_BOOK_POLICY_JSON", "")
    if kind == "no_pin":
        monkeypatch.setenv("SAHOOL_BOOK_POLICY_SHA256", "")
    with pytest.raises(ValueError):
        _book_policy(tenant)


def test_blank_accounting_policy_leaves_expenses_unclassified(monkeypatch):
    monkeypatch.setenv("SAHOOL_BOOK_POLICY_JSON", "")
    monkeypatch.setenv("SAHOOL_BOOK_POLICY_SHA256", "")
    assert _book_policy(str(uuid4())) == (None, None)
