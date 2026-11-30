"""ARCH-01 — the router-load policy reaches every Compose service that registers routers.

The policy is read from the container's own environment. Six of the ten services received
neither ``SAHOOL_ROUTER_LOAD_POLICY`` nor ``SAHOOL_ENV`` from ``docker-compose.v9.yml``, so the
production refusal never applied to them there. This reads the Compose file; it does not prove
what any deployed image loads.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = "${SAHOOL_ROUTER_LOAD_POLICY:-fail_startup}"


def _registering_services() -> dict[str, dict]:
    """Compose services whose image is built from a service directory with a router registry."""
    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    found = {}
    for name, service in compose["services"].items():
        build = service.get("build")
        dockerfile = build.get("dockerfile", "") if isinstance(build, dict) else ""
        # A service with its own ``command`` (the raster workers) runs a worker entrypoint from
        # the same image, not the HTTP app that registers routers.
        if service.get("command"):
            continue
        if (ROOT / Path(dockerfile).parent / "router_registry.py").is_file():
            found[name] = service
    return found


def test_every_service_with_a_router_registry_is_found():
    registries = {p.parent.name for p in (ROOT / "services").glob("*/router_registry.py")}
    built = {Path(s["build"]["dockerfile"]).parent.name for s in _registering_services().values()}
    assert registries and registries == built


def test_each_of_them_receives_the_policy_defaulting_to_refusal():
    missing = {
        name: (service.get("environment") or {}).get("SAHOOL_ROUTER_LOAD_POLICY")
        for name, service in _registering_services().items()
        if (service.get("environment") or {}).get("SAHOOL_ROUTER_LOAD_POLICY") != EXPECTED
    }
    assert missing == {}
