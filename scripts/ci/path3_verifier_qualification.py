#!/usr/bin/env python3
"""Qualify the pinned PATH-3 measurement tool inside its isolated container.

The upstream Python image is not covered by the application builder's provenance.
This diagnostic verifies the tools and real mounted checkout, not functional
behavior or independent evidence authenticity. No credentials are needed.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

try:
    from .runtime_probe import checkout_sha
except ImportError:  # Direct invocation inside the verifier image.
    from runtime_probe import checkout_sha

VERIFIER_IMAGE = "python@sha256:d1f53c761efb83cc3c238a8ee02e85384c7482f2b282fcbc817e5a38e3d55cd7"
SHA = re.compile(r"[0-9a-f]{40}")
GIT_VERSION = re.compile(r"git version [0-9]+\.[0-9]+(?:\.[0-9]+)?[A-Za-z0-9.+-]*")
PYTHON_VERSION = re.compile(r"3\.12\.[0-9]+")


def qualify(tested_sha: str) -> dict:
    if not SHA.fullmatch(tested_sha):
        raise ValueError("tested_sha_invalid")
    if sys.version_info[:2] != (3, 12):
        raise ValueError("python_version_mismatch")
    try:
        actual = checkout_sha()
        git = subprocess.run(
            ["git", "--version"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise ValueError("git_or_checkout_unavailable") from error
    if actual != tested_sha:
        raise ValueError("checkout_sha_mismatch")
    version = git.stdout.strip()
    if git.returncode or not GIT_VERSION.fullmatch(version):
        raise ValueError("git_version_invalid")
    return {
        "schema_version": 1,
        "status": "PASS",
        "tested_sha": tested_sha,
        "checkout_sha": actual,
        "python_version": ".".join(str(item) for item in sys.version_info[:3]),
        "git_version": version,
        "runtime_verified": False,
        "production_certified": False,
    }


def validate_result(value: object, tested_sha: str) -> dict:
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("status") != "PASS"
        or value.get("tested_sha") != tested_sha
        or value.get("checkout_sha") != tested_sha
        or not isinstance(value.get("python_version"), str)
        or not PYTHON_VERSION.fullmatch(value["python_version"])
        or not isinstance(value.get("git_version"), str)
        or not GIT_VERSION.fullmatch(value["git_version"])
        or value.get("runtime_verified") is not False
        or value.get("production_certified") is not False
    ):
        raise ValueError("verifier_qualification_invalid")
    # Keep only expected diagnostic fields; never persist arbitrary container output.
    return {
        key: value[key]
        for key in (
            "schema_version",
            "status",
            "tested_sha",
            "checkout_sha",
            "python_version",
            "git_version",
            "runtime_verified",
            "production_certified",
        )
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tested-sha", required=True)
    args = parser.parse_args()
    try:
        result = qualify(args.tested_sha)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
