"""F180-N06 (ADR-0053): internal paths no longer take the tenant from a bare ``X-Tenant-Id``.

INTERNAL-SERVICES-TRUST-CLIENT-X-TENANT-ID-WITHOUT-TOKEN-01 (DT-08 / AI-18): the advisor, the
knowledge graph and rag-retrieval took the tenant from ``X-Tenant-Id`` alone (or behind the
shared ``SAHOOL_AGENT_TOKEN``), so any container on the internal network could act for any
tenant. Each path now runs the W0-05 receiver (``shared.security.gateway_deps``, lifted from
``api.service_token_auth``) for its own hop key. Per path, over the real FastAPI handler, with
an assertion really signed by ``shared.security.tenant_assertion_headers``:

* no assertion (header only) -> 401 ``tenant_assertion_required``;
* an assertion for tenant A with ``X-Tenant-Id: B`` -> 403;
* an assertion minted for another path -> 403;
* a body tenant other than the asserted one -> 403 (where the body carries one);
* the happy path reaches the handler with exactly the asserted tenant.

Gateway users (advisor and graph) carry their access token instead, verified in the service.
Roll-out (the field-management / decision-service staging): development without the hop key
keeps header-only; production, or any environment with the key set, refuses it.
"""

from __future__ import annotations

import importlib.util
import sys
import time
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from shared.security.tenant_assertion_headers import tenant_assertion_headers  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TOKEN = "f180-n06-agent-token-0123456789abcdef"
JWT_SECRET = "f180-n06-jwt-secret-0123456789abcdefghijkl"
TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
KEYS = {
    "ai-agronomist": "AI_AGRONOMIST_TENANT_ASSERTION_KEY",
    "knowledge-graph": "KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY",
    "rag-retrieval": "RAG_RETRIEVAL_TENANT_ASSERTION_KEY",
}
KEY = "f180-n06-hop-assertion-key-0123456789abcdef"
CALLER = {"ai-agronomist": "supervisor-agent", "knowledge-graph": "ai_agronomist"}
CALLER["rag-retrieval"] = "ai_agronomist"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("SAHOOL_ENV", "development")
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    for var in KEYS.values():
        monkeypatch.setenv(var, KEY)
        monkeypatch.delenv(var.removesuffix("_KEY") + "_REDIS_URL", raising=False)
    monkeypatch.setenv("AI_AGRONOMIST_ALLOWED_CALLERS", "supervisor-agent")
    for var in ("KNOWLEDGE_GRAPH_ALLOWED_CALLERS", "RAG_RETRIEVAL_ALLOWED_CALLERS"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


# ── the three services, each with the handler's downstream replaced by an echo ──────────────


@pytest.fixture
def advisor(env):
    from services.ai_agronomist import agent_stores as S
    from services.ai_agronomist import main as M
    from services.ai_agronomist.ai_evidence_runtime import validate_advisor_request_scope

    seen: list[str] = []

    async def runtime(req, *, x_tenant_id, x_agent_token, **_):
        tenant = validate_advisor_request_scope(req, x_tenant_id, x_agent_token)
        seen.append(tenant)
        return {"tenant": tenant}

    env.setattr(M, "_build_evidence_response_runtime", runtime)
    env.setattr(M, "_APPROVAL_STORE", S.InMemoryApprovalStore())
    return TestClient(M.app), seen


@pytest.fixture
def graph(env, tmp_path):
    service = ROOT / "services" / "knowledge-graph"
    env.syspath_prepend(str(service))
    env.setenv("KG_SQLITE_PATH", str(tmp_path / "kg.sqlite"))
    env.delitem(sys.modules, "kg_store", raising=False)
    try:
        main = _load(f"_kg_main_n06_{uuid.uuid4().hex[:6]}", service / "main.py")
    except ImportError:
        pytest.skip("knowledge-graph dependencies unavailable")
    return TestClient(main.app), main


@pytest.fixture
def rag(env):
    service = ROOT / "services" / "rag-retrieval"
    env.syspath_prepend(str(service))
    env.delenv("RAG_REINDEX_PROFILE_MANIFEST", raising=False)
    try:
        main = _load(f"_rag_main_n06_{uuid.uuid4().hex[:6]}", service / "main.py")
    except Exception:  # noqa: BLE001 — missing dependencies in a light environment
        pytest.skip("rag-retrieval dependencies unavailable")
    seen: list[str] = []

    def search(req, tenant_id):
        seen.append(tenant_id)
        return {"annotations": [], "tenant": tenant_id}

    def ingest(chunks):
        seen.extend(c.tenant_id for c in chunks)
        return []

    env.setattr(main, "_search_blocking", search)
    env.setattr(main, "_ingest_blocking", ingest)
    return TestClient(main.app), seen


# ── the twelve paths: (service, method, path, body builder) ─────────────────────────────────

ADVISOR_BODY = {"question": "ما حالة القمح؟"}


def _chunk(tenant: str) -> dict:
    return {
        "chunk_id": "c-n06",
        "tenant_id": tenant,
        "text": "wheat needs water",
        "source_type": "manual",
        "document_id": "doc-n06",
        "chunk_index": 0,
        "total_chunks": 1,
        "metadata": {"evidence_level": "field"},
    }


PATHS = [
    ("ai-agronomist", "POST", "/v1/query", lambda t: {**ADVISOR_BODY, "tenant_id": t}),
    ("ai-agronomist", "POST", "/v1/chat", lambda t: {**ADVISOR_BODY, "tenant_id": t}),
    ("ai-agronomist", "POST", "/v1/explain", lambda t: {**ADVISOR_BODY, "tenant_id": t}),
    ("ai-agronomist", "POST", "/v1/recommend", lambda t: {**ADVISOR_BODY, "tenant_id": t}),
    ("ai-agronomist", "GET", "/v1/approvals/pending", None),
    ("ai-agronomist", "POST", "/v1/approvals/approve", lambda t: {"approval": {"id": "apr_x"}}),
    ("ai-agronomist", "POST", "/v1/approvals/deny", lambda t: {"approval": {"id": "apr_x"}}),
    ("ai-agronomist", "POST", "/v1/approvals/resume", lambda t: {"approval_id": "apr_x"}),
    ("knowledge-graph", "GET", "/v1/edges", None),
    ("knowledge-graph", "POST", "/graphql", lambda t: {"query": "{ nodes { id } }"}),
    ("rag-retrieval", "POST", "/v1/search", lambda t: {"tenant_id": t, "query": "wheat"}),
    ("rag-retrieval", "POST", "/v1/ingest", lambda t: {"chunks": [_chunk(t)]}),
]
IDS = [f"{svc}:{path}" for svc, _m, path, _b in PATHS]


@pytest.fixture
def services(request):
    return {
        "ai-agronomist": lambda: request.getfixturevalue("advisor")[0],
        "knowledge-graph": lambda: request.getfixturevalue("graph")[0],
        "rag-retrieval": lambda: request.getfixturevalue("rag")[0],
    }


def _signed(service: str, tenant: str, method: str, path: str, *, caller: str | None = None):
    return tenant_assertion_headers(
        key=KEY,
        key_id="current",
        service=caller or CALLER[service],
        tenant_id=tenant,
        method=method,
        path=path,
    )


def _base_headers(service: str) -> dict[str, str]:
    # Advisor approvals also need the gateway's user headers; rag needs the service token.
    if service == "ai-agronomist":
        return {"X-User-Id": "approver-1", "X-User-Role": "expert"}
    if service == "rag-retrieval":
        return {"X-Agent-Token": TOKEN}
    return {}


def _send(client, method: str, path: str, headers: dict, body):
    if method == "GET":
        return client.get(path, headers=headers)
    return client.post(path, headers=headers, json=body)


def _detail(r) -> str:
    try:
        return str(r.json().get("detail"))
    except ValueError:
        return r.text


GATE = ("tenant_assertion", "caller_not_allowed", "tenant_required", "tenant_mismatch")


@pytest.mark.parametrize(("service", "method", "path", "body"), PATHS, ids=IDS)
def test_header_only_is_refused_401(services, service, method, path, body):
    client = services[service]()
    headers = {**_base_headers(service), "X-Tenant-Id": TENANT_A}
    r = _send(client, method, path, headers, body(TENANT_A) if body else None)
    assert (r.status_code, _detail(r)) == (401, "tenant_assertion_required"), r.text


@pytest.mark.parametrize(("service", "method", "path", "body"), PATHS, ids=IDS)
def test_an_assertion_for_another_tenant_is_refused_403(services, service, method, path, body):
    client = services[service]()
    headers = {**_base_headers(service), **_signed(service, TENANT_A, method, path)}
    headers["X-Tenant-Id"] = TENANT_B
    r = _send(client, method, path, headers, body(TENANT_B) if body else None)
    assert r.status_code == 403 and "invalid_tenant_assertion" in _detail(r), r.text


@pytest.mark.parametrize(("service", "method", "path", "body"), PATHS, ids=IDS)
def test_an_assertion_for_another_path_is_refused_403(services, service, method, path, body):
    client = services[service]()
    other = "/v1/other" if path != "/v1/other" else "/v1/else"
    headers = {**_base_headers(service), **_signed(service, TENANT_A, method, other)}
    r = _send(client, method, path, headers, body(TENANT_A) if body else None)
    assert r.status_code == 403 and "scope mismatch" in _detail(r), r.text


@pytest.mark.parametrize(("service", "method", "path", "body"), PATHS, ids=IDS)
def test_a_caller_outside_the_hop_allowlist_is_refused_403(services, service, method, path, body):
    client = services[service]()
    headers = {
        **_base_headers(service),
        **_signed(service, TENANT_A, method, path, caller="video-processor"),
    }
    r = _send(client, method, path, headers, body(TENANT_A) if body else None)
    assert (r.status_code, _detail(r)) == (403, "caller_not_allowed"), r.text


@pytest.mark.parametrize(("service", "method", "path", "body"), PATHS, ids=IDS)
def test_a_valid_assertion_passes_the_gate(services, service, method, path, body):
    client = services[service]()
    headers = {**_base_headers(service), **_signed(service, TENANT_A, method, path)}
    r = _send(client, method, path, headers, body(TENANT_A) if body else None)
    assert r.status_code not in (401, 503), r.text
    assert not any(code in _detail(r) for code in GATE), r.text


def test_the_happy_paths_act_for_exactly_the_asserted_tenant(advisor, graph, rag):
    client, seen = advisor
    for path in ("/v1/query", "/v1/chat", "/v1/explain", "/v1/recommend"):
        r = client.post(
            path, json=ADVISOR_BODY, headers=_signed("ai-agronomist", TENANT_A, "POST", path)
        )
        assert r.status_code == 200 and r.json() == {"tenant": TENANT_A}, r.text
    assert seen == [TENANT_A] * 4
    r = client.get(
        "/v1/approvals/pending",
        headers={
            **_base_headers("ai-agronomist"),
            **_signed("ai-agronomist", TENANT_A, "GET", "/v1/approvals/pending"),
        },
    )
    assert r.status_code == 200 and r.json()["count"] == 0, r.text

    kg, _main = graph
    r = kg.get("/v1/edges", headers=_signed("knowledge-graph", TENANT_A, "GET", "/v1/edges"))
    assert r.status_code == 200, r.text

    rag_client, rag_seen = rag
    for path, body in (
        ("/v1/search", {"tenant_id": TENANT_A, "query": "wheat"}),
        ("/v1/ingest", {"chunks": [_chunk(TENANT_A)]}),
    ):
        r = rag_client.post(
            path,
            json=body,
            headers={"X-Agent-Token": TOKEN, **_signed("rag-retrieval", TENANT_A, "POST", path)},
        )
        assert r.status_code == 200, r.text
    assert rag_seen == [TENANT_A, TENANT_A]


@pytest.mark.parametrize(
    ("service", "path", "body"),
    [
        ("ai-agronomist", "/v1/query", lambda t: {**ADVISOR_BODY, "tenant_id": t}),
        ("rag-retrieval", "/v1/search", lambda t: {"tenant_id": t, "query": "wheat"}),
        ("rag-retrieval", "/v1/ingest", lambda t: {"chunks": [_chunk(t)]}),
    ],
    ids=["advisor-query", "rag-search", "rag-ingest"],
)
def test_a_body_tenant_other_than_the_asserted_one_is_refused_403(services, service, path, body):
    client = services[service]()
    headers = {**_base_headers(service), **_signed(service, TENANT_A, "POST", path)}
    r = client.post(path, json=body(TENANT_B), headers=headers)
    assert (r.status_code, _detail(r)) == (403, "tenant_mismatch"), r.text


def test_a_replayed_assertion_is_refused(rag, monkeypatch):
    """The nonce is consumed once (the replay store answers 'already seen' the second time)."""
    client, _seen = rag
    from shared.security import gateway_deps

    claimed: set[str] = set()

    class _Redis:
        @staticmethod
        def from_url(*_a, **_k):
            return _Redis()

        def set(self, key, *_a, **_k):
            if key in claimed:
                return None
            claimed.add(key)
            return True

    monkeypatch.setenv("RAG_RETRIEVAL_TENANT_ASSERTION_REDIS_URL", "redis://replay-store")
    monkeypatch.setitem(sys.modules, "redis", type("m", (), {"Redis": _Redis}))
    headers = {
        "X-Agent-Token": TOKEN,
        **_signed("rag-retrieval", TENANT_A, "POST", "/v1/search"),
    }
    body = {"tenant_id": TENANT_A, "query": "wheat"}
    assert client.post("/v1/search", json=body, headers=headers).status_code == 200
    r = client.post("/v1/search", json=body, headers=headers)
    assert (r.status_code, _detail(r)) == (403, "tenant_assertion_replayed"), r.text
    assert gateway_deps.claim_assertion_once  # the receiver's own store, not a parallel one


# ── gateway users: the access token, verified in the service ───────────────────────────────


def _jwt(tenant: str, *, secret: str = JWT_SECRET) -> str:
    import jwt

    now = int(time.time())
    claims = {
        "sub": "user-1",
        "tenant_id": tenant,
        "role": "expert",
        "aud": "sahool",
        "iss": "sahool-auth",
        "jti": uuid.uuid4().hex,
        "iat": now,
        "exp": now + 300,
    }
    return jwt.encode(claims, secret, algorithm="HS256")


@pytest.mark.parametrize(
    ("service", "method", "path", "body"),
    [p for p in PATHS if p[0] in ("ai-agronomist", "knowledge-graph")],
    ids=[i for i, p in zip(IDS, PATHS, strict=True) if p[0] != "rag-retrieval"],
)
def test_a_gateway_user_token_proves_the_tenant(services, service, method, path, body):
    pytest.importorskip("jwt")
    client = services[service]()
    base = {**_base_headers(service), "Authorization": f"Bearer {_jwt(TENANT_A)}"}
    ok = _send(
        client, method, path, {**base, "X-Tenant-Id": TENANT_A}, body(TENANT_A) if body else None
    )
    assert ok.status_code not in (401, 503) and not any(c in _detail(ok) for c in GATE), ok.text
    other = _send(
        client, method, path, {**base, "X-Tenant-Id": TENANT_B}, body(TENANT_B) if body else None
    )
    assert (other.status_code, _detail(other)) == (403, "tenant_mismatch"), other.text
    forged = {
        **_base_headers(service),
        "Authorization": f"Bearer {_jwt(TENANT_A, secret='x' * 40)}",
    }
    forged["X-Tenant-Id"] = TENANT_A
    r = _send(client, method, path, forged, body(TENANT_A) if body else None)
    assert (r.status_code, _detail(r)) == (401, "access_token_invalid"), r.text


# ── roll-out: the field-management / decision-service staging ──────────────────────────────


def test_development_without_the_hop_key_keeps_header_only(graph, env):
    client, _main = graph
    env.delenv("KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY")
    assert client.get("/v1/edges", headers={"X-Tenant-Id": TENANT_A}).status_code == 200
    r = client.get("/v1/edges")
    assert (r.status_code, _detail(r)) == (403, "missing_tenant")


def test_production_refuses_header_only_even_without_the_key(graph, env):
    client, _main = graph
    env.delenv("KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY")
    env.setenv("SAHOOL_ENV", "production")
    r = client.get("/v1/edges", headers={"X-Tenant-Id": TENANT_A})
    assert (r.status_code, _detail(r)) == (401, "tenant_assertion_required"), r.text
    signed = _signed("knowledge-graph", TENANT_A, "GET", "/v1/edges")
    r = client.get("/v1/edges", headers=signed)
    assert (r.status_code, _detail(r)) == (503, "knowledge-graph_tenant_assertion_unavailable")


def test_the_platform_caller_signs_every_rag_search(env, monkeypatch):
    """``shared.knowledge.georag_evidence.fetch_annotations`` (crop twin -> rag-retrieval) sends
    a fresh assertion per request once the hop key is set, and none before."""
    from shared.knowledge import georag_evidence as G
    from shared.security.service_tenant_assertion import verify_tenant_assertion

    sent: list[dict] = []

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"annotations": []}

    def post(url, *, json, headers, **_):
        sent.append(headers)
        return _Resp()

    monkeypatch.setattr(G.httpx, "post", post)
    for _ in range(2):
        G.fetch_annotations("http://rag", tenant_id=TENANT_A, field_id=None, query="q")
    assert len({h["X-Request-Id"] for h in sent}) == 2
    for h in sent:
        assert h["X-Service-Name"] == "sahool-platform" and h["X-Tenant-Id"] == TENANT_A
        verify_tenant_assertion(
            h["X-Tenant-Assertion"],
            {"current": KEY},
            "sahool-platform",
            TENANT_A,
            expected_method="POST",
            expected_path="/v1/search",
            expected_request_id=h["X-Request-Id"],
        )
    env.delenv("RAG_RETRIEVAL_TENANT_ASSERTION_KEY")
    sent.clear()
    G.fetch_annotations("http://rag", tenant_id=TENANT_A, field_id=None, query="q")
    assert "X-Tenant-Assertion" not in sent[0]
