"""Wave 3 architecture, ops & testing hygiene contracts (PR 3).

Covers:
1. Frontend API monolith decomposition: extracted domain modules remain re-exported by api.ts.
2. Nginx gateway routing parity across primary nginx configs.
3. Docker Compose profile separation for optional realtime stacks.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def test_frontend_api_facade_reexports_extracted_domain_modules() -> None:
    api_ts = (ROOT / "frontend" / "src" / "services" / "api.ts").read_text(encoding="utf-8")
    for mod in ("productivityZones", "gisCloudNative", "features", "fieldTasks", "fieldTimeline"):
        assert (ROOT / "frontend" / "src" / "services" / "api" / f"{mod}.ts").is_file()
        assert f"./api/{mod}" in api_ts
    # Anti-regression line budget: api.ts was 3,947 lines before Wave 3 extraction.
    assert len(api_ts.splitlines()) < 3850


def test_nginx_configs_expose_api_proxy_and_hide_server_tokens() -> None:
    for rel in ("frontend/nginx.conf", "nginx/nginx.v9.conf", "nginx/nginx.unified.conf"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "/api/" in text, f"{rel} must define /api/ proxy routing"
        assert "server_tokens off;" in text, f"{rel} must disable nginx server_tokens"


def test_compose_separates_optional_realtime_profiles() -> None:
    compose = (ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8")
    assert "profiles: [realtime-foundation]" in compose
    assert "profiles: [realtime-voice]" in compose
