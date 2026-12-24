"""Permissions carrier C-F180-06: the wiring between its four pull requests, over real handlers.

Each constituent proved its own side. These prove the joins, by feeding what a caller really sends
into the receiver that really checks it:

* the advisor and local-ai-rag sign the tenant that the knowledge graph and rag-retrieval verify;
* a decision review carries the approver's own access token from the platform to decision-service,
  in a header of its own (``Authorization`` on that hop is the service credential), and
  decision-service verifies it again instead of trusting ``X-Reviewed-By``;
* the platform's two assertion channels still consume nonces in the one store it has.

The fourth join, the specialist refusal inside the transition's transaction, needs a database and is
proven in services/decision-service/tests/test_wx10_7_decision_review.py on real PostgreSQL.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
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
KG_KEY = "g" * 42
RAG_KEY = "r" * 42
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
    # Other suites load other services' modules under the same top-level names (persistence,
    # agronomic_context, ...): this service imports its own, and leaves none behind.
    own = {p.stem for p in service.iterdir() if p.suffix == ".py" or p.is_dir()} - {"tests"}
    outside = {n: m for n, m in sys.modules.items() if n.split(".")[0] in own}
    for name in outside:
        del sys.modules[name]
    monkeypatch.syspath_prepend(str(service))
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DECISION_REQUIRE_SIGNED_APPROVER", "true")
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("SAHOOL_SPECIALTY_ENFORCE", raising=False)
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

    post.main = main
    yield post
    for name in [n for n in sys.modules if n.split(".")[0] in own]:
        del sys.modules[name]
    sys.modules.update(outside)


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


def test_production_needs_a_signed_approver_whatever_the_flag_says(review, monkeypatch):
    monkeypatch.setenv("DECISION_REQUIRE_SIGNED_APPROVER", "false")
    monkeypatch.setattr(review.main, "_is_production", lambda: True)
    response, reviewers = review(reviewed_by="expert-1")
    assert (response.status_code, response.json()["detail"]) == (401, "verified_approver_required")
    assert reviewers == []


@pytest.mark.parametrize(
    ("flag", "helm_key", "second"),
    [
        ("SAHOOL_SPECIALTY_ENFORCE", "specialtyEnforce", "sahool-decision-service"),
        ("SAHOOL_FARM_SCOPE_ENFORCE", "farmScopeEnforce", "sahool-field-management"),
    ],
)
def test_one_switch_reaches_the_platform_and_the_other_enforcing_service(flag, helm_key, second):
    """The platform checks the specialty and decision-service the separation of duties (ADR-0052);
    the platform and field-management-service each check the farm scope of their own routes
    (ADR-0053): a switch that reached one of them would skip the other check silently."""
    import yaml

    services = ("sahool-platform", second)
    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    assert {compose["services"][s]["environment"].get(flag) for s in services} == {
        f"${{{flag}:-0}}"
    }
    values = yaml.safe_load((ROOT / "helm/sahool/values.yaml").read_text(encoding="utf-8"))
    assert values["global"][helm_key] is False
    template = (ROOT / "helm/sahool/templates/deployments.yaml").read_text(encoding="utf-8")
    assert f'(list "{services[0]}" "{services[1]}")' in template and f"- name: {flag}" in template


# ── the platform route: the signed identity must be the JWT user ─────────────────────────────
def _request(authorization: str | None):
    from starlette.requests import Request

    headers = [(b"authorization", authorization.encode())] if authorization else []
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})


def test_the_platform_approver_is_the_signed_user_of_the_request(platform_path, monkeypatch):
    from api.routers.rbac import _approver_identity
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


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_the_platform_hands_decision_service_the_approvers_own_token(
    platform_path, monkeypatch, action
):
    """decision-service verifies the approver's signature itself, so it must be sent the token."""
    import asyncio

    from api.routers.rbac import SPECIALTY_FLAG, signed_review_approver
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv(SPECIALTY_FLAG, raising=False)
    user = UserSchema(user_id="expert-1", tenant_id=TENANT, role=UserRole.AGRONOMIST, name_ar="u")
    token = _token("expert-1")
    approver, forwarded = asyncio.run(signed_review_approver(_request(token), user, "d-1", action))
    assert (approver.user_id, forwarded) == ("expert-1", {"approver_authorization": token})


def test_helm_carries_every_assertion_key_rotation_compose_does():
    """A receiver whose previous key compose can pass must be able to receive it in the chart too."""
    import yaml

    suffix = "_TENANT_ASSERTION_PREVIOUS_KEY"
    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    values = yaml.safe_load((ROOT / "helm/sahool/values.yaml").read_text(encoding="utf-8"))
    refs, receivers = values["global"]["optionalSecretRefs"], set()
    for service, spec in compose["services"].items():
        for name in spec.get("environment") or {}:
            if not name.endswith(suffix) or service not in values["workloads"]:
                continue
            workload = values["workloads"][service]
            assert refs[workload["optionalSecretEnv"][name]] == "", (service, name)
            assert workload["env"][f"{name}_ID"] == "previous", (service, name)
            assert name.removesuffix("_PREVIOUS_KEY") + "_KEY" in workload["secretEnv"], name
            receivers.add(service)
    assert receivers == {
        "sahool-platform",
        "sahool-field-management",
        "sahool-knowledge-graph",
        "sahool-rag-retrieval",
    }


@pytest.mark.parametrize("path", ["nginx/nginx.v9.conf", "helm/sahool/files/gateway/routes.conf"])
def test_both_gateways_hand_the_graph_the_users_token(path):
    """The graph verifies the user's own token (ADR-0053): without it every gateway user is 401."""
    config = (ROOT / path).read_text(encoding="utf-8")
    block = re.search(r"^\s*location /api/knowledge-graph/ \{$(.*?)^\s*\}$", config, re.S | re.M)[1]
    lines = [line.strip() for line in block.splitlines()]
    cookie = lines.index('if ($cookie_sahool_at) { set $fwd_auth "Bearer $cookie_sahool_at"; }')
    sent = [line for line in lines if re.match(r"proxy_set_header\s+Authorization\s", line)]
    assert sent == ["proxy_set_header Authorization $fwd_auth;"], (path, sent)
    assert cookie < lines.index(sent[0]), "the cookie user has no token before the bridge"


# ── the platform as the client of the task owner ─────────────────────────────────────────────
@pytest.fixture
def owner_answers(platform_path, monkeypatch):
    """Point the platform's owner client at a transport that answers ``(status, body)``."""
    from api.routers import tasks

    monkeypatch.setenv("FIELD_SERVICE_URL", "http://field-management")
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", "f" * 42)
    real, sent = httpx.AsyncClient, []

    def answer(status: int, body: dict):
        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(status, json=body)

        monkeypatch.setattr(
            tasks.httpx,
            "AsyncClient",
            lambda **_kw: real(transport=httpx.MockTransport(handler)),
        )
        return tasks, sent

    return answer


def _weather_request(**changes):
    from api.routers.weather import WeatherTaskFromPlanRequest

    fields = {"field_id": "f-1", "lat": 15.302, "lon": 44.202, "notes": "n", **changes}
    return WeatherTaskFromPlanRequest(**fields)


_DRAFT = {
    "field_id": "f-1",
    "task_type": "spraying",
    "priority": 2,
    "recommended_date": "2026-12-24",
    "estimated_duration_min": 60,
    "estimated_cost_usd": None,
    "assigned_to": None,
    "notes": "n",
    "source_event_type": "weather.operation_plan",
    "source_agent": "weather-engine",
}


@pytest.mark.parametrize(
    ("owner", "platform", "detail"),
    [
        (404, 404, {"code": "field_not_found"}),
        (409, 409, {"code": "point_outside_field"}),
        (422, 422, {"code": "bad_request"}),
        # The owner refusing the platform itself, or failing, is an outage and not the user's fault.
        (401, 503, "field_task_owner_http_401"),
        (403, 503, "field_task_owner_http_403"),
        (500, 503, "field_task_owner_http_500"),
    ],
)
def test_the_owners_refusal_of_a_weather_task_keeps_its_status(
    owner_answers, owner, platform, detail
):
    from types import SimpleNamespace

    tasks, sent = owner_answers(owner, {"detail": detail})
    user = SimpleNamespace(tenant_id=TENANT)
    # No connection: a refusal reads and writes nothing in the platform's database.
    with pytest.raises(HTTPException) as refused:
        asyncio.run(tasks.create_weather_task(None, user, _weather_request(), _DRAFT, "k-1"))
    assert (refused.value.status_code, refused.value.detail) == (platform, detail)
    assert len(sent) == 1, "refused, and not asked again"


def test_the_clients_idempotency_key_reaches_the_task_owner(owner_answers):
    from types import SimpleNamespace

    tasks, sent = owner_answers(409, {"detail": {"code": "point_outside_field"}})
    user = SimpleNamespace(tenant_id=TENANT)
    for client_key in ("k-1", "k-2", "k-1", None, " "):
        with pytest.raises(HTTPException):
            asyncio.run(
                tasks.create_weather_task(None, user, _weather_request(), _DRAFT, client_key)
            )
    one, two, again, absent, blank = [r.headers["idempotency-key"] for r in sent]
    assert one == again and len({one, two, absent}) == 3 and absent == blank


# ── the farm scope of a request the platform cannot check ────────────────────────────────────
def _scoped_request(role: str, farm_id: str):
    from types import SimpleNamespace

    from core.canonical_schemas import UserRole, UserSchema

    user = UserSchema(user_id="u-1", tenant_id=TENANT, role=UserRole(role), name_ar="u")
    return user, SimpleNamespace(farm_id=farm_id, field_id="f-1")


def test_without_a_database_a_request_that_names_no_farm_is_refused(platform_path, monkeypatch):
    """An omitted farm must not become "not farm-scoped" because the field cannot be looked up."""
    from api import farm_scope, platform_runtime

    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)

    def ask(role: str, farm: str):
        return asyncio.run(farm_scope.on_the_fields_farm(*_scoped_request(role, farm)))

    for role in ("manager", "agronomist", "worker"):
        with pytest.raises(HTTPException) as refused:
            ask(role, "")
        assert (refused.value.status_code, refused.value.detail) == (503, "farm_scope_unavailable")
    # A named farm goes on: the core refuses it while the scope was not loaded from the server.
    assert ask("manager", "farm-1").farm_id == "farm-1"
    assert ask("owner", "").farm_id == ""


def test_helm_lets_the_platform_reach_the_task_owner():
    """The platform writes tasks through field-management: address, key and allowlist."""
    import yaml

    tasks = (ROOT / "services/sahool-platform/api/routers/tasks.py").read_text(encoding="utf-8")
    caller = re.search(r'^OWNER_CALLER = "([^"]+)"$', tasks, re.M)[1]
    values = yaml.safe_load((ROOT / "helm/sahool/values.yaml").read_text(encoding="utf-8"))
    platform = values["workloads"]["sahool-platform"]
    owner = values["workloads"]["sahool-field-management"]
    key = "FIELD_SERVICE_TENANT_ASSERTION_KEY"
    assert platform["env"]["FIELD_SERVICE_URL"] == f"http://sahool-field-management:{owner['port']}"
    assert platform["secretEnv"][key] == owner["secretEnv"][key]
    assert caller in owner["env"]["FIELD_SERVICE_ALLOWED_CALLERS"].split(",")
