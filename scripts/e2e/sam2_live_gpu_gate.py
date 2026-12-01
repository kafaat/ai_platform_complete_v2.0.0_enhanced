#!/usr/bin/env python3
"""Live SAM2 GPU readiness gate; does not measure inference or field accuracy.

Requires v9 + GPU overlay already running:
  docker compose -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml --profile gpu up -d sahool-sam2-inference sahool-field-segmentation

Export the trusted checkpoint digest as SAM2_CHECKPOINT_SHA256 before running.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request

BASE = os.getenv("SAM2_BASE_URL", "http://localhost:8080")


def get(path: str) -> tuple[int, str]:
    url = BASE.rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        # Keep the HTTP status (a degraded /readyz answers 503); the body is not read.
        print(f"sam2-live-gpu-gate: FAIL: {path}: HTTP {e.code}", file=sys.stderr)
        return e.code, ""
    except Exception as e:  # noqa: BLE001
        # URLs, exception messages and response bodies may contain credentials.
        print(f"sam2-live-gpu-gate: FAIL: {path}: {type(e).__name__}", file=sys.stderr)
        return 0, ""


def fail(reason: str) -> int:
    print(f"sam2-live-gpu-gate: FAIL: {reason}", file=sys.stderr)
    return 1


def main() -> int:
    expected_digest = os.getenv("SAM2_CHECKPOINT_SHA256", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        return fail("SAM2_CHECKPOINT_SHA256 must contain a trusted 64-character hex digest")

    for path in ["/healthz", "/readyz"]:
        status, body = get(path)
        print(path, status)
        if status != 200:
            return fail(f"{path} did not return HTTP 200")
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, TypeError):
            return fail(f"{path} did not return valid JSON")
        if not isinstance(payload, dict):
            return fail(f"{path} did not return a JSON object")
        if payload.get("service") != "sam2-inference":
            return fail(f"{path} returned an unexpected service")
        if path == "/healthz":
            if payload.get("status") != "alive":
                return fail("/healthz did not report alive")
            continue
        if payload.get("status") != "ready":
            return fail("/readyz did not report ready")
        for field in ("implemented_runtime", "model_loaded", "artifact_digest_verified"):
            if payload.get(field) is not True:
                return fail(f"/readyz {field} must be boolean true")
        actual_digest = payload.get("artifact_digest")
        if (
            not isinstance(actual_digest, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", actual_digest)
            or actual_digest.lower() != expected_digest
        ):
            return fail("/readyz artifact digest does not match the trusted checkpoint")
    print("sam2-live-gpu-gate: PASS (readiness only)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
