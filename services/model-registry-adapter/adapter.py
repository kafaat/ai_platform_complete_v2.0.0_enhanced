"""WX-12 registry adapter.

Consumes authoritative activation/rollback commands from decision-service and performs a
compare-and-swap against a configured registry HTTP API. Production is fail-closed: only the
certified HTTP backend is accepted when SAHOOL_ENV=production (no local/offline substitute).
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

TRUTHY = {"1", "true", "yes", "on"}


class RegistryError(RuntimeError):
    pass


@dataclass(frozen=True)
class RegistryState:
    alias: str
    artifact_uri: str
    artifact_digest: str
    version: str | None = None


class HttpRegistry:
    def __init__(self) -> None:
        self.base = os.getenv("MODEL_REGISTRY_URL", "").rstrip("/")
        self.token = os.getenv("MODEL_REGISTRY_TOKEN", "")
        if not self.base:
            raise RegistryError("MODEL_REGISTRY_URL is required")
        if os.getenv("SAHOOL_ENV", "").lower() == "production" and not self.token:
            raise RegistryError("MODEL_REGISTRY_TOKEN is required in production")

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = (
            None
            if body is None
            else json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        )
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(
                req, timeout=float(os.getenv("MODEL_REGISTRY_TIMEOUT_SECONDS", "10"))
            ) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raise RegistryError(
                f"registry http {e.code}: {e.read().decode(errors='replace')[:500]}"
            ) from e

    def get(self, model_id: str, environment: str, alias: str) -> RegistryState:
        obj = self._request("GET", f"/v1/models/{model_id}/aliases/{environment}/{alias}")
        return RegistryState(alias, obj["artifact_uri"], obj["artifact_digest"], obj.get("version"))

    def compare_and_swap(
        self,
        *,
        model_id: str,
        environment: str,
        alias: str,
        expected_digest: str,
        artifact_uri: str,
        artifact_digest: str,
    ) -> RegistryState:
        obj = self._request(
            "POST",
            f"/v1/models/{model_id}/aliases/{environment}/{alias}:cas",
            {
                "expected_artifact_digest": expected_digest,
                "artifact_uri": artifact_uri,
                "artifact_digest": artifact_digest,
            },
        )
        state = RegistryState(
            alias, obj["artifact_uri"], obj["artifact_digest"], obj.get("version")
        )
        if state.artifact_digest != artifact_digest:
            raise RegistryError("registry returned a digest different from requested artifact")
        return state


def token_hash(token: str) -> str:
    if len(token) < 24:
        raise RegistryError("delivery token must contain at least 24 characters")
    return hashlib.sha256(token.encode()).hexdigest()


def production_writes_enabled() -> bool:
    """Explicit production permission; neither spelling simulates staging writes.

    MODEL_REGISTRY_DRY_RUN is retained as an inverse compatibility alias. Conflicting
    settings and malformed booleans are refused rather than silently granting writes.
    """
    settings = {
        name: os.getenv(name, "").strip().lower()
        for name in ("MODEL_REGISTRY_PRODUCTION_WRITES_ENABLED", "MODEL_REGISTRY_DRY_RUN")
    }
    for name, value in settings.items():
        if value and value not in TRUTHY | {"0", "false", "no", "off"}:
            raise RegistryError(f"{name} must be a boolean")
    enabled, legacy = settings.values()
    if enabled and legacy and (enabled in TRUTHY) == (legacy in TRUTHY):
        raise RegistryError("conflicting production write settings for model registry")
    if enabled:
        return enabled in TRUTHY
    return bool(legacy) and legacy not in TRUTHY


def validate_runtime(target_environment: str | None = None) -> None:
    backend = os.getenv("MODEL_REGISTRY_BACKEND", "http")
    if backend != "http":
        raise RegistryError("only MODEL_REGISTRY_BACKEND=http is certified")
    enabled = production_writes_enabled()
    environments = {os.getenv("SAHOOL_ENV", "").strip().lower()}
    if target_environment is not None:
        environments.add(target_environment.strip().lower())
    if "production" in environments and not enabled:
        raise RegistryError("MODEL_REGISTRY_PRODUCTION_WRITES_ENABLED must be true in production")
    # F-R03: Compose passes the registry settings as plain `${NAME:-}` (it interpolates inactive
    # profiles too, and a guarded required form is not portable across Compose versions), so the
    # requirement lives here: an adapter with an identity never runs against no registry, in any
    # SAHOOL_ENV. Without an identity the checks below (URL always, token in production) apply.
    if os.getenv("REGISTRY_ADAPTER_ID", "").strip():
        for name in ("MODEL_REGISTRY_URL", "MODEL_REGISTRY_TOKEN"):
            if not os.getenv(name, "").strip():
                raise RegistryError(f"{name} is required once REGISTRY_ADAPTER_ID is set")
    HttpRegistry()
