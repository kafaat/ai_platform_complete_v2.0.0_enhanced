"""Guard: pip Dockerfiles default to official PyPI, with Alibaba mirror override.

This replaces the stale Tencent-mirror decision. Build-time dependency resolution should
not be pinned to Tencent by default; operators can still select Alibaba Cloud PyPI with
``--build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/`` or any private
mirror. Every pip install in Dockerfiles must include explicit retry/timeout controls so
PyPI or mirror flakiness is bounded and observable.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_SCAN_DIRS = ["services", "agents", "bots"]
_PYPI = "https://pypi.org/simple"
_ALIBABA = "https://mirrors.aliyun.com/pypi/simple/"
_TENCENT = "mirrors.cloud.tencent.com/pypi/simple"
_MIN_PIP_DOCKERFILES = 25

_ARG_INDEX = re.compile(r"^\s*ARG\s+PIP_INDEX_URL=(\S+)", re.MULTILINE)
_PIP_INSTALL_LINE = re.compile(r"^.*(?:python\s+-m\s+)?pip\s+install\b.*$", re.MULTILINE)


def _pip_dockerfiles() -> list[Path]:
    out: list[Path] = []
    for d in _SCAN_DIRS:
        base = _ROOT / d
        if not base.is_dir():
            continue
        for df in base.rglob("Dockerfile*"):
            if ".claude" in df.parts:
                continue
            try:
                text = df.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if "pip install" in text:
                out.append(df)
    return sorted(out)


def test_pip_dockerfiles_default_to_pypi_with_alibaba_override_and_bounded_installs():
    dockerfiles = _pip_dockerfiles()
    assert len(dockerfiles) >= _MIN_PIP_DOCKERFILES, (
        f"only {len(dockerfiles)} pip Dockerfiles found; expected >={_MIN_PIP_DOCKERFILES} "
        "(check the scan path or a service-deletion regression)"
    )

    offenders: list[str] = []
    for df in dockerfiles:
        text = df.read_text(encoding="utf-8")
        rel = str(df.relative_to(_ROOT))
        m = _ARG_INDEX.search(text)
        if m is None:
            offenders.append(f"{rel}: runs pip install but declares no ARG PIP_INDEX_URL")
        elif m.group(1) != _PYPI:
            offenders.append(
                f"{rel}: PIP_INDEX_URL default is {m.group(1)!r}, not official PyPI {_PYPI!r}"
            )
        if _TENCENT in text:
            offenders.append(f"{rel}: stale Tencent mirror reference remains")
        if _ALIBABA not in text:
            offenders.append(f"{rel}: Alibaba mirror override is not documented in the Dockerfile")
        for line in _PIP_INSTALL_LINE.findall(text):
            if "--timeout" not in line or "--retries" not in line:
                offenders.append(
                    f"{rel}: pip install line lacks --timeout/--retries: {line.strip()}"
                )

    assert not offenders, (
        "Dockerfiles must default PIP_INDEX_URL to official PyPI, document Alibaba override, "
        "and bound pip install with retry/timeout controls:\n  " + "\n  ".join(offenders)
    )


# Compose builds default to the Alibaba mirror (owner decision 2026-10-26: official PyPI is
# slow/blocked from the operator network). Dockerfiles keep the PyPI default above, so CI and
# Railway — which build the Dockerfiles directly — are unaffected. Compose only forwards an
# ARG listed under ``build.args``, so a build without it silently ignores PIP_INDEX_URL.
_COMPOSE_FILES = [
    "docker-compose.v9.yml",
    "docker-compose.rag-kg-mcp.yml",
    "docker-compose.v9.gpu.yml",
]
_COMPOSE_PIP_ARG = "${PIP_INDEX_URL:-" + _ALIBABA + "}"
_MIN_COMPOSE_PIP_BUILDS = 50


def test_every_compose_pip_build_forwards_the_alibaba_default_index():
    import yaml

    seen = 0
    offenders: list[str] = []
    for name in _COMPOSE_FILES:
        doc = yaml.safe_load((_ROOT / name).read_text(encoding="utf-8")) or {}
        for svc, spec in (doc.get("services") or {}).items():
            build = (spec or {}).get("build")
            if not isinstance(build, dict):
                continue
            df = _ROOT / build.get("context", ".") / build.get("dockerfile", "Dockerfile")
            if not df.is_file() or "pip install" not in df.read_text(encoding="utf-8"):
                continue
            seen += 1
            got = (build.get("args") or {}).get("PIP_INDEX_URL")
            if got != _COMPOSE_PIP_ARG:
                offenders.append(f"{name}:{svc}: build.args.PIP_INDEX_URL={got!r}")
    assert seen >= _MIN_COMPOSE_PIP_BUILDS, f"only {seen} compose pip builds found"
    assert not offenders, (
        f"compose pip builds must forward PIP_INDEX_URL as {_COMPOSE_PIP_ARG!r}:\n  "
        + "\n  ".join(offenders)
    )


_COMPOSE_APT_ARG = "${DEBIAN_MIRROR:-}"
_MIN_COMPOSE_APT_BUILDS = 45


def test_every_compose_apt_build_forwards_the_debian_mirror():
    """Compose forwards only listed ARGs: without this, DEBIAN_MIRROR set in .env was ignored.

    Field failure (2026-12-01): sam2-inference failed at apt-get on a host that refuses
    archive.ubuntu.com:80; the build log showed ``if [ -n "" ]`` because compose never passed
    the mirror. The default stays empty (official sources), so behaviour only changes when an
    operator sets DEBIAN_MIRROR.
    """
    import yaml

    seen = 0
    offenders: list[str] = []
    for name in _COMPOSE_FILES:
        doc = yaml.safe_load((_ROOT / name).read_text(encoding="utf-8")) or {}
        for svc, spec in (doc.get("services") or {}).items():
            build = (spec or {}).get("build")
            if not isinstance(build, dict):
                continue
            df = _ROOT / build.get("context", ".") / build.get("dockerfile", "Dockerfile")
            if not df.is_file() or "ARG DEBIAN_MIRROR=" not in df.read_text(encoding="utf-8"):
                continue
            seen += 1
            got = (build.get("args") or {}).get("DEBIAN_MIRROR")
            if got != _COMPOSE_APT_ARG:
                offenders.append(f"{name}:{svc}: build.args.DEBIAN_MIRROR={got!r}")
    assert seen >= _MIN_COMPOSE_APT_BUILDS, f"only {seen} compose apt builds found"
    assert not offenders, (
        f"compose apt builds must forward DEBIAN_MIRROR as {_COMPOSE_APT_ARG!r}:\n  "
        + "\n  ".join(offenders)
    )


def test_apt_dockerfiles_support_an_optional_debian_mirror():
    seen = 0
    offenders: list[str] = []
    for directory in _SCAN_DIRS:
        for df in (_ROOT / directory).rglob("Dockerfile*"):
            text = df.read_text(encoding="utf-8")
            if "apt-get update" not in text:
                continue
            seen += 1
            rel = str(df.relative_to(_ROOT))
            if "ARG DEBIAN_MIRROR=" not in text:
                offenders.append(f"{rel}: missing optional ARG DEBIAN_MIRROR")
            if "${DEBIAN_MIRROR%/}" not in text:
                offenders.append(f"{rel}: apt sources do not use DEBIAN_MIRROR")
            if "deb.debian.org" not in text and "archive.ubuntu.com" not in text:
                offenders.append(f"{rel}: missing Debian/Ubuntu source rewrite")

    assert seen >= 25, f"only {seen} apt Dockerfiles found; expected >=25"
    assert not offenders, (
        "apt Dockerfiles must support an optional Debian mirror:\n  " + "\n  ".join(offenders)
    )
