"""Permissions carrier C-F180-06: the wiring between its four pull requests, over real handlers.

Each constituent proved its own side. These prove the joins, by feeding what a caller really sends
into the receiver that really checks it:

* the advisor and local-ai-rag sign the tenant that the knowledge graph and rag-retrieval verify;
* a decision review carries the approver's own access token from the platform to decision-service,
  in a header of its own (``Authorization`` on that hop is the service credential), and
  decision-service verifies it again instead of trusting ``X-Reviewed-By``;
* the specialist refusal holds inside the transition's transaction;
* the platform's two assertion channels still consume nonces in the one store it has.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

pytest.importorskip("fastapi")
pytest.importorskip("jwt")
from fastapi import HTTPException  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.security import gateway_deps as G  # noqa: E402
from tests_v9.conftest import make_token  # noqa: E402

TENANT = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
KG_KEY = "carrier-knowledge-graph-hop-key-0123456789"
RAG_KEY = "carrier-rag-retrieval-hop-key-0123456789ab"
SERVICE_TOKEN = "s" * 40

# The channels exactly as the receivers declare them (read from their source, not restated).
KG = ("knowledge-graph", "KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY", ("ai_agronomist",))
RAG = (
    "rag-retrieval",
    "RAG_RETRIEVAL_TENANT_ASSERTION_KEY",
    ("ai_agronomist", "local-ai-rag", "sahool-platform"),
)


def _channel(spec) -> G.AssertionChannel:
    name, key_env, callers = spec
    source = (ROOT / "services" / name / "main.py").read_text(encoding="utf-8")
    assert f'key_env="{key_env}"' in source
    assert all(f'"{caller}"' in source for caller in callers)
    return G.AssertionChannel(
        name, key_env, key_env.replace("TENANT_ASSERTION_KEY", "CALLERS"), callers
    )


def _accept(spec, method: str, path: str, headers) -> str:
    """What the receiver does with these headers; raises its refusal."""
    lowered = httpx.Headers(headers)
    return G.verify_request_tenant(
        _channel(spec),
        method=method,
        path=path,
        headers=lowered,
        tenant_id=lowered.get("x-tenant-id") or "",
        claim_once=lambda _key: None,
    )


# ── the advisor signs to the graph and to retrieval ──────────────────────────────────────────
FIELD = "carrier-field-1"
_FIELD_STATE = {
    "projection_mode": "read_only",
    "canonical_field_state": {
        "schema_version": "canonical_field_state.v1",
        "field_id": FIELD,
        "tenant_id": TENANT,
    },
    "ai_context_pack": {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "ai_policy_envelope": {
            "contract": "sahool.ai_policy_envelope",
            "contract_version": 2,
            "version": "v52",
            "tenant_id": TENANT,
            "policy_mode": "local_only",
            "allowed_tools": [],
            "external_llm_allowed": False,
            "external_tts_allowed": False,
            "ai_generation_allowed": False,
        },
    },
}


@pytest.fixture
def advisor_calls(monkeypatch):
    """The requests one advisor question really sends, by path."""
    from services.ai_agronomist import ai_evidence_runtime as runtime
    from services.ai_agronomist.advisor_request import AdvisorQuery

    monkeypatch.setattr(runtime, "AGENT_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "p" * 40)
    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "0")
    # The crop comes from the owner's season in production; here it only has to exist.
    monkeypatch.setattr(runtime, "_trusted_crop_for_retrieval", lambda *_a: "wheat")
    real = httpx.AsyncClient

    def ask() -> dict[str, httpx.Request]:
        sent: dict[str, httpx.Request] = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            sent[request.url.path] = request
            if request.url.path == f"/internal/fields/{FIELD}/state":
                return httpx.Response(200, json=_FIELD_STATE)
            return httpx.Response(200, json={"annotations": [], "edges": [], "persisted": True})

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
        )
        asyncio.run(
            runtime.build_evidence_response(
                AdvisorQuery(question="ما قياسات الحقل؟", field_id=FIELD),
                endpoint_mode="chat",
                x_tenant_id=TENANT,
                save_agent_tool_audit=lambda _: None,
                save_pending_approval=lambda _: None,
            )
        )
        return sent

    return ask


def test_the_graph_and_retrieval_accept_what_the_advisor_sends(advisor_calls, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY", KG_KEY)
    monkeypatch.setenv("RAG_RETRIEVAL_TENANT_ASSERTION_KEY", RAG_KEY)
    sent = advisor_calls()
    assert _accept(KG, "GET", "/v1/edges", sent["/v1/edges"].headers) == TENANT
    assert _accept(RAG, "POST", "/v1/search", sent["/v1/search"].headers) == TENANT
    assert sent["/v1/search"].headers["x-agent-token"] == SERVICE_TOKEN
    # One key per hop: what was signed for the graph is refused by retrieval.
    with pytest.raises(HTTPException) as refused:
        _accept(RAG, "GET", "/v1/edges", sent["/v1/edges"].headers)
    assert refused.value.status_code == 403


def test_a_hop_key_that_cannot_sign_never_sends_the_request_unsigned(monkeypatch):
    from services.ai_agronomist import ai_evidence_runtime as runtime

    monkeypatch.setenv("KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY", "short")
    with pytest.raises(HTTPException) as refused:
        runtime._hop_tenant_headers(
            "KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY", "knowledge-graph", TENANT, "GET", "/v1/edges"
        )
    assert refused.value.status_code == 502
    monkeypatch.delenv("KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY")  # development: header only
    assert runtime._hop_tenant_headers(
        "KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY", "knowledge-graph", TENANT, "GET", "/v1/edges"
    ) == {"X-Tenant-Id": TENANT}


def test_both_local_ai_rag_calls_to_retrieval_are_signed_for_their_own_path(monkeypatch):
    import ast

    path = ROOT / "services" / "local-ai-rag" / "main.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    signed = {}
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "post"):
            continue
        url = ast.unparse(call.args[0])
        if "RAG_RETRIEVAL_URL" not in url:
            continue
        headers = next(k.value for k in call.keywords if k.arg == "headers")
        assert ast.unparse(headers.func) == "_rag_retrieval_headers", url
        signed["/v1/" + url.split("/v1/")[1].rstrip("'\"")] = ast.literal_eval(headers.args[1])
    assert signed == {"/v1/ingest": "/v1/ingest", "/v1/search": "/v1/search"}

    # The helper itself, run with the module's own names, against the real receiver check.
    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    helper = next(n for n in tree.body if getattr(n, "name", None) == "_rag_retrieval_headers")
    names = {
        "os": __import__("os"),
        "tenant_assertion_headers": tenant_assertion_headers,
        "AGENT_TOKEN": SERVICE_TOKEN,
        "RAG_RETRIEVAL_CALLER": "local-ai-rag",
    }
    exec(compile(ast.Module([helper], []), str(path), "exec"), names)  # noqa: S102
    monkeypatch.setenv("RAG_RETRIEVAL_TENANT_ASSERTION_KEY", RAG_KEY)
    for target in signed:
        headers = names["_rag_retrieval_headers"](TENANT, target)
        assert _accept(RAG, "POST", target, headers) == TENANT


# ── the platform's channels share the one nonce store it has ─────────────────────────────────
@pytest.fixture
def platform_path(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services" / "sahool-platform"))


@pytest.mark.parametrize("name", ["PLATFORM_INTERNAL", "EDGE_SYNC"])
def test_each_platform_channel_consumes_nonces_in_the_platform_store(
    platform_path, monkeypatch, name
):
    """EDGE_SYNC has no store of its own; looking for one would answer 503 in production."""
    import redis
    from api import service_token_auth as auth

    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    channel = getattr(auth, name)
    key = "platform-channel-key-0123456789abcdef-xyz"
    monkeypatch.setenv("SAHOOL_ENV", "production")
    monkeypatch.setenv(channel.key_env, key)
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_REDIS_URL", "redis://platform-store/6")
    monkeypatch.delenv("EDGE_SYNC_TENANT_ASSERTION_REDIS_URL", raising=False)
    stores, seen = [], set()

    class Store:
        def set(self, replay_key, *_a, **_k):
            fresh = replay_key not in seen
            seen.add(replay_key)
            return fresh

    def from_url(url, **_k):
        stores.append(url)
        return Store()

    monkeypatch.setattr(redis.Redis, "from_url", from_url)
    caller = channel.default_allowed[0]
    headers = httpx.Headers(
        tenant_assertion_headers(
            key=key, key_id="current", service=caller, tenant_id=TENANT, method="POST", path="/p"
        )
    )
    ask = dict(method="POST", path="/p", headers=headers, tenant_id=TENANT)
    assert auth.verify_request_tenant(channel, **ask) == TENANT
    with pytest.raises(HTTPException) as replayed:
        auth.verify_request_tenant(channel, **ask)
    assert (replayed.value.status_code, replayed.value.detail) == (403, "tenant_assertion_replayed")
    assert set(stores) == {"redis://platform-store/6"}


# ── the approver's token, from the platform's client into decision-service ───────────────────
def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _token(user: str, tenant: str = TENANT) -> str:
    return "Bearer " + make_token(user_id=user, role="expert", tenant_id=tenant)


@pytest.fixture
def review(monkeypatch):
    """POST a review the way the platform's client does; returns (response, reviewed_by list)."""
    service = ROOT / "services" / "decision-service"
    monkeypatch.syspath_prepend(str(service))
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DECISION_REQUIRE_SIGNED_APPROVER", "true")
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("SAHOOL_SPECIALTY_ENFORCE", raising=False)
    for name in ("persistence", "main"):  # other suites load modules of the same names
        monkeypatch.delitem(sys.modules, name, raising=False)
    main = _load("carrier_decision_main", service / "main.py")
    client = _load(
        "carrier_decision_client",
        ROOT / "services" / "sahool-platform" / "api" / "decision_service_client.py",
    )
    from fastapi.testclient import TestClient

    reviewers: list[str] = []

    async def transition(**kwargs):
        reviewers.append(kwargs["reviewed_by"])
        return {"status": "ok", "state": "approved"}

    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    monkeypatch.setattr(main, "review_decision", transition)
    http = TestClient(main.app)

    def post(*, reviewed_by=None, token=None, tenant=TENANT, extra=None):
        headers = client.decision_service_headers(
            tenant_id=tenant, reviewed_by=reviewed_by, approver_authorization=token
        )
        assert headers["Authorization"] == f"Bearer {SERVICE_TOKEN}"
        response = http.post(
            "/v1/decisions/dec_1/review",
            headers={**headers, **(extra or {})},
            json={
                "action": "approve",
                "candidate_lineage_id": "lin",
                "decision_value_digest": "a" * 64,
                "idempotency_key": "k1",
                "policy_version": "rev/1",
            },
        )
        return response, reviewers

    return post


def test_the_reviewer_of_record_is_the_signed_user(review):
    response, reviewers = review(reviewed_by="expert-1", token=_token("expert-1"))
    assert response.status_code == 200, response.text
    response, reviewers = review(token=_token("expert-1"))  # the header is redundant
    assert response.status_code == 200, response.text
    assert reviewers == ["expert-1", "expert-1"]


@pytest.mark.parametrize(
    ("options", "status", "detail"),
    [
        ({"reviewed_by": "expert-1"}, 401, "verified_approver_required"),
        (
            {"reviewed_by": "someone-else", "token": _token("expert-1")},
            403,
            "approver_identity_mismatch",
        ),
        (
            {"reviewed_by": "expert-1", "token": _token("expert-1", OTHER)},
            403,
            "approver_tenant_mismatch",
        ),
        (
            {"reviewed_by": "expert-1", "token": "Bearer forged.token.x"},
            401,
            "access_token_invalid",
        ),
        # The service credential in the approver's header is not a person.
        (
            {"reviewed_by": "expert-1", "token": f"Bearer {SERVICE_TOKEN}"},
            401,
            "access_token_invalid",
        ),
    ],
    ids=["header-only", "contradicting-header", "other-tenant", "forged", "service-credential"],
)
def test_a_review_without_the_users_own_signature_is_refused(review, options, status, detail):
    response, reviewers = review(**options)
    assert (response.status_code, response.json()["detail"]) == (status, detail), response.text
    assert reviewers == []


def test_a_user_token_in_authorization_does_not_replace_the_service_credential(review):
    response, reviewers = review(
        token=_token("expert-1"), extra={"Authorization": _token("expert-1")}
    )
    assert response.status_code == 401 and reviewers == []


# ── the platform route: the signed identity must be the JWT user ─────────────────────────────
def _request(authorization: str | None):
    from starlette.requests import Request

    headers = [(b"authorization", authorization.encode())] if authorization else []
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})


def test_the_platform_approver_is_the_signed_user_of_the_request(platform_path, monkeypatch):
    from api.routers.decision_review import _approver_identity
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "development")
    user = UserSchema(user_id="expert-1", tenant_id=TENANT, role=UserRole.AGRONOMIST, name_ar="u")
    signed = _approver_identity(_request(_token("expert-1")), user)
    assert (signed.user_id, signed.tenant_id, signed.signed) == ("expert-1", TENANT, True)
    for token in (_token("someone-else"), _token("expert-1", OTHER)):
        with pytest.raises(HTTPException) as refused:
            _approver_identity(_request(token), user)
        assert refused.value.status_code == 403
    assert _approver_identity(_request(None), user) is user  # development only
    monkeypatch.setenv("SAHOOL_ENV", "production")
    with pytest.raises(HTTPException) as refused:
        _approver_identity(_request(None), user)
    assert refused.value.status_code == 401


# ── the specialist refusal is part of the transition's transaction ───────────────────────────
class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _Connection:
    """Answers the reads of ``review_decision``; any write is recorded as a transition."""

    def __init__(self, candidate):
        self.candidate, self.statements = candidate, []

    def transaction(self):
        return _Transaction()

    async def execute(self, sql, *_a):
        self.statements.append(sql)

    async def close(self):
        return None

    async def fetchrow(self, sql, *_a):
        self.statements.append(sql)
        if "SELECT created_by, decision_type" in sql:
            return self.candidate
        return None

    @property
    def transitioned(self) -> bool:
        return any("UPDATE decision_record" in s for s in self.statements)


def _review_in_transaction(monkeypatch, *, decision_type, created_by, action="approve", value=None):
    pytest.importorskip("asyncpg")
    monkeypatch.syspath_prepend(str(ROOT / "services" / "decision-service"))
    monkeypatch.delitem(sys.modules, "persistence", raising=False)
    persistence = _load(
        "carrier_persistence", ROOT / "services" / "decision-service" / "persistence.py"
    )
    connection = _Connection(
        {
            "created_by": created_by,
            "decision_type": decision_type,
            "decision_value": json.dumps(value or {}),
        }
    )

    async def connect():
        return connection

    monkeypatch.setattr(persistence, "_connect", connect)
    result = asyncio.run(
        persistence.review_decision(
            tenant_id=TENANT,
            decision_id="dec_1",
            action=action,
            new_state="approved" if action == "approve" else "rejected",
            reason="checked",
            reviewed_by="U-One",
            candidate_lineage_id="lin",
            idempotency_key="k1",
            policy_version="rev/1",
            decision_value_digest="a" * 64,
        )
    )
    return result, connection


@pytest.mark.parametrize("separation", ["true", "false"])
@pytest.mark.parametrize(
    ("decision_type", "created_by", "value", "code"),
    [
        ("irrigation_plan", "u-one", None, "sod_self_approval_refused"),
        ("soil_execution", None, None, "sod_recorder_unknown"),
        ("drone_release", "u-two", None, "specialty_policy_unknown_decision_type"),
        (
            "recommendation",
            "u-one",
            {"operation_type": "herbicide_spot"},
            "sod_self_approval_refused",
        ),
    ],
)
def test_the_transaction_refuses_a_specialist_approval_by_itself(
    monkeypatch, separation, decision_type, created_by, value, code
):
    """Whatever the tenant's own separation-of-duties switch and single-operator exception say."""
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "1")
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", separation)
    monkeypatch.setenv("DECISION_SELF_APPROVAL_TENANTS", TENANT)
    result, connection = _review_in_transaction(
        monkeypatch, decision_type=decision_type, created_by=created_by, value=value
    )
    assert (result["status"], result["reason"]) == ("forbidden", code)
    assert result["detail"]["error"] == code
    assert not connection.transitioned


def test_the_transaction_lets_the_independent_and_the_non_specialist_through(monkeypatch):
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "1")
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "false")
    for kind, creator in (("irrigation_plan", "u-two"), ("crop_twin", "u-one")):
        _, connection = _review_in_transaction(monkeypatch, decision_type=kind, created_by=creator)
        assert connection.transitioned, kind
    # A rejection and the switched-off policy read no candidate for the specialist rule.
    _, connection = _review_in_transaction(
        monkeypatch, decision_type="irrigation_plan", created_by="u-one", action="reject"
    )
    assert connection.transitioned
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "0")
    _, connection = _review_in_transaction(
        monkeypatch, decision_type="irrigation_plan", created_by="u-one"
    )
    assert connection.transitioned
    assert not any("SELECT created_by, decision_type" in s for s in connection.statements)
