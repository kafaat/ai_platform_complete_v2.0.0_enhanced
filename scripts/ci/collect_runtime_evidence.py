"""Collect observations for the signed certification workflow. No fixture fallback."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from defusedxml import ElementTree


def fetch(url: str, service: str, what: str) -> dict:
    try:
        response = httpx.get(
            url, timeout=15, follow_redirects=False, headers={"Cache-Control": "no-cache"}
        )
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError):
        raise SystemExit(f"{service} {what} request failed") from None
    if not isinstance(body, dict) or body.get("service") != service:
        raise ValueError(f"unexpected {service} {what}")
    return body


def built_from_this_commit(url: str, service: str) -> None:
    """The evidence is stamped with GITHUB_SHA, so the service measured must be that commit.

    /runtime-identity reads a file written when the image was built. A service without the
    route cannot show what it runs, and gives no evidence.
    """
    expected = os.environ["GITHUB_SHA"]
    identity = fetch(url.removesuffix("/readyz") + "/runtime-identity", service, "identity")
    if (
        not re.fullmatch(r"[0-9a-f]{40}", expected)
        or identity.get("metadata_source") != "immutable-image-file"
        or identity.get("git_sha") != expected
    ):
        raise ValueError(f"{service} does not run the certified commit")


def ready(service: str, variable: str) -> dict:
    url = os.environ[variable]
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.endswith("/readyz")
    ):
        raise ValueError(f"invalid {variable}")
    # Asked again after the measurement: a rollout may replace the service in between.
    built_from_this_commit(url, service)
    body = fetch(url, service, "readiness")
    if body.get("status") != "ready":
        raise ValueError(f"{service} is not ready")
    built_from_this_commit(url, service)
    return body


def models(edge: dict, sam: dict, pins: dict) -> dict:
    if not (
        edge["production_required"] is True
        and edge["all_required_models_active"] is True
        and edge["agent_token_configured"] is True
        and sam["model_loaded"] is True
        and sam["artifact_digest_verified"] is True
        and sam["load_error_present"] is False
    ):
        raise ValueError("strict production models unavailable")
    observed = {"sam2": sam["artifact_digest"]}
    for name in ("pest_detect", "yield_estimate"):
        cap = edge["capabilities"][name]
        if (
            cap["active"] is not True
            or cap["sha256_verified"] is not True
            or cap["actual_sha256"] != cap["expected_sha256"]
        ):
            raise ValueError("inactive or unverified model")
        observed[name] = cap["actual_sha256"]
    if pins != observed or not all(
        re.fullmatch(r"[a-f0-9]{64}", v) and len(set(v)) > 1 for v in observed.values()
    ):
        raise ValueError("artifact mismatch")
    return {
        "edge_readiness_mode": edge["readiness_mode"],
        "edge_production_required": True,
        "artifacts": observed,
    }


def redis_fields() -> dict:
    dsn = os.environ["WEATHER_REDIS_INTEGRATION_URL"]
    if urlsplit(dsn).scheme != "rediss":
        raise ValueError("certification requires a TLS test Redis endpoint")
    endpoint = urlsplit(dsn)
    if not endpoint.hostname or endpoint.fragment:
        raise ValueError("invalid Redis test endpoint")
    # redis-py accepts TLS overrides in the URL. Require both checks explicitly
    # even on clients whose default for hostname verification is false.
    policy = {"ssl_cert_reqs": "required", "ssl_check_hostname": "true"}
    query = parse_qsl(endpoint.query, keep_blank_values=True)
    if any(k in policy and v.lower() != policy[k] for k, v in query):
        raise ValueError("Redis certificate and hostname verification are required")
    options = [(k, v) for k, v in query if k not in policy]
    verified = endpoint._replace(query=urlencode(options + list(policy.items()))).geturl()
    test = "services/weather-service/tests/test_weather_redis_live_optional.py::test_weather_cache_live_redis_roundtrip"
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "redis.xml"
        # Do not copy exception messages containing Redis connection details into artifacts.
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", test, f"--junitxml={report}"],
            env={**os.environ, "WEATHER_REDIS_INTEGRATION_URL": verified},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            timeout=120,
        )
        if result.returncode:
            raise SystemExit("weather Redis round trip failed")
        cases = ElementTree.parse(report).findall(".//testcase")
        if len(cases) != 1 or any(c.tag in {"skipped", "failure", "error"} for c in cases[0]):
            raise ValueError("expected exactly one passing Redis test")
        if cases[0].get("name") != test.split("::")[-1]:
            raise ValueError("unexpected Redis test identity")
    cache = ready("weather-service", "WEATHER_READYZ_URL")["cache"]
    if (
        cache["backend"] != "redis"
        or cache.get("redis_error")
        or cache["redis_configured"] is not True
    ):
        raise ValueError("weather cache is not ready")
    return {
        "redis_url_kind": "rediss",
        "test_command": "python -m pytest -q " + test,
        "readyz_cache_backend": cache["backend"],
    }


if __name__ == "__main__":
    mode, path = sys.argv[1:]
    if mode == "models":
        fields = models(
            ready("edge-inference", "EDGE_READYZ_URL"),
            ready("sam2-inference", "SAM2_READYZ_URL"),
            json.loads(os.environ["APPROVED_MODEL_DIGESTS"]),
        )
    elif mode == "redis":
        fields = redis_fields()
    else:
        raise SystemExit("expected redis or models")
    Path(path).write_text(json.dumps(fields) + "\n", encoding="utf-8")
