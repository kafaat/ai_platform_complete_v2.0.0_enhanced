#!/usr/bin/env python3
"""Static guard for internal S2S routes and GraphQL read facade security."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLATFORM_MAIN = ROOT / "services/sahool-platform/api/main.py"
PLATFORM_INTERNAL = ROOT / "services/sahool-platform/api/routers/internal_service.py"
KG_MAIN = ROOT / "services/knowledge-graph/main.py"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _decorated_function_source(path: Path, route: str) -> str:
    txt = _text(path)
    tree = ast.parse(txt, filename=str(path))
    lines = txt.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and dec.args
                and isinstance(dec.args[0], ast.Constant)
                and dec.args[0].value == route
            ):
                start = min(
                    [getattr(d, "lineno", node.lineno) for d in node.decorator_list] + [node.lineno]
                )
                end = getattr(node, "end_lineno", node.lineno)
                return "\n".join(lines[start - 1 : end])
    raise SystemExit(f"route not found: {path}:{route}")


def main() -> int:
    service_guard = _text(ROOT / "services/sahool-platform/api/service_token_auth.py")
    for route in ["/internal/fields/{field_id}/state", "/internal/events/ai-advice"]:
        src = _decorated_function_source(PLATFORM_INTERNAL, route)
        if route == "/internal/fields/{field_id}/state":
            router_source = _text(PLATFORM_INTERNAL)
            if (
                "Depends(_require_field_state_service)" not in src
                or "_require_service_token(x_agent_token)" not in router_source
                or "verify_actuator_water_preopen(request, tenant_id)" not in router_source
                or not re.search(r"verify_request_tenant\(\s*ACTUATOR_WATER\s*,", service_guard)
            ):
                raise SystemExit(
                    "internal field state needs legacy service and pre-open assertion checks"
                )
        elif "Depends(_require_service_token)" not in src:
            raise SystemExit(f"internal route missing service-token dependency: {route}")
        # W0-05 (fields-5/routes-5): the shared token alone must not choose the tenant.
        if "verify_platform_internal_tenant" not in src:
            raise SystemExit(f"internal route missing tenant-assertion check: {route}")
        if (
            'Header(None, alias="X-Agent-Token")' not in service_guard
            and "X-Agent-Token" not in service_guard
        ):
            raise SystemExit("platform service-token guard does not reference X-Agent-Token")
    kg = _text(KG_MAIN)
    graphql_src = _decorated_function_source(KG_MAIN, "/graphql")
    # F180-N06 (ADR-0053): the read proves its tenant (signed assertion or verified user
    # token), a bare X-Tenant-Id (require_trusted_tenant) no longer does.
    if "require_trusted_tenant" in kg:
        raise SystemExit("knowledge-graph trusts a bare X-Tenant-Id (require_trusted_tenant)")
    if (
        "Depends(require_kg_tenant)" not in graphql_src
        or kg.count("Depends(require_kg_tenant)") < 2
    ):
        raise SystemExit(
            "knowledge-graph reads (/graphql, GET /v1/edges) miss the signed-tenant check"
        )
    required = [
        "require_internal_tenant(KG_TENANT)",
        "_assert_graphql_query_budget(req.query)",
        "MAX_GRAPHQL_DEPTH",
        "MAX_GRAPHQL_TOKENS",
        "MAX_GRAPHQL_QUERY_BYTES",
        "graphql_introspection_disabled",
    ]
    for needle in required:
        if needle not in kg and needle not in graphql_src:
            raise SystemExit(f"GraphQL security control missing: {needle}")
    print("internal_graphql_security_guard_ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
