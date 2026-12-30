"""Reject stale asyncpg bindings before an image can be paired with the wrong ACL."""

from __future__ import annotations

import ast
from functools import cache

from scripts.staging.writer_cutover import ROOT, records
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


def verify():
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
