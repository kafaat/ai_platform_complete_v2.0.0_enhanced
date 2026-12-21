"""Contract: the local dependency cache for Docker builds stays local, pinned and opt-in.

``scripts/dev/compose.local-cache.yml`` runs devpi and apt-cacher-ng on developer machines.
Builds reach them through ``build.network: sahool-lcache``, so no cache port may be published
beyond 127.0.0.1. Its images must be built from digest-pinned bases. The helpers pass
``PIP_TRUSTED_HOST`` only for the plain-HTTP local devpi, and the ``DEBIAN_MIRROR`` value
must fit the Dockerfiles' existing ``deb.debian.org`` rewrite. These are static checks: they
prove nothing about the cache working at runtime.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "scripts" / "dev" / "compose.local-cache.yml"
HELPERS = (
    ROOT / "scripts" / "dev" / "local_build.sh",
    ROOT / "scripts" / "dev" / "local_build.ps1",
)
APT_URL = "http://apt-cacher-ng:3142/deb.debian.org"
PIP_URL = "http://devpi:3141/root/pypi/+simple/"
_FROM = re.compile(r"^\s*FROM\s+(\S+)", re.MULTILINE)


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def test_cache_ports_bind_loopback_only():
    for name, svc in _services().items():
        for port in svc.get("ports") or []:
            assert isinstance(port, str) and port.startswith("127.0.0.1:"), (
                f"{name}: port {port!r} must be published on 127.0.0.1 only"
            )


def test_cache_images_are_digest_pinned():
    for name, svc in _services().items():
        inline = (svc.get("build") or {}).get("dockerfile_inline") or ""
        bases = _FROM.findall(inline)
        assert bases, f"{name}: expected an inline Dockerfile with a pinned base"
        for base in bases:
            assert re.search(r":[\w.-]*\d[\w.-]*@sha256:[0-9a-f]{64}$", base), (
                f"{name}: base {base} must carry a version tag and an sha256 digest"
            )
        image = svc.get("image", "")
        assert image and not image.endswith(":latest") and ":" in image, f"{name}: image {image!r}"
    assert "devpi-server==" in _services()["devpi"]["build"]["dockerfile_inline"]


def test_helpers_build_on_the_cache_network_with_the_docker_driver():
    for helper in HELPERS:
        text = helper.read_text(encoding="utf-8")
        assert "network: $Network" in text or "network: $NETWORK" in text, helper.name
        assert "BUILDX_BUILDER" in text and "COMPOSE_PARALLEL_LIMIT" in text, helper.name
        for forbidden in (
            "docker-compose.production.yml",
            "railway.json",
            "railway.toml",
            "nixpacks",
        ):
            assert forbidden not in text, f"{helper.name} names {forbidden}"
        assert APT_URL in text and PIP_URL in text, helper.name
        assert "0.0.0.0" not in text, helper.name


def test_debian_mirror_value_fits_the_dockerfile_rewrite():
    dockerfile = (ROOT / "services" / "raster-tiler-service" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "s|http://deb.debian.org/debian|${DEBIAN_MIRROR%/}/debian|g" in dockerfile
    rewritten = "http://deb.debian.org/debian".replace("http://deb.debian.org", APT_URL.rstrip("/"))
    assert rewritten == "http://apt-cacher-ng:3142/deb.debian.org/debian"
