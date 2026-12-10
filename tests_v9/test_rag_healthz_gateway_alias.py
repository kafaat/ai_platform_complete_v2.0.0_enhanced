"""/api/rag/healthz reaches rag-retrieval's root liveness route in every gateway.

rag-retrieval declares ``@app.get("/healthz")`` at the service root
(services/rag-retrieval/main.py). Each gateway's ``/api/rag/`` prefix rewrites to
``/v1/``, so the public alias reached ``/v1/healthz``, which the service does not
declare (advisor review residual after F10). The alias mirrors
``/api/ai-agronomist/healthz``: exact match, service root, no ``auth_request``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
GATEWAYS = {
    "nginx.v9": (ROOT / "nginx" / "nginx.v9.conf", "http://rag_backend/healthz;"),
    "helm": (
        ROOT / "helm" / "sahool" / "files" / "gateway" / "routes.conf",
        "http://sahool_rag_retrieval/healthz;",
    ),
    "frontend": (ROOT / "frontend" / "nginx.conf", "http://frontend_rag/healthz;"),
}


def _exact_block(text: str, path: str) -> str:
    matches = re.findall(r"location = " + re.escape(path) + r" \{(.*?)\n\s*\}", text, re.S)
    assert len(matches) == 1, f"expected exactly one exact location for {path}, got {len(matches)}"
    return matches[0]


@pytest.mark.parametrize("gateway", sorted(GATEWAYS))
def test_rag_healthz_alias_targets_service_root_without_auth(gateway):
    conf, target = GATEWAYS[gateway]
    body = _exact_block(conf.read_text(encoding="utf-8"), "/api/rag/healthz")
    proxy = re.findall(r"proxy_pass\s+(\S+)", body)
    assert proxy == [target], f"{gateway}: /api/rag/healthz must proxy to the service root"
    assert "/v1/" not in body
    assert "auth_request" not in body, f"{gateway}: liveness stays unauthenticated"


@pytest.mark.parametrize("gateway", sorted(GATEWAYS))
def test_rag_healthz_alias_matches_agronomist_liveness_shape(gateway):
    conf, _ = GATEWAYS[gateway]
    text = conf.read_text(encoding="utf-8")
    rag = _exact_block(text, "/api/rag/healthz")
    agro = _exact_block(text, "/api/ai-agronomist/healthz")

    def shape(body: str) -> list[str]:
        lines = [ln.strip() for ln in body.strip().splitlines() if ln.strip()]
        lines = [ln for ln in lines if not ln.startswith(("proxy_pass", "proxy_redirect", "#"))]
        return lines

    assert shape(rag) == shape(agro), f"{gateway}: rag liveness drifted from the agronomist one"
