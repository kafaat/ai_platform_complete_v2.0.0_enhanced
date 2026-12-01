#!/usr/bin/env python3
"""Runtime-chain static contract gate.

This does not replace live Docker E2E. It verifies static contracts for:
- tenant/auth live probes
- weather-signal-engine producer and the exported, caller-supplied daily-brief route
- raster-tiler-service as an internal tiler dependency
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

REQUIRED = {
    "tenant_live_script": (
        "scripts/e2e/tenant_auth_live_gate.py",
        ["current_field_state", "tenant_mismatch", "/api/rag/search", "/api/knowledge-graph/nodes"],
    ),
    "weather_signal_worker": (
        "services/weather-signal-engine/src/main.py",
        ["field_weather_overlay", "weather_signals", "build_signal_records"],
    ),
    "weather_signal_playbook": (
        "services/sahool-platform/core/decision_playbook.py",
        ["weather_signals", "spray_window_open"],
    ),
    "raster_tiler_readme": (
        "services/raster-tiler-service/README.md",
        ["raster-tiler-service", "TITILER_BASE_URL"],
    ),
    "raster_tiler_compose": (
        "docker-compose.v9.yml",
        # Host port is overridable (RASTER_TILER_HOST_PORT); loopback binding and default stay pinned.
        ["raster-tiler-service", "127.0.0.1:${RASTER_TILER_HOST_PORT:-8088}:8088"],
    ),
}


def daily_brief_consumer_failures(root: Path) -> list[str]:
    """Check the current route's call and result, not a token in retired code.

    Expect the exported router, a direct owner call, optional metadata key
    assignments and a return of that same object. The HTTP tests in
    services/sahool-platform/tests/test_productivity_router.py exercise the mount
    on api.main.app. Signals are supplied by the caller.
    """
    path = root / "services/sahool-platform/api/routers/productivity.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        return [f"daily_brief_consumer: cannot parse productivity router: {exc}"]
    # api.router_registry includes the module's final exported "router".
    # Its binding must remain the same object on which the endpoint was declared.
    router_bindings = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete))
        and any(
            isinstance(n, ast.Name) and n.id == "router" and isinstance(n.ctx, (ast.Store, ast.Del))
            for n in ast.walk(stmt)
        )
    ]
    factories = {
        alias.asname or alias.name
        for stmt in tree.body
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "fastapi"
        for alias in stmt.names
        if alias.name == "APIRouter"
    }
    if len(router_bindings) != 1 or not (
        isinstance(router_bindings[0], ast.Assign)
        and isinstance(router_bindings[0].value, ast.Call)
        and isinstance(router_bindings[0].value.func, ast.Name)
        and router_bindings[0].value.func.id in factories
    ):
        return ["daily_brief_consumer: expected the exported APIRouter binding"]
    builders = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "core.productivity_zones"
        for alias in node.names
        if alias.name == "build_daily_ai_brief"
    }
    endpoints = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(deco, ast.Call)
            and isinstance(deco.func, ast.Attribute)
            and isinstance(deco.func.value, ast.Name)
            and deco.func.value.id == "router"
            and deco.func.attr == "post"
            and deco.args
            and isinstance(deco.args[0], ast.Constant)
            and deco.args[0].value == "/api/v1/fields/{field_id}/daily-ai-brief"
            for deco in node.decorator_list
        )
    ]
    if len(endpoints) != 1 or router_bindings[0].lineno >= endpoints[0].lineno:
        return ["daily_brief_consumer: expected one registered daily-ai-brief endpoint"]
    body = list(endpoints[0].body)
    if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    failure = ["daily_brief_consumer: route does not return the current owner's result"]
    if len(body) < 2:
        return failure
    assignment = body[0]
    if not (
        isinstance(assignment, ast.Assign)
        and len(assignment.targets) == 1
        and isinstance(assignment.targets[0], ast.Name)
        and isinstance(assignment.value, ast.Call)
        and isinstance(assignment.value.func, ast.Name)
        and assignment.value.func.id in builders
    ):
        return failure
    keywords = {kw.arg: kw.value for kw in assignment.value.keywords}
    if not all(
        isinstance(keywords.get(name), ast.Attribute)
        and isinstance(keywords[name].value, ast.Name)
        and keywords[name].value.id == "payload"
        and keywords[name].attr == name
        for name in ("signals", "tasks")
    ):
        return ["daily_brief_consumer: signals/tasks are not forwarded from the request"]
    output = assignment.targets[0].id
    for stmt in body[1:-1]:
        if not (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Subscript)
            and isinstance(stmt.targets[0].value, ast.Name)
            and stmt.targets[0].value.id == output
            and isinstance(stmt.targets[0].slice, ast.Constant)
        ):
            return failure
    returned = body[-1]
    if (
        isinstance(returned, ast.Return)
        and isinstance(returned.value, ast.Name)
        and returned.value.id == output
    ):
        return []
    return failure


def main() -> int:
    failures: list[str] = daily_brief_consumer_failures(ROOT)
    for key, (path, needles) in REQUIRED.items():
        p = ROOT / path
        if not p.exists():
            failures.append(f"{key}: missing {path}")
            continue
        src = p.read_text(encoding="utf-8")
        for n in needles:
            if n not in src:
                failures.append(f"{key}: missing token {n!r} in {path}")
    out = ROOT / "docs/backend/runtime_contract_gate.generated.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "gate": "runtime-contract-gate",
                "passed": not failures,
                "failures": failures,
                "evidence_scope": "static_source_contracts",
                "runtime_verified": False,
                "daily_brief_signal_source": "caller_supplied",
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    if failures:
        print("runtime-contract-gate: FAIL")
        for f in failures:
            print("  -", f)
        return 1
    print("runtime-contract-gate: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
