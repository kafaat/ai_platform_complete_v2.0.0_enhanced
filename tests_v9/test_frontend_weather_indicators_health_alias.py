"""Exact `/api/weather/healthz` and `/api/indicators/readyz` on the Railway frontend gateway.

The prefixes `/api/weather/` and `/api/indicators/` go to the platform (`/api/v1/...`), so a
probe of the *dedicated* services never reached them. Two exact-match blocks send the probes
to `sahool-weather-service` `/healthz` and `sahool-indicators-service` `/readyz`.

Static scan of ``frontend/nginx.conf`` and of its canonical render (``render_frontend.py``),
plus the real indicators handler (subprocess), so the response is the service's own and not a
gateway constant. nginx is not run here; the request-level proof is the coordinator's.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend" / "nginx.conf"
ABSENT_ENV = {
    "weather": "SAHOOL_WEATHER_SERVICE_UPSTREAM",
    "indicators": "SAHOOL_INDICATORS_SERVICE_UPSTREAM",
}
ALIASES = {
    "= /api/weather/healthz": ("frontend_weather", "/healthz", "sahool-weather-service"),
    "= /api/indicators/readyz": ("frontend_indicators", "/readyz", "sahool-indicators-service"),
}
BASE_ENV = {
    "SAHOOL_AUTH_UPSTREAM": "sahool-auth.railway.internal:8000",
    "SAHOOL_PLATFORM_UPSTREAM": "sahool-platform.railway.internal:8000",
}
_HEADER = re.compile(r"(?m)^\s*location\s+((?:=|\^~|~\*|~)\s+)?(\S+)\s*\{")


def _locations(text: str) -> dict[str, str]:
    text = re.sub(r"(?m)#[^\n]*", "", text)
    found = {}
    for match in _HEADER.finditer(text):
        key = f"{(match[1] or '').strip()} {match[2]}".strip()
        depth, start = 0, text.index("{", match.start())
        for index in range(start, len(text)):
            depth += (text[index] == "{") - (text[index] == "}")
            if depth == 0:
                found[key] = text[start + 1 : index]
                break
    return found


def _adapter():
    spec = importlib.util.spec_from_file_location(
        "railway_frontend_health", ROOT / "deploy/railway/render_frontend.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render(**env):
    return _adapter().render(
        FRONTEND.read_text(encoding="utf-8"), {**BASE_ENV, **env}, ["10.0.0.2"]
    )


def test_source_has_exact_probe_blocks_proxying_to_dedicated_services() -> None:
    frontend = _locations(FRONTEND.read_text(encoding="utf-8"))
    for key, (upstream, target, _) in ALIASES.items():
        body = frontend.get(key)
        assert body is not None, f"frontend/nginx.conf has no `location {key}`"
        assert re.search(rf"proxy_pass\s+http://{upstream}{re.escape(target)};", body)
        # The response is the service's own: nothing synthesised at the gateway.
        assert not re.search(r"\breturn\s+\d", body), f"{key} must not answer from nginx"
        assert "add_header" not in body and "sub_filter" not in body
        if key == "= /api/weather/healthz":
            assert "limit_req" not in body, "liveness probes are never rate limited"
        else:
            assert "limit_req zone=sahool_api" in body, "readiness does work: keep the limit"
        assert "X-Real-IP" not in body and "X-Forwarded-For" not in body
        assert "auth_request" not in body, "probes are unauthenticated, as in nginx.v9.conf"
        for header in ("Cookie", "Authorization", "X-Tenant-Id", "X-User-Id", "X-Agent-Token"):
            assert re.search(rf'proxy_set_header\s+{header}\s+"";', body), f"{key}: {header}"


def test_prefix_routes_and_other_aliases_are_unchanged() -> None:
    frontend = _locations(FRONTEND.read_text(encoding="utf-8"))
    assert "proxy_pass         http://frontend_platform/api/v1/indicators/;" in (
        frontend["^~ /api/indicators/"]
    )
    assert "proxy_pass         http://frontend_platform/api/v1/weather/;" in (
        frontend["^~ /api/weather/"]
    )
    assert "= /api/weather/readyz" not in frontend, "weather readyz is a separate decision"
    for key in ("= /api/ai-agronomist/healthz", "= /api/rag/readyz", "= /readyz", "= /healthz"):
        assert key in frontend, f"{key} was removed"
    # Exact match: sub-paths of the aliases still take the guarded prefix to the platform.
    assert "= /api/indicators/readyz/" not in frontend


def test_rendered_present_reaches_the_dedicated_private_services() -> None:
    config = _render()
    assert "server sahool-weather-service.railway.internal:8000 resolve;" in config
    assert "server sahool-indicators-service.railway.internal:8000 resolve;" in config
    rendered = _locations(config)
    for key in ALIASES:
        assert key in rendered
    assert '"service_not_deployed"' not in config and "listen unix:" not in config
    assert "unix:" not in config.split("upstream frontend_weather", 1)[1].split("}", 1)[0]


def test_rendered_operator_address_override_is_used() -> None:
    config = _render(
        SAHOOL_WEATHER_SERVICE_UPSTREAM="weather.internal.example:9000",
        SAHOOL_INDICATORS_SERVICE_UPSTREAM="ind.internal.example:9100",
    )
    assert "server weather.internal.example:9000 resolve;" in config
    assert "server ind.internal.example:9100 resolve;" in config
    assert "http://weather.internal.example:9000/healthz /api/weather/healthz;" in config


@pytest.mark.parametrize("which", ["weather", "indicators"])
def test_rendered_absent_uses_stub_with_no_dns_lookup(which) -> None:
    config = _render(**{ABSENT_ENV[which]: "absent"})
    adapter = _adapter()
    block = config.split(f"upstream frontend_{which} {{", 1)[1].split("}", 1)[0]
    assert f"server unix:{adapter.ABSENT_SOCKET};" in block
    assert "resolve" not in block, "an absent service must not be looked up"
    assert f"listen unix:{adapter.ABSENT_SOCKET};" in config
    assert '"service_not_deployed"' in config
    # The other service is unaffected.
    other = "indicators" if which == "weather" else "weather"
    other_block = config.split(f"upstream frontend_{other} {{", 1)[1].split("}", 1)[0]
    assert "resolve;" in other_block and "unix:" not in other_block


def test_render_keeps_every_other_location_identical_between_present_and_absent() -> None:
    present = _locations(_render())
    absent = _locations(
        _render(
            SAHOOL_WEATHER_SERVICE_UPSTREAM="absent", SAHOOL_INDICATORS_SERVICE_UPSTREAM="absent"
        )
    )
    assert set(present) == set(absent)
    for key in present:
        if key in ALIASES:
            continue
        assert present[key] == absent[key], f"{key} changed with weather/indicators absence"


def test_indicators_handler_reports_real_observation_delivery_and_no_secrets() -> None:
    """The proxied body is the real handler's: observation_delivery is its truth (here
    ``not_enabled`` because the drain is off), and it carries no token or payload."""
    code = (
        "import json,sys;sys.path[:0]=['.','/app'];"
        "from fastapi.testclient import TestClient;import main;"
        "r=TestClient(main.app).get('/readyz');"
        "print(json.dumps({'s':r.status_code,'b':r.json()}))"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SAHOOL_", "OBSERVATION"))}
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT / "services" / "indicators-service",
        env={**env, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-600:]
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert res["s"] == 200
    body = res["b"]
    assert body["observation_delivery"] == body["observation_drain"]["delivery"]
    assert body["observation_delivery"] in {"enabled", "not_enabled"}
    assert body["observation_drain"]["token_configured"] in {True, False}
    assert not any("token" in k and isinstance(v, str) for k, v in body["observation_drain"].items())
