"""ARCH-05 — the auth and platform images install a hashed transitive lock.

Both Dockerfiles installed ``requirements.txt``, which carries open ranges, so two builds of
one commit could resolve different packages. Each now installs ``requirements.lock`` with
``--require-hashes`` and runs ``pip check``. The lock targets CPython 3.11 on linux, the
interpreter of both images.

Local evidence for the claim "two clean installs resolve the same inventory" is recorded in
``docs/evidence/arch05_lock_reproducibility.md``. This test keeps the lock consumed, fully
hashed, and in step with ``requirements.txt``; it does not resolve from the network.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
IMAGES = {
    "services/auth/Dockerfile": "services/auth/requirements",
    "services/sahool-platform/Dockerfile": "services/sahool-platform/api/requirements",
}


def _locked(lock: Path) -> dict[str, tuple[str, int]]:
    """name -> (version, number of hashes) for every requirement block in the lock."""
    text = "\n".join(
        line for line in lock.read_text(encoding="utf-8").splitlines() if not line.startswith("#")
    )
    out = {}
    for block in re.split(r"\n(?=\S)", text.replace("\\\n", " ")):
        match = re.match(r"([A-Za-z0-9_.\-]+)==(\S+)", block.strip())
        if match:
            out[canonicalize_name(match.group(1))] = (match.group(2), block.count("--hash=sha256:"))
    return out


def _direct(requirements: Path) -> list[Requirement]:
    lines = (
        line.split("#", 1)[0].strip()
        for line in requirements.read_text(encoding="utf-8").splitlines()
    )
    return [Requirement(line) for line in lines if line and not line.startswith("-")]


@pytest.mark.parametrize("dockerfile, stem", sorted(IMAGES.items()))
def test_the_image_installs_the_lock_with_hashes_and_checks_consistency(dockerfile, stem):
    source = (ROOT / dockerfile).read_text(encoding="utf-8")
    assert f"COPY {stem}.lock /tmp/requirements.lock" in source
    install = [line for line in source.splitlines() if line.startswith("RUN pip install")]
    assert len(install) == 1 and "--require-hashes -r /tmp/requirements.lock" in install[0]
    assert "&& pip check" in source
    assert "-r /tmp/requirements.txt" not in source, (
        "requirements.txt carries open ranges: installing it resolves outside the hashed lock"
    )
    assert "FROM python:3.11-" in source  # the lock's target interpreter


@pytest.mark.parametrize("stem", sorted(IMAGES.values()))
def test_every_locked_package_is_pinned_and_hashed(stem):
    locked = _locked(ROOT / f"{stem}.lock")
    assert len(locked) > 20
    assert [name for name, (_, hashes) in locked.items() if hashes == 0] == []


@pytest.mark.parametrize("stem", sorted(IMAGES.values()))
def test_the_lock_satisfies_every_direct_requirement(stem):
    # Editing requirements.txt without regenerating the lock would otherwise ship the old pin.
    locked = _locked(ROOT / f"{stem}.lock")
    stale = {}
    for requirement in _direct(ROOT / f"{stem}.txt"):
        version = locked.get(canonicalize_name(requirement.name), (None, 0))[0]
        if version is None or not requirement.specifier.contains(version, prereleases=True):
            stale[requirement.name] = (str(requirement.specifier), version)
    assert stale == {}, stale
