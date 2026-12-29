"""Read-only service card probes. No user-controlled host, redirect or forwarded credentials."""

from __future__ import annotations

import asyncio
import os
import time

import httpx

# Public card name -> expected readiness owner, deployment setting, internal default.
AUTH_SERVICE_PROBE = ("auth", "AUTH_SERVICE_URL", "http://sahool-auth:8000")
INDICATORS_SERVICE_PROBE = (
    "indicators-service",
    "INDICATORS_SERVICE_URL",
    "http://sahool-indicators-service:8000",
)
VEGETATION_SERVICE_PROBE = (
    "vegetation-analysis-service",
    "VEGETATION_SERVICE_URL",
    "http://sahool-vegetation-analysis:8000",
)
WEATHER_SERVICE_PROBE = (
    "weather-service",
    "WEATHER_SERVICE_URL",
    "http://sahool-weather-service:8000",
)
SOIL_SERVICE_PROBE = ("soil-service", "SOIL_SERVICE_URL", "http://sahool-soil-service:8000")
SUPERVISOR_AGENT_PROBE = (
    "supervisor-agent",
    "SUPERVISOR_AGENT_URL",
    "http://sahool-supervisor-agent:8000",
)
NOTIFICATION_AGENT_PROBE = (
    "notification-agent",
    "NOTIFICATION_AGENT_URL",
    "http://sahool-notification-agent:8123",
)
PROBES = {
    "auth-service": AUTH_SERVICE_PROBE,
    "indicators-service": INDICATORS_SERVICE_PROBE,
    "vegetation-service": VEGETATION_SERVICE_PROBE,
    "weather-service": WEATHER_SERVICE_PROBE,
    "soil-service": SOIL_SERVICE_PROBE,
    "supervisor-agent": SUPERVISOR_AGENT_PROBE,
    "notification-agent": NOTIFICATION_AGENT_PROBE,
}


def _base(probe: tuple[str, str, str]) -> str:
    return os.getenv(probe[1], probe[2]).rstrip("/")


def _request(client: httpx.AsyncClient, name: str):
    # Keep each host and path pair visible to the cross-service contract guard.
    if name == "auth-service":
        return client.get(f"{_base(AUTH_SERVICE_PROBE)}/readyz")
    if name == "indicators-service":
        return client.get(f"{_base(INDICATORS_SERVICE_PROBE)}/readyz")
    if name == "vegetation-service":
        return client.get(f"{_base(VEGETATION_SERVICE_PROBE)}/readyz")
    if name == "weather-service":
        return client.get(f"{_base(WEATHER_SERVICE_PROBE)}/readyz")
    if name == "soil-service":
        return client.get(f"{_base(SOIL_SERVICE_PROBE)}/readyz")
    if name == "supervisor-agent":
        return client.get(f"{_base(SUPERVISOR_AGENT_PROBE)}/readyz")
    if name == "notification-agent":
        return client.get(f"{_base(NOTIFICATION_AGENT_PROBE)}/readyz")
    raise KeyError(name)


def _verdict(response: httpx.Response, expected: str) -> str:
    if response.status_code in (401, 403):
        return "forbidden"
    if response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return "unknown"
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("service") != expected:
        return "unknown"
    if payload.get("component", expected) != expected:
        return "unknown"
    if response.status_code == 200 and payload.get("status") == "ready":
        return "ok" if payload.get("ready", True) is True else "unknown"
    if response.status_code >= 500 or payload.get("status") in (
        "degraded",
        "not_ready",
        "unhealthy",
    ):
        return "error"
    return "unknown"


async def _probe(client: httpx.AsyncClient, name: str) -> dict:
    owner = PROBES[name][0]
    started = time.monotonic()
    try:
        response = await asyncio.wait_for(_request(client, name), timeout=3)
        status = _verdict(response, owner)
    except (TimeoutError, httpx.ConnectError, httpx.TimeoutException):
        status = "error"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
        status = "unknown"
    return {"name": name, "status": status, "latency": int((time.monotonic() - started) * 1000)}


async def service_health_snapshot() -> dict:
    async with httpx.AsyncClient(timeout=2.5, follow_redirects=False, trust_env=False) as client:
        cards = await asyncio.gather(*(_probe(client, name) for name in PROBES))
    return {"component": "service-health", "services": cards}
