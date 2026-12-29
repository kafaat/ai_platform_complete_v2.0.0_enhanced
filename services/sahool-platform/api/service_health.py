"""Read-only service card probes. No user-controlled host, redirect or forwarded credentials."""

from __future__ import annotations

import asyncio
import os
import time

import httpx

# Public card name -> expected readiness owner, deployment setting, internal default.
PROBES = {
    "auth-service": ("auth", "AUTH_SERVICE_URL", "http://sahool-auth:8000"),
    "indicators-service": (
        "indicators-service",
        "INDICATORS_SERVICE_URL",
        "http://sahool-indicators-service:8000",
    ),
    "vegetation-service": (
        "vegetation-analysis-service",
        "VEGETATION_SERVICE_URL",
        "http://sahool-vegetation-analysis:8000",
    ),
    "weather-service": (
        "weather-service",
        "WEATHER_SERVICE_URL",
        "http://sahool-weather-service:8000",
    ),
    "soil-service": ("soil-service", "SOIL_SERVICE_URL", "http://sahool-soil-service:8000"),
    "supervisor-agent": (
        "supervisor-agent",
        # This agent calls the platform. Query only a separate, deployment-owned
        # readiness observer, never the agent's business API as a dependency.
        "SAHOOL_SUPERVISOR_READINESS_FEED",
        "",
    ),
    "notification-agent": (
        "notification-agent",
        "NOTIFICATION_AGENT_URL",
        "http://sahool-notification-agent:8123",
    ),
}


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
    owner, setting, _ = PROBES[name]
    base = os.getenv(setting, PROBES[name][2]).rstrip("/")
    if not base:
        return {"name": name, "status": "unknown", "latency": None}
    started = time.monotonic()
    try:
        response = await asyncio.wait_for(client.get(f"{base}/readyz"), timeout=3)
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
