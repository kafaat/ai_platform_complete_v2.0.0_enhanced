"""Reject stale asyncpg bindings before an image can be paired with the wrong ACL."""

from __future__ import annotations

import ast
import json
from functools import cache

from scripts.staging.writer_cutover import MANIFEST, ROOT, records
from shared.owner_calls import routine


@cache
def source(path):
    return ast.parse((ROOT / path).read_text(encoding="utf-8"))


def measured(path):
    tree = source(path)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        if isinstance(node.func, ast.Name) and node.func.id == "take_lock":
            query = node.args[1]
            if isinstance(query, ast.Constant) and "FROM fields " in query.value:
                yield query.value
            continue
        if not isinstance(node.func, ast.Attribute) or "owner_db(" not in ast.unparse(
            node.func.value
        ):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Constant):
            yield arg.value
        elif isinstance(arg, ast.Name) and arg.id == "_WORKFLOW_UPSERT_SQL":
            yield next(
                n.value.value
                for n in tree.body
                if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == arg.id
            )
        elif isinstance(arg, ast.Call) and ast.unparse(arg) == "adjacency_sql()":
            yield next(
                n.body[-1].value.value
                for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "adjacency_sql"
            )
        elif isinstance(arg, ast.BinOp) and path.endswith("projection.py"):
            select = next(
                n.value
                for n in ast.walk(tree)
                if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "version_guard"
            )
            for choice in (select.body, select.orelse):
                yield arg.left.value + choice.value
        elif isinstance(arg, ast.BinOp) and path.endswith("harvest_models.py"):
            yield arg.left.value + arg.right.body.value
        elif (
            isinstance(arg, ast.Name)
            and arg.id == "op"
            and path.endswith("field_commands/fields.py")
        ):
            select = next(
                n.value
                for n in ast.walk(tree)
                if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "op"
            )
            yield select.body.value
            yield select.orelse.value
        elif isinstance(arg, ast.JoinedStr) and path.endswith(
            ("/harvest_models.py", "/routers/fields.py")
        ):
            # The app materializes three farm visibility branches and one field projection.
            # See test_owner_call_variants.py for the real expansion, without eval().
            continue
        else:
            raise ValueError(f"Unreviewed parameterized owner statement at {path}:{node.lineno}")


# The owner has authorized review of these five fixed call sites only, not a
# broader table ACL. Their SQL hashes are independently pinned here; changing
# both a source and manifest cannot silently substitute a different binding.
_BMS_PATH = "services/sahool-platform/api/persisted_canonical_repositories.py"
_RESERVATION_PATH = "services/sahool-platform/api/irrigation_authoritative_reservation.py"
_SCOPE_ARGS = ("tenant_id", "project_id", "energy_system_id")
_PENDING_ENERGY_SITES = (
    (
        "bms_read",
        "op_09642f6a7b805a68560e0e9d1dcc64dd184b0a1cb318a123",
        _BMS_PATH,
        "load_certified_battery_observation",
        None,
        "fetch",
        "conn",
        _SCOPE_ARGS,
    ),
    (
        "write_lock",
        "op_da8e93a7694948e455400f34d7d1b4381385e3aa17b5c96b",
        _RESERVATION_PATH,
        "_shared_battery_current_owner",
        "_SHARED_BATTERY_WRITE_LOCK_SQL",
        "fetch",
        "db",
        _SCOPE_ARGS,
    ),
    (
        "read_lock",
        "op_6ff9e58b35e414fa1a68c4afa8df92e75b71ff912f95bdab",
        _RESERVATION_PATH,
        "_shared_battery_current_owner",
        "_SHARED_BATTERY_READ_LOCK_SQL",
        "fetch",
        "db",
        _SCOPE_ARGS,
    ),
    (
        "capability_read",
        "op_4e90ff8509feb93dee387415942c6662e6a7c63f3b015280",
        _RESERVATION_PATH,
        "_shared_battery_current_owner",
        "_SHARED_BATTERY_CAPABILITY_SQL",
        "fetchrow",
        "db",
        _SCOPE_ARGS,
    ),
    (
        "append",
        "op_c9ddabde945b018a3d70a4c3c9fc53e3f785e4d1d1e34be6",
        _RESERVATION_PATH,
        "reserve_shared_battery_energy",
        "_SHARED_BATTERY_APPEND_SQL",
        "fetchval",
        "owner_db(conn)",
        (
            "UUID(scope['tenant_id'])",
            "UUID(scope['energy_system_id'])",
            "UUID(scope['battery_id'])",
            "json.dumps({idempotency_key: receipt}, allow_nan=False)",
            "json.dumps(ledger, allow_nan=False)",
        ),
    ),
)


def _single(items):
    matches = list(items)
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous pending energy binding")
    return matches[0]


def _pending_site_sql(path, fn, constant, method, receiver, arguments):
    tree = source(path)
    function = _single(
        node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == fn
    )
    if constant is None:
        # The existing BMS read embeds its one literal directly in conn.fetch.
        sql = _single(
            node.args[0].value
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and node.args
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == method
            and ast.unparse(node.func.value) == receiver
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        )

        def arg_matches(arg):
            return isinstance(arg, ast.Constant) and arg.value == sql
    else:
        sql = _single(
            node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == constant
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )

        def arg_matches(arg):
            return isinstance(arg, ast.Name) and arg.id == constant

    # Exactly one usage at the declared function and method. Search the entire
    # module so an extra call outside that function cannot evade the review.
    call = _single(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and node.args and arg_matches(node.args[0])
    )
    if (
        call not in ast.walk(function)
        or not isinstance(call.func, ast.Attribute)
        or call.func.attr != method
        or ast.unparse(call.func.value) != receiver
        or tuple(ast.unparse(arg) for arg in call.args[1:]) != arguments
        or call.keywords
    ):
        raise ValueError(f"Pending energy call-site drift: {path}::{fn}")
    return sql


def verify_pending_energy():
    """Review metadata, never installer input. Strict energy remains blocked."""
    doc = json.loads(MANIFEST.read_text(encoding="utf-8"))
    pending = doc.get("pending_energy_operations", {})
    expected_names = {site[1] for site in _PENDING_ENERGY_SITES}
    ops = pending.get("operations", {})
    if (
        set(pending) != {"status", "operations"}
        or pending["status"] != "blocked_acl_review"
        or set(ops) != expected_names
        or set(ops) & set(doc["operations"])
    ):
        raise ValueError("Pending energy registration is incomplete or activated")
    for (
        purpose,
        name,
        path,
        fn,
        constant,
        method,
        receiver,
        arguments,
    ) in _PENDING_ENERGY_SITES:
        sql = _pending_site_sql(path, fn, constant, method, receiver, arguments)
        if routine(sql) != name or ops[name] != {
            "purpose": purpose,
            "sql": sql,
            "calls": [f"{path}::{fn}"],
        }:
            raise ValueError(f"Pending energy SQL drift: {purpose}")

    # Pending metadata must not permit removal of the current strict denial.
    for path, fn in (
        (_BMS_PATH, "load_certified_battery_observation"),
        (_RESERVATION_PATH, "_shared_battery_current_owner"),
    ):
        function = _single(
            node
            for node in source(path).body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == fn
        )
        body = function.body
        denial = _single(
            node
            for node in body
            if isinstance(node, ast.If)
            and ast.unparse(node.test) == "owner_calls_required()"
            and len(node.body) == 1
            and isinstance(node.body[0], ast.Raise)
        )
        if any(
            isinstance(call, ast.Await)
            for stmt in body[: body.index(denial)]
            for call in ast.walk(stmt)
        ):
            raise ValueError(f"Pending energy strict denial follows await: {path}::{fn}")
    return len(ops)


def verify():
    verify_pending_energy()
    expected = set()
    observed = set()
    ops = records()
    for name, op in ops.items():
        for call in op["calls"]:
            path, fn = call.split("::")
            if (
                path.endswith("harvest_models.py")
                and fn == "check_lot_write"
                and "harvest_lots" in op["sql"]
            ) or fn == "update_field":
                continue
            expected.add((path, name))
    for path in sorted({p for p, _ in expected}):
        observed.update((path, routine(s)) for s in measured(path))
    if expected != observed:
        raise ValueError(f"Owner routine drift: {sorted(expected ^ observed)}")
    return len({name for _, name in observed})


if __name__ == "__main__":
    print("verified embedded owner routine bindings:", verify())
