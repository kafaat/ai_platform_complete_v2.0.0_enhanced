#!/usr/bin/env python3
"""SAHOOL Weather Engine runtime smoke checker.

Usage:
  python3 scripts/weather_runtime_smoke.py --base-url http://localhost:8000

Supply SAHOOL_AGENT_TOKEN through the environment for protected probes. The
credential is never printed or forwarded through redirects. Readiness must be
HTTP 200/status=ready; a deliberately open breaker is not deployment acceptance.

The checker intentionally focuses on local/control-plane endpoints first. These
endpoints must work in Docker/Compose/Kubernetes even when Open-Meteo is down.
Real tile/operation endpoints are optional because they can legitimately return
429/502 depending on rate limits, network, and upstream availability.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_RESPONSE_BYTES = 1_048_576
_JSON_FIELD_TYPES = {
    "service": str,
    "checks": dict,
    "frontend_contract": dict,
    "critical_endpoints": list,
    "observability_endpoints": list,
    "tile_interpolation": dict,
    "metrics.requests": dict,
}


class ProbeFailure(Exception):
    """A fixed, public reason code, never a response body or connection URL."""


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Probe:
    path: str
    expected: tuple[int, ...]
    contains: tuple[str, ...] = ()
    timeout_s: float = 10.0
    json_fields: tuple[str, ...] = ()
    required_status: str | None = None
    requires_service_token: bool = False
    external: bool = False
    method: str = "GET"


def _read_body(response) -> str:
    data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ProbeFailure("response_too_large")
    return data.decode("utf-8", errors="replace")


def _service_token() -> str:
    token = os.getenv("SAHOOL_AGENT_TOKEN", "").strip()
    if not token or "\r" in token or "\n" in token:
        raise ProbeFailure("service_token_missing_or_invalid")
    return token


def _fetch(base_url: str, probe: Probe) -> tuple[int, str, float]:
    url = base_url.rstrip("/") + probe.path
    start = time.perf_counter()
    headers = {"Accept": "application/json,text/plain,*/*"}
    if probe.requires_service_token:
        headers["X-Agent-Token"] = _service_token()
    if probe.method != "GET" and probe != _expired_tiles():
        raise ProbeFailure("unexpected_mutation")
    req = Request(url, headers=headers, method=probe.method)
    opener = build_opener(_NoRedirects())
    try:
        with opener.open(req, timeout=probe.timeout_s) as resp:  # noqa: S310 - validated operator URL
            body = _read_body(resp)
            return int(resp.status), body, time.perf_counter() - start
    except HTTPError as exc:
        with exc:
            body = _read_body(exc)
            return int(exc.code), body, time.perf_counter() - start
    except URLError as exc:
        raise ProbeFailure("connection_failed") from exc


def _valid_base_url(base_url: str) -> bool:
    try:
        parsed = urlsplit(base_url)
        return bool(
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and (parsed.port is None or 0 < parsed.port < 65536)
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and not any(ord(char) < 33 for char in base_url)
        )
    except ValueError:
        return False


def _body_error(probe: Probe, body: str) -> str | None:
    if probe.path.endswith("/metrics.prom"):
        return None if all(token in body for token in probe.contains) else "invalid_metrics"
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return "invalid_json"
    if not isinstance(payload, dict):
        return "invalid_json_object"
    if probe.required_status and payload.get("status") != probe.required_status:
        return "unexpected_body_status"
    for field in probe.json_fields:
        value = payload
        for key in field.split("."):
            if not isinstance(value, dict) or key not in value:
                return "missing_json_field"
            value = value[key]
        expected_type = _JSON_FIELD_TYPES.get(field)
        if expected_type is not None and not isinstance(value, expected_type):
            return "invalid_json_field"
    if probe.path.endswith(("/rate-limit/backend", "/tile-cache/backend")):
        if (
            not isinstance(payload.get("effective_backend"), str)
            or not payload["effective_backend"].strip()
        ):
            return "missing_effective_backend"
    if probe.path.endswith("/wind-source-selftest"):
        degrees = (
            payload.get("resolved", {}).get("wind_direction_10m_deg")
            if isinstance(payload.get("resolved"), dict)
            else None
        )
        if type(degrees) not in (float, int) or not 0 <= degrees <= 360:
            return "invalid_wind_direction"
    if probe.path.startswith("/api/v1/weather/tile-cache/prune"):
        counts = [payload.get(k) for k in ("before", "removed", "after")]
        if (
            any(type(n) is not int or n < 0 for n in counts)
            or counts[0] - counts[1] != counts[2]
            or payload.get("expired_only") is not True
            or payload.get("cache_scope") != "process_memory"
            or payload.get("cache_owner") != "sahool-platform"
            or payload.get("affects_redis") is not False
            or payload.get("affects_weather_service") is not False
        ):
            return "invalid_prune_receipt"
    if probe.path.endswith("/readyz") and payload.get("service") != "weather-engine":
        return "unexpected_service"
    if (
        probe.path.endswith("/layers")
        and "/api/v1/weather/runtime-smoke-plan" not in payload["observability_endpoints"]
    ):
        return "missing_smoke_plan_route"
    if probe.path.endswith("/tile-cache/stats"):
        backend, entries, local = (
            payload.get("backend"),
            payload.get("entries"),
            payload.get("local_entries"),
        )
        entries_valid = type(entries) is int and entries >= 0
        if not (
            backend in ("memory", "redis")
            and "entries" in payload
            and (entries_valid or (backend == "redis" and entries is None))
            and type(local) is int
            and local >= 0
        ):
            return "invalid_cache_stats"
    return None


def _expired_tiles() -> Probe:
    return Probe(
        "/api/v1/weather/tile-cache/prune?expired_only=true",
        (200,),
        method="POST",
        requires_service_token=True,
    )


def _backend_probes() -> list[Probe]:
    return [
        Probe("/api/v1/weather/rate-limit/backend", (200,), json_fields=("memory_buckets",)),
        Probe("/api/v1/weather/tile-cache/backend", (200,), json_fields=("memory_items",)),
    ]


def _wind_source() -> Probe:
    return Probe(
        "/api/v1/weather/wind-source-selftest",
        (200,),
        timeout_s=30,
        requires_service_token=True,
        required_status="ok",
        external=True,
    )


def _default_probes(include_external: bool = False) -> list[Probe]:
    probes = [
        Probe("/api/v1/weather/readyz", (200,), json_fields=("service",), required_status="ready"),
        Probe("/api/v1/weather/self-test", (200,), json_fields=("checks",), required_status="ok"),
        Probe(
            "/api/v1/weather/runtime-contract",
            (200,),
            json_fields=("frontend_contract",),
            required_status="ok",
            requires_service_token=True,
        ),
        Probe(
            "/api/v1/weather/env-doctor",
            (200,),
            json_fields=("checks",),
            required_status="ok",
            requires_service_token=True,
        ),
        Probe(
            "/api/v1/weather/runtime-smoke-plan",
            (200,),
            json_fields=("critical_endpoints",),
            required_status="ok",
        ),
        Probe(
            "/api/v1/weather/layers",
            (200,),
            json_fields=("observability_endpoints", "tile_interpolation"),
        ),
        Probe("/api/v1/weather/tile-cache/stats", (200,)),
        Probe("/api/v1/weather/observability", (200,), json_fields=("metrics.requests",)),
        Probe(
            "/api/v1/weather/metrics.prom",
            (200,),
            ("sahool_weather_cache_items",),
            requires_service_token=True,
        ),
    ]
    if include_external:
        probes.extend(
            [
                Probe(
                    "/api/v1/weather/tile-data/8/155/108?layer=temperature&time=now&model=best_match&interpolation=grid",
                    (200, 429, 502),
                    external=True,
                ),
                Probe(
                    "/api/v1/weather/operation-plan?lat=15.37&lon=44.19&operations=spraying,irrigation&hours=0,3,6&model=best_match",
                    (200, 429, 502),
                    external=True,
                ),
            ]
        )
    return probes


def run(base_url: str, probes: Iterable[Probe]) -> int:
    if not _valid_base_url(base_url):
        print(
            json.dumps({"base_url": None, "ok": False, "error": "invalid_base_url", "results": []})
        )
        return 1
    probes = list(probes)
    if any(probe.requires_service_token for probe in probes):
        try:
            _service_token()
        except ProbeFailure as exc:
            print(json.dumps({"base_url": base_url, "ok": False, "error": str(exc), "results": []}))
            return 1
    failures: list[dict] = []
    results: list[dict] = []
    for probe in probes:
        try:
            status, body, latency = _fetch(base_url, probe)
            refusal = probe.external and status in (429, 502) and status in probe.expected
            error = None if refusal else _body_error(probe, body)
            if status not in probe.expected:
                error = "unexpected_http_status"
            ok = error is None
            item = {
                "path": probe.path,
                "status": status,
                "expected": list(probe.expected),
                "latency_ms": round(latency * 1000, 2),
                "ok": ok,
                "outcome": "allowed_operational_refusal"
                if refusal
                else "contract_passed"
                if ok
                else "failed",
            }
            if probe.external:
                # A successful HTTP contract can be cached/degraded; it is not a provider probe.
                item["provider_success"] = False if refusal else None
            if not ok:
                item["error"] = error
                failures.append(item)
            results.append(item)
        except Exception as exc:  # noqa: BLE001 - CLI should report all probe errors
            item = {
                "path": probe.path,
                "ok": False,
                "error": str(exc) if isinstance(exc, ProbeFailure) else "request_failed",
                "error_type": type(exc).__name__,
            }
            failures.append(item)
            results.append(item)

    print(
        json.dumps(
            {"base_url": base_url, "ok": not failures, "results": results},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if not failures else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base-url", required=True, help="Base API URL, e.g. http://localhost:8000"
    )
    parser.add_argument(
        "--include-external",
        action="store_true",
        help="Also probe endpoints that may call Open-Meteo",
    )
    maintenance = parser.add_mutually_exclusive_group()
    maintenance.add_argument(
        "--inspect-backends", action="store_true", help="Inspect rate and tile backends only"
    )
    maintenance.add_argument(
        "--wind-source", action="store_true", help="Run the external wind provider check only"
    )
    maintenance.add_argument(
        "--prune-expired", action="store_true", help="Prune expired process-local tiles only"
    )
    args = parser.parse_args()
    if args.include_external and (args.inspect_backends or args.wind_source or args.prune_expired):
        parser.error("choose one explicit operation or --include-external")
    if args.inspect_backends:
        return run(args.base_url, _backend_probes())
    if args.wind_source or args.prune_expired:
        if not _valid_base_url(args.base_url):
            parser.error("invalid base URL")
        target = urlsplit(args.base_url)
        if target.scheme != "https" and target.hostname not in {"127.0.0.1", "::1", "localhost"}:
            parser.error("protected operator actions require HTTPS or loopback")
        return run(args.base_url, [_wind_source() if args.wind_source else _expired_tiles()])
    return run(args.base_url, _default_probes(args.include_external))


if __name__ == "__main__":
    sys.exit(main())
