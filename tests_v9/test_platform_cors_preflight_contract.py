"""MW-01 / PFE-03 (route-trace audit, 2026-12-05): the platform's CORS preflight admits
what the browser client actually sends.

The audit reproduced two refusals with the platform's own configuration:

* ``frontend/src/services/api/client.ts`` (makeClient) attaches ``X-Tenant-ID`` to every
  request, but ``PLATFORM_ALLOW_HEADERS`` did not list it, so EVERY cross-origin preflight —
  GET included — failed with "Disallowed CORS headers";
* seven platform routes are PATCH and the frontend calls them, but the middleware allowed
  only GET/POST/PUT/DELETE ("Disallowed CORS method").

No test sent a preflight to sahool-platform: the existing ones cover the auth app (PATCH +
X-MFA-Code) and raster (GET). These tests build the middleware from the platform's own
declaration (``allow_methods`` literal in ``api/main.py`` + ``PLATFORM_ALLOW_HEADERS``) and
derive the method set from the routers, so a new PATCH-like route or a new client header
cannot silently re-open the gap. A disallowed origin must still be refused.
"""

from __future__ import annotations

import ast
import os
import re
import sys

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = os.path.join(ROOT, "services", "sahool-platform", "api", "main.py")
ROUTERS = os.path.join(ROOT, "services", "sahool-platform", "api", "routers")
CLIENT_TS = os.path.join(ROOT, "frontend", "src", "services", "api", "client.ts")
ALLOWED = "https://app.sahool.example"
DENIED = "https://evil.example"
_HTTP_DECORATORS = {"get", "post", "put", "patch", "delete"}


def _cors_call() -> ast.Call:
    tree = ast.parse(open(MAIN, encoding="utf-8").read())
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_middleware"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "CORSMiddleware"
        ):
            return node
    raise AssertionError("CORSMiddleware registration not found in api/main.py")


def _declared_methods() -> list[str]:
    kw = {k.arg: k.value for k in _cors_call().keywords}
    assert isinstance(kw.get("allow_headers"), ast.Name), "allow_headers must stay the shared list"
    assert kw["allow_headers"].id == "PLATFORM_ALLOW_HEADERS"
    return list(ast.literal_eval(kw["allow_methods"]))


def _router_methods() -> set[str]:
    methods: set[str] = set()
    for name in sorted(os.listdir(ROUTERS)):
        if not name.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(ROUTERS, name), encoding="utf-8").read())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr in _HTTP_DECORATORS:
                    methods.add(dec.func.attr.upper())
                elif dec.func.attr == "api_route":
                    for k in dec.keywords:
                        if k.arg == "methods":
                            methods.update(m.upper() for m in ast.literal_eval(k.value))
    return methods


def _platform_headers() -> list[str]:
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    from shared.security.cors_policy import PLATFORM_ALLOW_HEADERS

    return PLATFORM_ALLOW_HEADERS


@pytest.fixture(scope="module")
def client():
    from starlette.applications import Starlette
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import Response
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def download(request):
        headers = {"X-Package-SHA256": "a" * 64, "X-Private": "hidden"}
        if not request.query_params.get("artifact_id"):
            headers["X-Artifact-Id"] = "existing"
        return Response(b"fixture", media_type="application/zip", headers=headers)

    app = Starlette(routes=[Route("/export", download)])
    config = {kw.arg: kw.value for kw in _cors_call().keywords}
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[ALLOWED],
        allow_credentials=True,
        allow_methods=_declared_methods(),
        allow_headers=_platform_headers(),
        expose_headers=ast.literal_eval(config["expose_headers"]),
    )
    return TestClient(app)


# The header set the browser client sends: makeClient adds X-Tenant-ID unconditionally,
# Axios adds Authorization/Content-Type, idempotent writes add Idempotency-Key.
CLIENT_HEADERS = "authorization,content-type,x-tenant-id,idempotency-key"


def _preflight(client, origin: str, method: str, headers: str = CLIENT_HEADERS):
    return client.options(
        "/api/v1/fields/f-1",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        },
    )


def test_client_still_sends_the_tenant_header():
    """Ties the header contract to its reason: if makeClient stops sending X-Tenant-ID,
    revisit whether the platform should keep admitting it."""
    src = open(CLIENT_TS, encoding="utf-8").read()
    assert re.search(r"headers\[['\"]X-Tenant-ID['\"]\]\s*=", src), "makeClient header changed"
    assert "X-Tenant-ID" in _platform_headers()


def test_every_router_method_is_allowed_by_cors():
    used = _router_methods()
    assert "PATCH" in used, "sanity: platform declares PATCH routes"
    missing = used - set(_declared_methods())
    assert not missing, f"router methods refused by CORS preflight: {sorted(missing)}"


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
def test_allowed_origin_preflight_admits_client_headers(client, method):
    r = _preflight(client, ALLOWED, method)
    assert r.status_code == 200, r.text
    assert r.headers["access-control-allow-origin"] == ALLOWED
    allowed = {h.strip().lower() for h in r.headers["access-control-allow-headers"].split(",")}
    assert {"authorization", "content-type", "x-tenant-id", "idempotency-key"} <= allowed


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_disallowed_origin_preflight_is_refused(client, method):
    r = _preflight(client, DENIED, method)
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_unlisted_header_is_still_refused(client):
    r = _preflight(client, ALLOWED, "GET", headers="authorization,x-forwarded-user")
    assert r.status_code == 400


@pytest.mark.parametrize("path", ["/export", "/export?artifact_id=existing"])
def test_package_response_exposes_only_receipt_headers_to_allowed_web_client(client, path):
    response = client.get(path, headers={"Origin": ALLOWED})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert response.headers["access-control-allow-credentials"] == "true"
    exposed = {
        h.strip().lower() for h in response.headers["access-control-expose-headers"].split(",")
    }
    assert exposed == {"x-artifact-id", "x-package-sha256"}
    assert response.headers["x-package-sha256"] == "a" * 64
    assert ("x-artifact-id" in response.headers) == ("?" not in path)
    # The browser blocks the entire response without an allowed origin.
    assert "access-control-allow-origin" not in client.get(path, headers={"Origin": DENIED}).headers
