"""Proof that file-level reader and dynamic reviews do not turn into general grants."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from scripts.ci import review_database_usage as review

pytestmark = pytest.mark.unit


def contract():
    doc = json.loads(review.CONTRACT.read_text(encoding="utf-8"))
    data = review.guard.load_contract()
    measured = {k: list(decl["queries"]) for k, decl in doc["reads"].items()}
    active = [r for r in doc["dynamic"] + doc["additional"] if r["status"] != "replaced"]
    return doc, data, (measured, {}, active)


def test_same_service_different_read_path_is_not_covered():
    doc, data, measured = contract()
    review.verify(doc, data, measured)
    row = measured[0]["users::auth"][0]
    measured[0]["users::auth"].append(["services/auth/new_feature.py", *row[1:]])
    with pytest.raises(ValueError, match="users::auth"):
        review.verify(doc, data, measured)


def test_runtime_table_expression_is_part_of_site_identity():
    def scan(name):
        tree = ast.parse('query = f"SELECT id FROM {first} JOIN {' + name + '} ON true"')
        return review.inventory({}, [(Path("services/svc/m.py"), tree)])[2]

    a, b = scan("second"), scan("third")
    assert [r["slot"] for r in a] == [0, 1]
    assert [r["verb"] for r in a] == ["FROM", "JOIN"]
    assert a[0]["sha256"] != b[0]["sha256"]


def test_review_does_not_allow_deleting_one_or_substituting_another_site():
    doc, data, measured = contract()
    measured[2][0] = measured[2][1]
    with pytest.raises(ValueError, match="dynamic SQL inventory"):
        review.verify(doc, data, measured)
    doc["tables"].pop()
    with pytest.raises(ValueError, match="lost original"):
        review.verify(doc, data, measured)


def test_retention_distinguishes_unknown_catalog_from_absent_and_dependents():
    doc, data, measured = contract()
    _, sites = review.verify(doc, data, measured)
    rows = list(review.table_report(doc, data, sites, {}, None))[1:]
    assert len(rows) == 114
    assert {r[3] for r in rows} == {"احتفاظ"}
    assert {r[9] for r in rows} == {"لم يُفحص"}
    pg = {rows[0][0]: {"hooks": [], "routines": [], "inbound_fk": ["retained"], "consumers": []}}
    online = list(review.table_report(doc, data, sites, {}, pg))[1:]
    assert online[0][9] == "موجود" and online[0][4] == "تبعية قاعدة بيانات"
    assert online[1][9] == "غائب عن public المحلي"


def test_dynamic_targets_include_both_gate_pairs_and_each_soil_identifier():
    doc, _, _ = contract()
    by_name = {}
    for r in doc["dynamic"]:
        by_name.setdefault(Path(r["file"]).name, set()).update(r["targets"])
    assert by_name["activation_gate_core.py"] == {
        n + "_activation" + s
        for n in ("irr_f01_reservation", "satellite_cdse")
        for s in ("", "_events")
    }
    for num, attrs in [(2, ["_PRODUCT_IDS"]), (3, ["_ALLOWED"]), (4, ["_EVIDENCE", "_PRODUCTS"])]:
        path = Path(f"services/soil-service/p{num}_store.py")
        tree = ast.parse((review.ROOT / path).read_text(encoding="utf-8"))
        names = set()
        for node in tree.body:
            if not isinstance(node, ast.Assign) or ast.unparse(node.targets[0]) not in attrs:
                continue
            names.update(dict(ast.literal_eval(node.value)))
        if num == 4:
            names.add("soil_learning_attributions")
        assert names == by_name[path.name]


def test_v7_role_operation_cannot_quietly_disappear_or_change():
    doc, data, measured = contract()
    assert doc["additional"][0]["verb"] == "REVOKE"
    # This is a role occurrence after FROM, not a tenant table identifier.
    _, rows = review.verify(doc, data, measured)
    assert len(rows) == 44 and rows[-1]["status"] == "role"
    measured[-1][-1] = {**measured[-1][-1], "function": "unreviewed"}
    with pytest.raises(ValueError, match="dynamic SQL inventory"):
        review.verify(doc, data, measured)


def test_catalog_counters_not_present_do_not_become_fabricated_zeroes():
    doc, data, measured = contract()
    _, sites = review.verify(doc, data, measured)
    db = {
        doc["tables"][0]: {
            "routines": [],
            "hooks": [],
            "consumers": [],
            "inbound_fk": [],
            "scans": 1,
            "changes": 0,
        }
    }
    rows = list(review.table_report(doc, data, sites, {}, db))
    assert rows[1][-3:-1] == [1, 0]
    assert rows[2][-3:-1] == ["", ""]
    assert len(set(map(len, rows))) == 1


def test_market_visibility_is_a_single_reviewed_read_without_a_writer_grant():
    doc, data, measured = contract()
    for table in ("harvest_lots", "custody_chain_events"):
        assert data[table]["writers"] == ["sahool-platform"]
        key = table + "::mcp_servers"
        assert len(measured[0][key]) == 1
        assert measured[0][key][0][:2] == ["services/mcp_servers/market_db_authz.py", "<module>"]
        measured[0][key].append(["services/mcp_servers/other.py", "other", "changed"])
        with pytest.raises(ValueError, match=key):
            review.verify(doc, data, measured)
        measured[0][key].pop()
