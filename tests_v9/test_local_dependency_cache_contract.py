"""Contract: the local dependency cache for Docker builds stays local, pinned and opt-in.

``scripts/dev/compose.local-cache.yml`` runs devpi and apt-cacher-ng on developer machines.
Builds reach them through a dedicated buildx builder (``docker-container`` driver attached to
the ``sahool-lcache`` network with ``--driver-opt network=``). BuildKit rejects a user-defined
``build.network``, so that route is pinned out. No cache port may be published beyond
127.0.0.1, and the cache images are built from digest-pinned bases.

The helper tests run ``local_build.sh`` against a stub ``docker`` (an exported bash function).
They check the script's control flow, not Docker: nothing here proves that the cache works
at runtime.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "scripts" / "dev" / "compose.local-cache.yml"
SH = ROOT / "scripts" / "dev" / "local_build.sh"
PS1 = ROOT / "scripts" / "dev" / "local_build.ps1"
APT_URL = "http://apt-cacher-ng:3142/deb.debian.org"
PIP_URL = "http://devpi:3141/root/pypi/+simple/"
_FROM = re.compile(r"^\s*FROM\s+(\S+)", re.MULTILINE)


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def test_cache_ports_bind_loopback_only_and_no_host_network():
    text = COMPOSE.read_text(encoding="utf-8")
    assert "network_mode" not in text, (
        "no network_mode in the cache stack: BuildKit cannot use it for builds, and the "
        "cache network is reached through the docker-container builder"
    )
    assert not re.search(r"^\s*network:\s*host\b", text, re.MULTILINE)
    for name, svc in _services().items():
        assert "network_mode" not in svc, (
            f"{name}: the caches join the sahool-lcache network, never host or another container's"
        )
        assert (svc.get("build") or {}).get("network") in (None,), name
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


@pytest.mark.parametrize("helper", [SH, PS1], ids=lambda p: p.name)
def test_helpers_use_a_docker_container_builder_on_the_cache_network(helper):
    text = helper.read_text(encoding="utf-8")
    assert "docker-container" in text, helper.name
    assert re.search(r"network=\$(NETWORK|Network)", text), helper.name
    assert re.search(r"moby/buildkit:v[\d.]+@sha256:[0-9a-f]{64}", text), helper.name
    assert "--builder" in text and "COMPOSE_PARALLEL_LIMIT" in text, helper.name
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"buildx[\"', ]+use\b", code), f"{helper.name} must not run buildx use"
    assert not re.search(r"^\s*network:", text, re.MULTILINE), f"{helper.name}: no build.network"
    for forbidden in ("docker-compose.production.yml", "railway.json", "railway.toml", "nixpacks"):
        assert forbidden not in text, f"{helper.name} names {forbidden}"
    assert APT_URL in text and PIP_URL in text, helper.name
    assert "0.0.0.0" not in text, helper.name


def test_debian_mirror_value_fits_the_dockerfile_rewrite():
    dockerfile = (ROOT / "services" / "raster-tiler-service" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "s|http://deb.debian.org/debian|${DEBIAN_MIRROR%/}/debian|g" in dockerfile
    rewritten = "http://deb.debian.org/debian".replace("http://deb.debian.org", APT_URL)
    assert rewritten == "http://apt-cacher-ng:3142/deb.debian.org/debian"


# ── helper control flow against a stub docker ─────────────────────────────────────────────

_STUB = r"""
docker() {
  printf '%s\n' "$*" >>"$STUB_LOG"
  case "$*" in
    "buildx inspect --bootstrap"*) ;;
    "buildx inspect"*) [ "${STUB_NO_BUILDER:-0}" = 1 ] && return 1 ;;
  esac
  case "$*" in
    "buildx inspect"*)
      printf 'Name: sahool-lcache\nDriver: %s\nDriver Options: network="sahool-lcache"\n' \
        "${STUB_DRIVER:-docker-container}"
      [ -n "${STUB_FLAGS:-}" ] && printf 'BuildKit daemon flags: %s\n' "$STUB_FLAGS"
      return 0 ;;
    "buildx build"*) return "${STUB_PROBE_RC:-0}" ;;
    *docker-compose.v9.yml*) return "${STUB_BUILD_RC:-0}" ;;
  esac
  return 0
}
export -f docker
exec bash "$SCRIPT" "$@"
"""


def _run(tmp_path: Path, *args: str, **env: str) -> tuple[int, list[str], str]:
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    log = tmp_path / "docker.log"
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir(exist_ok=True)
    full_env = {
        **os.environ,
        "STUB_LOG": str(log),
        "SCRIPT": str(SH),
        "TMPDIR": str(tmpdir),
        "TESTED_SHA": "0" * 40,
        **env,
    }
    proc = subprocess.run(
        ["bash", "-c", _STUB, "stub", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=full_env,
        timeout=60,
    )
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return proc.returncode, lines, proc.stdout + proc.stderr


def _v9_builds(lines: list[str]) -> list[str]:
    return [line for line in lines if "docker-compose.v9.yml" in line]


def test_cache_build_runs_probe_then_service_with_the_builder(tmp_path):
    rc, lines, out = _run(tmp_path, "raster-tiler-service")
    assert rc == 0, out
    probe = [i for i, line in enumerate(lines) if line.startswith("buildx build")]
    builds = [i for i, line in enumerate(lines) if "docker-compose.v9.yml" in line]
    assert probe and builds and probe[0] < builds[0]
    assert "--builder sahool-lcache" in lines[probe[0]]
    assert f"DEBIAN_MIRROR={APT_URL}" in lines[probe[0]]
    build = lines[builds[0]]
    assert "--builder sahool-lcache" in build and f"PIP_INDEX_URL={PIP_URL}" in build
    assert "PIP_TRUSTED_HOST=devpi" in build
    assert not any(" use " in f" {line} " for line in lines if line.startswith("buildx"))
    assert list((tmp_path / "tmp").iterdir()) == [], "temporary probe files must be removed"


def test_failed_probe_gates_the_service_build(tmp_path):
    rc, lines, _ = _run(tmp_path, "raster-tiler-service", STUB_PROBE_RC="5")
    assert rc == 5
    assert _v9_builds(lines) == []
    assert list((tmp_path / "tmp").iterdir()) == []


def test_build_failure_exit_code_propagates(tmp_path):
    rc, _, _ = _run(tmp_path, "raster-tiler-service", STUB_BUILD_RC="7")
    assert rc == 7


def test_direct_uses_no_cache_and_no_trusted_host(tmp_path):
    rc, lines, out = _run(tmp_path, "--direct", "raster-tiler-service")
    assert rc == 0, out
    assert not any("compose.local-cache.yml" in line for line in lines)
    assert not any(line.startswith("buildx") for line in lines)
    (build,) = _v9_builds(lines)
    assert "devpi" not in build and "apt-cacher-ng" not in build
    assert "PIP_TRUSTED_HOST" not in build and "--builder" not in build
    assert "PIP_INDEX_URL=https://pypi.org/simple" in build


def test_missing_builder_is_created_on_the_cache_network(tmp_path):
    rc, lines, out = _run(tmp_path, "--probe-only", STUB_NO_BUILDER="1")
    assert rc == 0, out
    (create,) = [line for line in lines if line.startswith("buildx create")]
    assert "--driver docker-container" in create
    assert "--driver-opt network=sahool-lcache" in create
    assert _v9_builds(lines) == []


def test_wrong_builder_driver_stops_before_any_build(tmp_path):
    rc, lines, _ = _run(tmp_path, "raster-tiler-service", STUB_DRIVER="docker")
    assert rc == 3
    assert not any(line.startswith("buildx build") for line in lines)
    assert _v9_builds(lines) == []


def test_probe_only_and_direct_exclude_each_other(tmp_path):
    rc, lines, _ = _run(tmp_path, "--probe-only", "--direct", "x")
    assert rc == 2 and lines == []


@pytest.mark.parametrize("helper", [SH, PS1], ids=lambda p: p.name)
def test_builder_is_created_with_the_worker_on_the_builder_network(helper):
    text = helper.read_text(encoding="utf-8")
    start = text.index('"buildx", "create"' if helper is PS1 else "docker buildx create")
    create = text[start : start + 400]
    assert "--oci-worker-net=host" in create, helper.name
    assert "BuildKit daemon flags:" in text and "docker buildx rm" in text, helper.name


def test_printed_daemon_flags_without_worker_net_host_stop_the_run(tmp_path):
    rc, lines, out = _run(tmp_path, "raster-tiler-service", STUB_FLAGS="--debug")
    assert rc == 3 and "--oci-worker-net=host" in out
    assert not any(line.startswith("buildx build") for line in lines)


def test_printed_daemon_flags_with_worker_net_host_pass(tmp_path):
    rc, _, out = _run(tmp_path, "--probe-only", STUB_FLAGS="--oci-worker-net=host --debug")
    assert rc == 0, out


def test_failed_probe_says_to_recreate_the_builder(tmp_path):
    rc, _, out = _run(tmp_path, "--probe-only", STUB_PROBE_RC="9")
    assert rc == 9
    assert "docker buildx rm sahool-lcache" in out


@pytest.mark.parametrize(
    "service", ["sahool-knowledge-graph", "sahool-rag-retrieval", "model-registry-adapter"]
)
def test_services_that_cannot_trust_devpi_are_refused_in_cache_mode(tmp_path, service):
    rc, lines, out = _run(tmp_path, service)
    assert rc == 4 and lines == [] and "--direct" in out
    rc, lines, out = _run(tmp_path, "--direct", service)
    assert rc == 0, out
    assert _v9_builds(lines)


def test_powershell_refuses_the_same_services():
    text = PS1.read_text(encoding="utf-8")
    assert "knowledge-graph|rag-retrieval|model-registry-adapter" in text
