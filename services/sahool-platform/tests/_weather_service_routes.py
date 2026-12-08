"""Routes weather-service registers at import, read from its source with ``ast``.

Shared by the weather guards (p0 raster-weather evidence, p1 boundary, p3 realization) so the
parsing rule lives in one place.
"""

from __future__ import annotations

import ast
from pathlib import Path


def _route_path(call: ast.Call) -> str | None:
    if call.args and isinstance(call.args[0], ast.Constant):
        value = call.args[0].value
    else:
        value = next(
            (
                kw.value.value
                for kw in call.keywords
                if kw.arg == "path" and isinstance(kw.value, ast.Constant)
            ),
            None,
        )
    return value if isinstance(value, str) else None


def registered_routes(path: Path) -> set[tuple[str, str]]:
    """(METHOD, path) for every route registered at module level in ``path``.

    Parsed, not matched as text. Only two forms count, and only directly in the module body:
    ``app.<method>("<path>", ...)(handler)`` statements and ``@app.<method>("<path>", ...)``
    decorators on top-level functions. The path may be the first positional argument or the
    ``path=`` keyword; other keyword arguments (``responses=`` and the like, the change that
    broke the text match after #1767) do not affect the result.

    Anything else is not counted: a commented-out line, a call inside an ``if`` or a function,
    and also a registration inside a module-level ``try``/``except``, which does run at import.
    That last case is a conservative false red; weather-service registers no route that way.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    calls: list[ast.expr] = []
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            calls.append(node.value.func)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            calls.extend(node.decorator_list)
    routes: set[tuple[str, str]] = set()
    for call in calls:
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "app"
        ):
            route = _route_path(call)
            if route is not None:
                routes.add((call.func.attr.upper(), route))
    return routes
