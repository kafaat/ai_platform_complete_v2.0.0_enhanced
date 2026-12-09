"""Gateway diagnostic routes forward no client request headers (lab 1790-v1 H3).

The authenticated diagnostics in helm/sahool/files/gateway/routes.conf reach the
service root. They must keep ``auth_request`` and ``proxy_pass_request_headers off``
so a client's provider or credential headers never reach the advisor or RAG process.
The rendered-gateway tests need a helm binary; this check reads the file directly.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROUTES = (
    Path(__file__).resolve().parents[1] / "helm" / "sahool" / "files" / "gateway" / "routes.conf"
)
DIAGNOSTICS = (
    "/api/ai-agronomist/readyz",
    "/api/ai-agronomist/metrics",
    "/api/ai-agronomist/healthz/ai-provider",
    "/api/rag/readyz",
    "/api/rag/metrics",
)


def _location(path: str) -> str:
    text = ROUTES.read_text(encoding="utf-8")
    match = re.search(r"location = " + re.escape(path) + r" \{(.*?)\n\}", text, re.S)
    assert match, f"diagnostic location {path} is missing"
    return match.group(1)


@pytest.mark.parametrize("path", DIAGNOSTICS)
def test_diagnostic_route_authenticates_and_drops_client_headers(path):
    body = _location(path)
    assert "auth_request /_auth_verify;" in body
    assert "proxy_pass_request_headers off;" in body
