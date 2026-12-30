"""ARCH-01 — a router that fails to import must not leave the service "ready".

Before this change ``register_routers`` logged the import error and continued, and ``/readyz``
checked the database only: a service that had lost a whole router still answered ready.
The registrar now records the failure in ``app.state.router_import_failures`` and ``/readyz``
depends on ``require_all_routers_loaded``. Liveness stays available on purpose.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]

# service -> the router module that declares /readyz
SERVICES = {
    "actuator-service": "health",
    "auth": "ops",
    "guardrails-engine": "health",
    "odoo-bridge": "health",
    "raster-service": "observability",
    "soil-service": "health",
    "supervisor-agent": "health",
    "tts-service": "health",
    "video-processor": "health",
}

GOOD = "from fastapi import APIRouter\nrouter = APIRouter()\n\n\n@router.get('/v1/good')\nasync def good():\n    return {'ok': True}\n"


def _load_registry(service: str):
    path = ROOT / "services" / service / "router_registry.py"
    name = "arch01_registry_" + service.replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _compose(
    service: str, tmp_path: Path, monkeypatch, modules: dict[str, str], *, required=None, env=None
):
    for name in ("SAHOOL_ENV", "SAHOOL_ROUTER_LOAD_POLICY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    package = tmp_path / "routers"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    for name, body in modules.items():
        (package / f"{name}.py").write_text(body, encoding="utf-8")
    for loaded in [m for m in sys.modules if m == "routers" or m.startswith("routers.")]:
        monkeypatch.delitem(sys.modules, loaded)
    monkeypatch.syspath_prepend(str(tmp_path))
    registry = _load_registry(service)
    app = FastAPI()

    @app.get("/healthz")
    async def healthz():
        return {"status": "alive"}

    # vegetation-analysis-service reads the same state inside its own /readyz handler.
    dependency = getattr(registry, "require_all_routers_loaded", None)
    if dependency is not None:

        @app.get("/readyz", dependencies=[Depends(dependency)])
        async def readyz():
            return {"status": "ready"}

    registered = registry.register_routers(
        app, required=frozenset(modules) if required is None else frozenset(required)
    )
    return app, registered


@pytest.mark.parametrize("service", sorted(SERVICES))
@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("raise ImportError('missing dependency at /secret/path')\n", "ImportError"),
        ("raise RuntimeError('postgres://user:pw@host/db')\n", "RuntimeError"),
    ],
)
def test_a_router_that_fails_to_import_makes_readiness_503_and_keeps_liveness(
    service, body, error, tmp_path, monkeypatch
):
    app, registered = _compose(service, tmp_path, monkeypatch, {"a_good": GOOD, "b_broken": body})
    assert registered == ["a_good"]
    assert app.state.router_import_failures == {"b_broken": error}
    client = TestClient(app)
    assert client.get("/healthz").status_code == 200
    assert client.get("/v1/good").status_code == 200
    ready = client.get("/readyz")
    assert ready.status_code == 503, ready.text
    detail = ready.json()["detail"]
    assert detail["reason"] == "router_import_failures"
    assert detail["router_import_failures"] == {"b_broken": error}
    # The exception message can carry paths or a DSN; only the class name is exposed.
    assert "secret" not in ready.text and "postgres://" not in ready.text


@pytest.mark.parametrize("service", sorted(SERVICES))
def test_all_routers_loaded_keeps_readiness_and_the_exact_route_set(service, tmp_path, monkeypatch):
    app, registered = _compose(service, tmp_path, monkeypatch, {"a_good": GOOD})
    assert registered == ["a_good"]
    assert app.state.router_import_failures == {}
    client = TestClient(app)
    assert client.get("/readyz").status_code == 200
    paths = {(tuple(sorted(r.methods)), r.path) for r in app.routes if hasattr(r, "methods")}
    assert ((("GET",), "/v1/good")) in paths


@pytest.mark.parametrize("service", sorted(SERVICES))
def test_a_missing_routers_package_is_a_readiness_failure_not_an_empty_success(
    service, tmp_path, monkeypatch
):
    for loaded in [m for m in sys.modules if m == "routers" or m.startswith("routers.")]:
        monkeypatch.delitem(sys.modules, loaded)
    # The registry imports ``shared``: load it before the path loses the repository root.
    registry = _load_registry(service)
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    monkeypatch.delenv("SAHOOL_ENV", raising=False)
    monkeypatch.delenv("SAHOOL_ROUTER_LOAD_POLICY", raising=False)
    app = FastAPI()
    assert registry.register_routers(app, required=frozenset()) == []
    assert app.state.router_import_failures == {"routers": "ModuleNotFoundError"}


@pytest.mark.parametrize(("service", "module"), sorted(SERVICES.items()))
def test_the_service_readyz_route_declares_the_router_readiness_dependency(service, module):
    source = (ROOT / "services" / service / "routers" / f"{module}.py").read_text(encoding="utf-8")
    declared = re.findall(r'@router\.get\(\s*"/readyz"[^)]*\)\s*\)?', source)
    assert len(declared) == 1, declared
    assert "Depends(require_all_routers_loaded)" in declared[0], declared
    assert "from router_registry import require_all_routers_loaded" in source


# ── Counter-review of ARCH-01: a capability can vanish without any import exception ──────────
ALL_SERVICES = sorted([*SERVICES, "vegetation-analysis-service"])
NO_ROUTER = "VALUE = 1\n"
EMPTY_ROUTER = "from fastapi import APIRouter\nrouter = APIRouter()\n"
NOT_A_ROUTER = "router = object()\n"


@pytest.mark.parametrize("service", ALL_SERVICES)
@pytest.mark.parametrize("body", [NO_ROUTER, EMPTY_ROUTER, NOT_A_ROUTER])
def test_a_module_that_exports_no_usable_router_is_a_readiness_failure(
    service, body, tmp_path, monkeypatch
):
    app, registered = _compose(service, tmp_path, monkeypatch, {"a_good": GOOD, "b_silent": body})
    assert registered == ["a_good"]
    assert app.state.router_import_failures == {"b_silent": "RouterNotExported"}
    assert TestClient(app).get("/readyz").status_code == (503 if service in SERVICES else 404)


@pytest.mark.parametrize("service", ALL_SERVICES)
def test_a_required_router_that_is_never_discovered_is_a_readiness_failure(
    service, tmp_path, monkeypatch
):
    app, registered = _compose(
        service, tmp_path, monkeypatch, {"a_good": GOOD}, required={"a_good", "session"}
    )
    assert registered == ["a_good"]
    assert app.state.router_import_failures == {"session": "RouterModuleMissing"}
    client = TestClient(app)
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == (503 if service in SERVICES else 404)


@pytest.mark.parametrize("service", ALL_SERVICES)
@pytest.mark.parametrize(
    ("modules", "required"),
    [
        ({"a_good": GOOD, "b_broken": "raise ImportError('x')\n"}, None),
        ({"a_good": GOOD, "b_silent": NO_ROUTER}, None),
        ({"a_good": GOOD}, {"a_good", "session"}),
    ],
)
def test_production_refuses_to_start_instead_of_serving_a_partial_api(
    service, modules, required, tmp_path, monkeypatch
):
    """The image and Compose health checks read /healthz, so 503 on /readyz would not stop them."""
    with pytest.raises(RuntimeError, match="refusing to start") as raised:
        _compose(
            service, tmp_path, monkeypatch, modules, required=required, env={"SAHOOL_ENV": "prod"}
        )
    assert "x" not in str(raised.value).split("refusing to start:")[1].replace(
        "RouterNotExported", ""
    )


@pytest.mark.parametrize("service", ALL_SERVICES)
def test_the_startup_policy_can_be_set_explicitly_either_way(service, tmp_path, monkeypatch):
    modules = {"a_good": GOOD, "b_silent": NO_ROUTER}
    app, _ = _compose(
        service,
        tmp_path,
        monkeypatch,
        modules,
        env={"SAHOOL_ENV": "production", "SAHOOL_ROUTER_LOAD_POLICY": "not_ready"},
    )
    assert app.state.router_import_failures == {"b_silent": "RouterNotExported"}


@pytest.mark.parametrize("service", ALL_SERVICES)
def test_explicit_fail_startup_applies_outside_production(service, tmp_path_factory, monkeypatch):
    with pytest.raises(RuntimeError, match="refusing to start"):
        _compose(
            service,
            tmp_path_factory.mktemp("strict"),
            monkeypatch,
            {"a_good": GOOD, "b_silent": NO_ROUTER},
            env={"SAHOOL_ROUTER_LOAD_POLICY": "fail_startup"},
        )


@pytest.mark.parametrize("service", ALL_SERVICES)
def test_a_complete_production_start_is_not_refused(service, tmp_path, monkeypatch):
    app, registered = _compose(
        service, tmp_path, monkeypatch, {"a_good": GOOD}, env={"SAHOOL_ENV": "production"}
    )
    assert registered == ["a_good"] and app.state.router_import_failures == {}


@pytest.mark.parametrize("service", ALL_SERVICES)
def test_the_declared_required_routers_are_exactly_the_modules_in_the_tree(service):
    """Removing a router is a deliberate edit of the declaration, not a silent disappearance."""
    registry = _load_registry(service)
    on_disk = {
        path.stem
        for path in (ROOT / "services" / service / "routers").glob("*.py")
        if path.stem != "__init__"
    }
    assert registry.REQUIRED_ROUTER_MODULES == on_disk


def test_the_consumer_of_health_is_liveness_so_readiness_alone_would_not_gate_traffic():
    """Records why production fails startup: every image health check probes /healthz."""
    for service in ALL_SERVICES:
        dockerfile = (ROOT / "services" / service / "Dockerfile").read_text(encoding="utf-8")
        probe = dockerfile[dockerfile.index("HEALTHCHECK") :]
        assert "/healthz" in probe and "/readyz" not in probe, service


@pytest.mark.parametrize("service", ALL_SERVICES)
def test_a_reentrant_registration_does_not_condemn_the_router_still_importing(
    service, tmp_path, monkeypatch
):
    """``main`` loaded under a second module name re-enters registration from inside a router.

    The inner pass sees that router half-imported (no ``router`` yet). It must leave it to the
    outer pass instead of reporting it missing, or production would refuse a healthy start.
    """
    reentrant = (
        "import sys\n"
        "from fastapi import APIRouter, FastAPI\n"
        "inner = sys.modules['arch01_registry_under_test'].register_routers(\n"
        "    FastAPI(), required=frozenset({'a_good', 'b_reentrant'}))\n"
        "router = APIRouter()\n\n\n"
        "@router.get('/v1/reentrant')\n"
        "async def reentrant():\n"
        "    return {'inner': inner}\n"
    )
    for name in ("SAHOOL_ROUTER_LOAD_POLICY",):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "production")
    package = tmp_path / "routers"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "a_good.py").write_text(GOOD, encoding="utf-8")
    (package / "b_reentrant.py").write_text(reentrant, encoding="utf-8")
    for loaded in [m for m in sys.modules if m == "routers" or m.startswith("routers.")]:
        monkeypatch.delitem(sys.modules, loaded)
    monkeypatch.syspath_prepend(str(tmp_path))
    registry = _load_registry(service)
    monkeypatch.setitem(sys.modules, "arch01_registry_under_test", registry)
    app = FastAPI()
    registered = registry.register_routers(app, required=frozenset({"a_good", "b_reentrant"}))
    assert registered == ["a_good", "b_reentrant"]
    assert app.state.router_import_failures == {}
    assert TestClient(app).get("/v1/reentrant").json() == {"inner": ["a_good"]}
