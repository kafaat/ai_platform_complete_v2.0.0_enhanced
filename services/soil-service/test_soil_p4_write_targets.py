"""Check the exact identifiers supplied by every current P4/P5/P6 writer."""

import ast
from pathlib import Path

import p4_store
import pytest


def test_routes_match_storage_contracts():
    calls = set()
    # What the routes actually write, per family and table: the allowlist must equal it, so
    # widening an allowed column set without a route that needs it fails here.
    used = {"evidence": {}, "products": {}}
    for filename in ["p4_workflow", "p5_certification", "p6_certification"]:
        source = Path(__file__).parent / "routers" / (filename + ".py")
        for call in ast.walk(ast.parse(source.read_text())):
            if not isinstance(call, ast.Call):
                continue
            name = ast.unparse(call.func)
            if name not in {"_save_evidence", "p4_store.save"}:
                continue
            kwargs = {arg.arg: arg.value for arg in call.keywords}
            table = ast.literal_eval(kwargs["table"])
            ident = ast.literal_eval(kwargs["id_column"])
            extra = {ast.literal_eval(k) for k in kwargs["extra"].keys}
            policy = p4_store._EVIDENCE if name == "_save_evidence" else p4_store._PRODUCTS
            p4_store._validate_write(policy, table, ident, extra)
            calls.add(table)
            family = used["evidence" if name == "_save_evidence" else "products"]
            seen_ident, seen_extra = family.setdefault(table, (ident, set()))
            assert seen_ident == ident
            seen_extra |= extra
    assert calls == set(p4_store._EVIDENCE) | set(p4_store._PRODUCTS)
    assert len(calls) == 7
    for family, policy in (("evidence", p4_store._EVIDENCE), ("products", p4_store._PRODUCTS)):
        assert used[family] == {t: (i, set(e)) for t, (i, e) in policy.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["save", "insert_p4_evidence"])
@pytest.mark.parametrize(
    "wrong", ["table", "identity", "extra", "contract_plus_extra", "other_family"]
)
async def test_invalid_target_stops_before_pool(operation, wrong):
    args = dict(
        table="soil_execution_records", id_column="execution_id", extra={"action_type": "x"}
    )
    product = dict(table="soil_learning_datasets", id_column="dataset_id", extra={"name": "x"})
    if (operation == "save") != (wrong == "other_family"):
        args = product
    if wrong == "table":
        args["table"] = "users"
    if wrong == "identity":
        args["id_column"] = "tenant_id"
    if wrong == "extra":
        args["extra"] = {"unexpected": 0}
    if wrong == "contract_plus_extra":
        # Every contracted column plus one more: a reversed subset check would let it through.
        policy = p4_store._PRODUCTS if operation == "save" else p4_store._EVIDENCE
        allowed = policy[args["table"]][1]
        args["extra"] = {**{column: "x" for column in allowed}, "tenant_id": "other"}
    with pytest.raises(ValueError, match="unsupported_soil_write"):
        await getattr(p4_store, operation)(
            None, record_id="r", tenant_id="t", field_id="f", payload={}, **args
        )
