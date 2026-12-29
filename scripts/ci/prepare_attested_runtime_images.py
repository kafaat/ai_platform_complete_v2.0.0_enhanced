#!/usr/bin/env python3
"""Validate an externally built image manifest and generate a pull-by-digest Compose override."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SHA = re.compile(r"^[0-9a-f]{40}$")
REF = re.compile(r"^ghcr\.io/[a-z0-9_.-]+/[a-z0-9_.-]+@sha256:[0-9a-f]{64}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
EVIDENCE_DIGESTS = {
    "vulnerability_scan_sha256",
    "sbom_cdx_sha256",
    "provenance_verification_sha256",
    "sbom_verification_sha256",
}
# Complete output of runtime-image-provenance.yml, including images outside PATH-3's
# measured scope. Keep this catalog aligned with its matrix and publisher contract.
BUILDER_IMAGE_NAMES = {
    "weather-service": "sahool-weather-service",
    "soil-service": "sahool-soil-service",
    "sahool-platform": "sahool-platform",
    "raster-service": "sahool-raster-service",
    "auth-service": "sahool-auth",
    "decision-service": "sahool-decision-service",
    "guardrails-engine": "sahool-guardrails-engine",
    "supervisor-agent": "sahool-supervisor-agent",
    "raster-tiler-service": "raster-tiler-service",
    "field-segmentation": "sahool-field-segmentation",
    "agriai-engine": "sahool-agriai-engine",
    "ai-agronomist": "sahool-ai-agronomist",
    "rag-retrieval": "sahool-rag-retrieval",
    "knowledge-graph": "sahool-knowledge-graph",
    "field-management": "sahool-field-management",
    "migrate": "sahool-migrate",
}
BUILDER_SERVICES = frozenset(BUILDER_IMAGE_NAMES)
# Images measured by this PATH-3 run; validating the catalog does not expand it.
MAP = {
    "weather-service": "sahool-weather-service",
    "soil-service": "sahool-soil-service",
    "sahool-platform": "sahool-platform",
}
# These source-built dependencies must be pinned too, but are not measured services.
DEPENDENCY_MAP = {
    "raster-tiler-service": "raster-tiler-service",
    "field-segmentation": "sahool-field-segmentation",
}


def valid_evidence_digests(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == EVIDENCE_DIGESTS
        and all(isinstance(item, str) and DIGEST.fullmatch(item) for item in value.values())
    )


def validate_manifest(value: object, tested_sha: str) -> dict:
    """Validate the complete trust input for every caller, before using Docker.

    Validate every builder row and retain the complete image catalog. Errors are
    fixed codes plus a service from BUILDER_SERVICES, never untrusted values or paths.
    """
    if not isinstance(tested_sha, str) or not SHA.fullmatch(tested_sha):
        raise ValueError("tested_sha_invalid")
    if not isinstance(value, dict):
        raise ValueError("image_manifest_not_object")
    if value.get("schema_version") != "1.0":
        raise ValueError("image_manifest_schema_mismatch")
    if value.get("source_sha") != tested_sha:
        raise ValueError("image_manifest_source_mismatch")
    images = value.get("images")
    if not isinstance(images, dict) or set(images) != BUILDER_SERVICES:
        raise ValueError("image_manifest_service_set_mismatch")
    for service in sorted(BUILDER_SERVICES):
        row = images[service]
        if not isinstance(row, dict):
            raise ValueError(f"image_manifest_row_invalid:{service}")
        if row.get("service") != service:
            raise ValueError(f"image_manifest_service_identity_mismatch:{service}")
        reference = row.get("image")
        if not isinstance(reference, str) or not REF.fullmatch(reference):
            raise ValueError(f"image_manifest_reference_invalid:{service}")
        if reference.split("@", 1)[0] != f"ghcr.io/kafaat/{BUILDER_IMAGE_NAMES[service]}":
            raise ValueError(f"image_manifest_repository_mismatch:{service}")
        if row.get("source_sha") != tested_sha:
            raise ValueError(f"image_manifest_row_source_mismatch:{service}")
        if not valid_evidence_digests(row.get("evidence")):
            raise ValueError(f"image_manifest_evidence_invalid:{service}")
    return images


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--manifest", required=True)
    p.add_argument("--tested-sha", required=True)
    p.add_argument("--output", required=True)
    a = p.parse_args()
    try:
        o = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        print("image_manifest_unreadable", file=sys.stderr)
        return 1
    try:
        images = validate_manifest(o, a.tested_sha)
    except ValueError as ex:
        print(str(ex), file=sys.stderr)
        return 1
    lines = ["services:"]
    deployed = MAP | DEPENDENCY_MAP
    for svc, compose in deployed.items():
        ref = images[svc]["image"]
        # A plain YAML null preserves the base file's build configuration in Compose.
        # Explicit reset plus no implicit pulls preserves the already verified image.
        lines += [
            f"  {compose}:",
            f"    image: {ref}",
            "    build: !reset null",
            "    pull_policy: never",
        ]
    out = Path(a.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(
        f"attested_image_override_ok services={len(deployed)} "
        f"measured={len(MAP)} dependencies={len(DEPENDENCY_MAP)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
