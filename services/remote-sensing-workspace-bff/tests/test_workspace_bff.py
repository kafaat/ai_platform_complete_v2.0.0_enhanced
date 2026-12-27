import importlib.util
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

SPEC = importlib.util.spec_from_file_location(
    "workspace_bff_main", Path(__file__).parents[1] / "main.py"
)
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)
client = TestClient(mod.app)
ASYNC_CLIENT = httpx.AsyncClient  # the real one: the fixtures below replace the module's

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def platform_identity(monkeypatch):
    state = {
        "status": 200,
        "body": {"user": {"tenant_id": "t", "permissions": ["recommendation:view"]}},
        "requests": [],
    }

    def handler(request):
        state["requests"].append(request)
        if request.url.path == "/api/v1/auth/me":
            return httpx.Response(state["status"], json=state["body"])
        return httpx.Response(503, json={"detail": "controlled unavailable upstream"})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        mod.httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(handler),
            **kw,
        ),
    )
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "decision-only-secret")
    return state


def test_health():
    assert client.get("/healthz").status_code == 200


def test_unknown_section_fails_before_upstream_calls():
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "unknown"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 422


def test_ground_section_is_honest_when_task_service_missing(monkeypatch):
    monkeypatch.setattr(mod, "TASK_URL", "")
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "ground"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 200
    assert response.json()["sections"]["ground"]["configured"] is False


def test_outcomes_is_legal_workspace_section():
    assert "outcomes" in mod._ALLOWED


def test_readyz_reports_optional_task_service():
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["task_service_configured"] is False


def test_overview_counts_use_real_upstream_keys(monkeypatch):
    """Pin the upstream contracts: indicators returns ``entries`` (not ``items``)
    and /v1/outcomes/reconciled returns ``outcome_reconciliation``. A regression to
    the wrong keys silently renders fabricated zeros for real data."""

    async def fake_get(client, url, headers, params=None):
        if "observation-timeline" in url:
            return {"entries": [{"d": 1}, {"d": 2}, {"d": 3}], "latest_observation_refs": {"a": 1}}
        if "signal-anomalies" in url:
            return {"anomalies": [{"status": "open"}, {"status": "resolved"}]}
        if url.endswith("/v1/decisions"):
            return {"decisions": [{"id": "d1"}], "count": 1}
        if "outcomes/reconciled" in url:
            return {"outcome_reconciliation": {"sample_count": 0, "status": "stub"}}
        raise AssertionError(f"unexpected upstream {url}")

    monkeypatch.setattr(mod, "_get", fake_get)
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "overview,timeline,outcomes,compare"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 200
    body = response.json()
    overview = body["sections"]["overview"]
    assert overview["observation_count"] == 3  # from ``entries`` — not a fabricated 0
    assert overview["open_anomaly_count"] == 1
    assert overview["decision_count"] == 1
    # No invented verified-outcome figure while the upstream is a stub: the key is
    # present (the UI contract) but null. An explicit "stub" status is not
    # availability — a non-empty dict of zeros used to read as available=True.
    assert overview["verified_outcome_count"] is None
    assert overview["outcome_reconciliation_status"] == "stub"
    assert overview["outcome_reconciliation_available"] is False
    assert overview["decision_scope"] == "field"
    assert body["sections"]["outcomes"] == {
        "outcome_reconciliation": {"sample_count": 0, "status": "stub"}
    }
    assert len(body["sections"]["compare"]["items"]) == 2
    assert body["partial"] is False


@pytest.mark.parametrize(
    ("silent", "unknown"),
    [
        ("observation-timeline", "observation_count"),
        ("signal-anomalies", "open_anomaly_count"),
        ("/v1/decisions", "decision_count"),
    ],
)
@pytest.mark.parametrize("answer", [None, {}, {"entries": None, "anomalies": None}])
def test_a_source_that_did_not_answer_has_no_count_of_zero(monkeypatch, silent, unknown, answer):
    """The field screen showed "0 open anomalies" while the anomaly service was down."""

    async def fake_get(client, url, headers, params=None):
        if url.endswith(silent):
            if answer is None:
                raise RuntimeError("upstream_503")
            return answer
        return {"entries": [], "anomalies": [], "decisions": []}

    monkeypatch.setattr(mod, "_get", fake_get)
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "overview"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 200, response.text
    overview = response.json()["sections"]["overview"]
    counts = ("observation_count", "open_anomaly_count", "decision_count")
    assert {name: overview[name] for name in counts} == {
        name: None if name == unknown else 0 for name in counts
    }
    assert response.json()["partial"] is (answer is None)


def test_malformed_identifiers_rejected():
    # season_id with URL metacharacters must fail the identifier regex (400),
    # never reach an upstream URL.
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1?x=1#frag"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_season_id"
    # and a whitespace-bearing field segment likewise
    response = client.get(
        "/v1/fields/fld a/remote-sensing-workspace",
        params={"season_id": "s1"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 400


@pytest.mark.parametrize("status", [401, 403, 503])
def test_identity_failure_blocks_before_domain_calls(platform_identity, status):
    platform_identity["status"] = status
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "decisions"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == status
    assert len(platform_identity["requests"]) == 1


@pytest.mark.parametrize(
    "user",
    [
        {"tenant_id": "different-tenant", "permissions": ["recommendation:view"]},
        {"tenant_id": "t", "permissions": []},
    ],
)
def test_tenant_spoof_and_unprivileged_role_are_rejected(platform_identity, user):
    platform_identity["body"] = {"user": user}
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "decisions"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 403
    assert len(platform_identity["requests"]) == 1


def test_verified_tenant_and_service_credential_only_on_decision_calls(platform_identity):
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "decisions,outcomes,anomalies"},
        headers={"Authorization": "Bearer user-jwt", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 200
    assert response.json()["partial"] is True  # domain transport is deliberately unavailable
    requests = platform_identity["requests"]
    assert len(requests) == 4
    assert requests[0].headers["Authorization"] == "Bearer user-jwt"
    assert "X-Tenant-Id" not in requests[0].headers
    for request in requests[1:]:
        expected = (
            "Bearer decision-only-secret"
            if request.url.host == "sahool-decision-service"
            else "Bearer user-jwt"
        )
        assert request.headers["Authorization"] == expected
        assert request.headers["X-Tenant-Id"] == "t"


def test_missing_production_service_token_never_uses_user_token(platform_identity, monkeypatch):
    monkeypatch.setenv("SAHOOL_ENV", "production")
    monkeypatch.delenv("DECISION_SERVICE_TOKEN")
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "decisions"},
        headers={"Authorization": "Bearer user-jwt", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 503
    assert len(platform_identity["requests"]) == 1
    assert response.json()["detail"] == "decision_service_auth_unavailable"


def _overview_with_outcomes(monkeypatch, outcomes):
    async def fake_get(client, url, headers, params=None):
        if "observation-timeline" in url:
            return {"entries": []}
        if "signal-anomalies" in url:
            return {"anomalies": []}
        if url.endswith("/v1/decisions"):
            return {"decisions": [{"id": "d1"}, {"id": "d2"}], "count": 2}
        if "outcomes/reconciled" in url:
            return outcomes
        raise AssertionError(f"unexpected upstream {url}")

    monkeypatch.setattr(mod, "_get", fake_get)
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "overview"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 200
    return response.json()["sections"]["overview"]


def test_overview_verified_outcome_count_from_explicit_upstream_count(monkeypatch):
    ov = _overview_with_outcomes(
        monkeypatch,
        {"outcome_reconciliation": {"source": "store", "verified_outcome_count": 4}},
    )
    assert ov["verified_outcome_count"] == 4
    assert ov["outcome_reconciliation_available"] is True
    assert ov["outcome_reconciliation_status"] == "store"
    assert ov["decision_count"] == 2
    assert ov["decision_scope"] == "field"


def test_overview_verified_outcome_count_from_list(monkeypatch):
    ov = _overview_with_outcomes(
        monkeypatch,
        {
            "outcome_reconciliation": {"source": "store"},
            "verified_outcomes": [{"id": 1}, {"id": 2}],
        },
    )
    assert ov["verified_outcome_count"] == 2


def test_overview_real_upstream_store_summary_without_verified_count_is_null(monkeypatch):
    # decision-service store summary: counts exist but none is labelled "verified"
    ov = _overview_with_outcomes(
        monkeypatch,
        {
            "outcome_reconciliation": {
                "enabled": True,
                "sample_count": 5,
                "evaluated_count": 3,
                "source": "store",
            }
        },
    )
    assert ov["verified_outcome_count"] is None
    assert ov["outcome_reconciliation_available"] is True


def test_overview_unavailable_source_and_unlabelled_payload(monkeypatch):
    ov = _overview_with_outcomes(
        monkeypatch,
        {"outcome_reconciliation": {"enabled": True, "sample_count": 0, "source": "unavailable"}},
    )
    assert ov["outcome_reconciliation_available"] is False
    assert ov["verified_outcome_count"] is None
    ov = _overview_with_outcomes(monkeypatch, {"outcome_reconciliation": {"sample_count": 0}})
    assert ov["outcome_reconciliation_available"] is None
    assert ov["outcome_reconciliation_status"] is None


def test_overview_rejects_bool_or_negative_verified_count(monkeypatch):
    for bad in (True, -1, "3"):
        ov = _overview_with_outcomes(
            monkeypatch,
            {"outcome_reconciliation": {"source": "store", "verified_outcome_count": bad}},
        )
        assert ov["verified_outcome_count"] is None


# ── W1-20: the ground section reads the owner's anomaly scouting tasks ──────

_ASSERTION_KEY = "assertion-signing-key-at-least-32-chars"


def _ground(platform_identity, monkeypatch, *, body=None, cursor=None, status=200):
    monkeypatch.setattr(mod, "TASK_URL", "http://sahool-field-management:8000")
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "agent-token")
    monkeypatch.setenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", _ASSERTION_KEY)
    seen = []

    def handler(request):
        platform_identity["requests"].append(request)
        if request.url.path == "/api/v1/auth/me":
            return httpx.Response(200, json=platform_identity["body"])
        if request.url.path == "/internal/field-tasks/scouting":
            seen.append(request)
            return httpx.Response(
                status, json=body or {"items": [{"task_ref": "urn:sahool:task:t1"}]}
            )
        return httpx.Response(200, json={"anomalies": []})

    original = httpx._client.AsyncClient  # the autouse fixture already replaced httpx.AsyncClient
    monkeypatch.setattr(
        mod.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={
            "season_id": "s1",
            "include": "ground",
            **({"ground_cursor": cursor} if cursor else {}),
        },
        headers={"Authorization": "Bearer user-jwt", "X-Tenant-Id": "t"},
    )
    return response, seen


def test_ground_reads_the_owner_route_with_service_credentials(platform_identity, monkeypatch):
    from shared.security.service_tenant_assertion import verify_tenant_assertion

    response, seen = _ground(platform_identity, monkeypatch)
    assert response.status_code == 200, response.text
    assert response.json()["sections"]["ground"]["items"][0]["task_ref"] == "urn:sahool:task:t1"
    assert len(seen) == 1, "exactly one scouting-task read"
    request = seen[0]
    assert request.url.path == "/internal/field-tasks/scouting", request.url
    assert dict(request.url.params) == {"field_id": "fld_a", "season_id": "s1"}, request.url
    assert "Authorization" not in request.headers, "the user's bearer is not forwarded"
    assert request.headers["X-Agent-Token"] == "agent-token", request.headers
    assert request.headers["X-Service-Name"] == "remote-sensing-workspace-bff", request.headers
    assert request.headers["X-Tenant-Id"] == "t", "the platform-verified tenant"
    claims = verify_tenant_assertion(
        request.headers["X-Tenant-Assertion"],
        {"current": _ASSERTION_KEY},
        "remote-sensing-workspace-bff",
        "t",
        expected_method="GET",
        expected_path="/internal/field-tasks/scouting",
        expected_request_id=request.headers["X-Request-Id"],
    )
    assert claims.tenant_id == "t", claims


def test_ground_without_service_credentials_is_honest_not_a_user_token_call(
    platform_identity, monkeypatch
):
    monkeypatch.setattr(mod, "TASK_URL", "http://sahool-field-management:8000")
    monkeypatch.delenv("SAHOOL_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", raising=False)
    response = client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "ground"},
        headers={"Authorization": "Bearer user-jwt", "X-Tenant-Id": "t"},
    )
    assert response.status_code == 200, response.text
    ground = response.json()["sections"]["ground"]
    assert ground["configured"] is False, ground
    assert ground["reason"] == "task_service_auth_not_configured", ground
    paths = [r.url.path for r in platform_identity["requests"]]
    assert "/internal/field-tasks/scouting" not in paths, (
        f"no task read without credentials: {paths}"
    )


def test_ground_forwards_continuation_to_owner(platform_identity, monkeypatch):
    cursor = "2026-11-26T12:23:45.123456+03:00|43f3147f-a489-407b-a4cb-a45eab2f050e"
    response, seen = _ground(
        platform_identity, monkeypatch, cursor=cursor, body={"items": [], "next_cursor": "next"}
    )
    assert response.status_code == 200
    assert seen[0].url.params["cursor"] == cursor
    assert response.json()["sections"]["ground"]["next_cursor"] == "next"


def test_ground_preserves_the_owner_rejection_of_a_page_request(platform_identity, monkeypatch):
    response, seen = _ground(platform_identity, monkeypatch, cursor="bad", status=400)
    assert len(seen) == 1
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_ground_page_request"


# ── farm scope (ADR-0053): the platform says whether this user may see the field ─────────────
FIELD = "/api/v1/fields/fld_a"


@pytest.fixture
def scoped(platform_identity, monkeypatch):
    """The platform limits this user to their farms; ``answer`` is what it says of the field."""
    platform_identity["body"]["user"]["farm_scope_enforced"] = True
    state = {"answer": httpx.Response(200, json={"field_id": "fld_a"}), "paths": []}

    def handler(request):
        state["paths"].append(request.url.path)
        if request.url.path == "/api/v1/auth/me":
            return httpx.Response(200, json=platform_identity["body"])
        if request.url.path == FIELD:
            assert request.headers["Authorization"] == "Bearer x"
            if isinstance(state["answer"], Exception):
                raise state["answer"]
            return state["answer"]
        return httpx.Response(200, json={"decisions": [{"decision_id": "d"}], "count": 1})

    monkeypatch.setattr(
        mod.httpx,
        "AsyncClient",
        lambda **kw: ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )
    return state


def _ask():
    return client.get(
        "/v1/fields/fld_a/remote-sensing-workspace",
        params={"season_id": "s1", "include": "decisions"},
        headers={"Authorization": "Bearer x", "X-Tenant-Id": "t"},
    )


def test_a_field_the_platform_shows_is_answered(scoped):
    response = _ask()
    assert response.status_code == 200
    assert response.json()["sections"]["decisions"]["count"] == 1
    assert scoped["paths"] == ["/api/v1/auth/me", FIELD, "/v1/decisions"]


@pytest.mark.parametrize(
    "answer, status, detail",
    [
        (httpx.Response(404, json={"detail": "x"}), 404, "workspace_field_not_found"),
        (httpx.Response(401, json={}), 401, "workspace_access_denied"),
        (httpx.Response(403, json={}), 403, "workspace_access_denied"),
        (httpx.Response(500, json={"field_id": "fld_a"}), 503, "workspace_field_scope_unavailable"),
        (httpx.Response(503, json={}), 503, "workspace_field_scope_unavailable"),
        (httpx.Response(302, headers={"Location": "/"}), 503, "workspace_field_scope_unavailable"),
        (httpx.Response(200, text="not json"), 503, "workspace_field_scope_unavailable"),
        (httpx.Response(200, json=[]), 503, "workspace_field_scope_unavailable"),
        (httpx.Response(200, json={}), 503, "workspace_field_scope_unavailable"),
        (
            httpx.Response(200, json={"field_id": "fld_b"}),
            503,
            "workspace_field_scope_unavailable",
        ),
        (httpx.ReadTimeout("slow"), 503, "workspace_field_scope_unavailable"),
        (httpx.ConnectError("down"), 503, "workspace_field_scope_unavailable"),
    ],
)
def test_no_other_service_is_asked_unless_the_platform_shows_the_field(
    scoped, answer, status, detail
):
    scoped["answer"] = answer
    response = _ask()
    assert (response.status_code, response.json()) == (status, {"detail": detail})
    assert scoped["paths"] == ["/api/v1/auth/me", FIELD]


@pytest.mark.parametrize("said", [None, False], ids=["absent", "false"])
def test_without_farm_scope_the_field_is_not_asked(scoped, platform_identity, said):
    user = platform_identity["body"]["user"]
    del user["farm_scope_enforced"]
    if said is not None:
        user["farm_scope_enforced"] = said
    assert _ask().status_code == 200
    assert scoped["paths"] == ["/api/v1/auth/me", "/v1/decisions"]
