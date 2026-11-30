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


def _compose(service: str, tmp_path: Path, monkeypatch, modules: dict[str, str]):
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

    @app.get("/readyz", dependencies=[Depends(registry.require_all_routers_loaded)])
    async def readyz():
        return {"status": "ready"}

    registered = registry.register_routers(app)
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
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    registry = _load_registry(service)
    app = FastAPI()
    assert registry.register_routers(app) == []
    assert app.state.router_import_failures == {"routers": "ModuleNotFoundError"}


@pytest.mark.parametrize(("service", "module"), sorted(SERVICES.items()))
def test_the_service_readyz_route_declares_the_router_readiness_dependency(service, module):
    source = (ROOT / "services" / service / "routers" / f"{module}.py").read_text(encoding="utf-8")
    declared = re.findall(r'@router\.get\(\s*"/readyz"[^)]*\)\s*\)?', source)
    assert len(declared) == 1, declared
    assert "Depends(require_all_routers_loaded)" in declared[0], declared
    assert "from router_registry import require_all_routers_loaded" in source
