"""Contract checks for the canonical soil HTTP client, using HTTPX's mock transport."""

from __future__ import annotations

import httpx
import pytest
from api.canonical_soil_state import resolve_canonical_soil_state

pytestmark = pytest.mark.unit
_URL = "http://sahool-soil-service:8000/v1/fields/f1/soil/profile"


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-token")
    monkeypatch.delenv("INTERNAL_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("SOIL_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("SOIL_SERVICE_URL", raising=False)


@pytest.fixture
def respond(monkeypatch):
    original = httpx.AsyncClient
    calls = []

    def configure(response):
        def handler(request):
            calls.append(request)
            assert request.url == httpx.URL(_URL)
            assert request.headers["X-Tenant-Id"] == "t1"
            assert request.headers["X-Agent-Token"] == "test-token"
            if isinstance(response, Exception):
                raise response
            return response

        def client(**kwargs):
            return original(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client)
        return calls

    return configure


def profile(**changes):
    return {
        "contract_version": "soil-profile.v1",
        "profile_id": "sp_1",
        "profile_hash": "a" * 64,
        "field_id": "f1",
        "tenant_id": "t1",
        "effective_at": "2026-07-01T00:00:00Z",
        "data_available_at": "2026-07-01T01:00:00Z",
        "status": "field_guided",
        "evidence_level": "lab_verified",
        "completeness_score": 0.8,
        "selection_policy_version": "soil-selection.v1",
        "quality_gate": {"passed": True, "executable": True, "reasons": []},
        "layers": [
            {
                "depth_from_cm": 0,
                "depth_to_cm": 30,
                "properties": {
                    "ec": {
                        "value": 2.4,
                        "unit": "dS/m",
                        "evidence_class": "measured",
                        "selected_source": "laboratory",
                        "confidence": 0.9,
                    },
                },
            }
        ],
        **changes,
    }


@pytest.mark.asyncio
async def test_success_normalizes_contract_version_into_schema_version(respond):
    respond(httpx.Response(200, json=profile()))
    result = await resolve_canonical_soil_state(tenant_id="t1", field_id="f1")
    assert result["schema_version"] == "soil-profile.v1"
    assert result["contract_version"] == "soil-profile.v1"
    assert result["field_id"] == "f1"
    assert result["quality_status"] == "verified"


@pytest.mark.asyncio
async def test_existing_schema_version_key_is_left_untouched(respond):
    respond(httpx.Response(200, json=profile(schema_version="canonical_soil_state.v1")))
    result = await resolve_canonical_soil_state(tenant_id="t1", field_id="f1")
    assert result["schema_version"] == "canonical_soil_state.v1"


@pytest.mark.asyncio
async def test_missing_token_returns_none_without_network_call(monkeypatch, respond):
    monkeypatch.delenv("SAHOOL_AGENT_TOKEN", raising=False)
    calls = respond(httpx.Response(200, json={}))
    assert await resolve_canonical_soil_state(tenant_id="t1", field_id="f1") is None
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404),
        httpx.Response(500),
        httpx.ConnectError("refused"),
        httpx.Response(200, json=[1, 2, 3]),
        httpx.Response(200, json={"field_id": "f1"}),
        httpx.Response(200, content=b"not json"),
    ],
)
async def test_absence_or_failure_never_synthesizes(respond, response):
    respond(response)
    assert await resolve_canonical_soil_state(tenant_id="t1", field_id="f1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,value",
    [
        ("tenant_id", "t2"),
        ("tenant_id", None),
        ("field_id", "f2"),
        ("field_id", None),
    ],
)
async def test_rejects_profile_without_exact_request_scope(respond, key, value):
    respond(httpx.Response(200, json=profile(**{key: value})))
    assert await resolve_canonical_soil_state(tenant_id="t1", field_id="f1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gate",
    [
        None,
        {"passed": "true", "executable": True, "reasons": []},
        {"passed": True, "executable": True, "reasons": 42},
        {"passed": True, "executable": True, "reasons": ["valid", 42]},
        {"passed": False, "executable": True, "reasons": []},
    ],
)
async def test_malformed_quality_gate_is_not_a_usable_profile(respond, gate):
    respond(httpx.Response(200, json=profile(quality_gate=gate)))
    assert await resolve_canonical_soil_state(tenant_id="t1", field_id="f1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("passed", [False, True])
async def test_owner_gate_cannot_be_overridden_by_optimistic_declaration(respond, passed):
    payload = profile(
        quality_gate={"passed": passed, "executable": False, "reasons": ["limited"]},
        quality_status="verified",
        operational_eligible=True,
    )
    respond(httpx.Response(200, json=payload))
    result = await resolve_canonical_soil_state(tenant_id="t1", field_id="f1")
    assert result["quality_status"] == "degraded"
    assert result["operational_eligible"] is False
    assert result["limitations"] == ["limited"]
    assert result["quality_gate"] == payload["quality_gate"]


@pytest.mark.asyncio
async def test_existing_limitations_do_not_hide_owner_gate_reasons(respond):
    respond(
        httpx.Response(
            200,
            json=profile(
                quality_gate={"passed": True, "executable": True, "reasons": ["owner caution"]},
                limitations=["existing caution"],
            ),
        )
    )
    result = await resolve_canonical_soil_state(tenant_id="t1", field_id="f1")
    assert result["limitations"] == ["existing caution", "owner caution"]


@pytest.mark.asyncio
async def test_explicit_invalid_status_is_not_promoted_to_degraded(respond):
    respond(
        httpx.Response(
            200,
            json=profile(
                quality_gate={"passed": False, "executable": False, "reasons": ["invalid"]},
                quality_status="invalid",
            ),
        )
    )
    result = await resolve_canonical_soil_state(tenant_id="t1", field_id="f1")
    assert result["quality_status"] == "invalid"
    assert result["operational_eligible"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"profile_id": ""},
        {"profile_hash": "unverifiable"},
        {"layers": []},
        {"data_available_at": "2026-06-30T00:00:00Z"},
        {"contract_version": "soil-profile.unknown"},
    ],
)
async def test_invalid_shared_snapshot_never_becomes_owner_evidence(respond, changes):
    respond(httpx.Response(200, json=profile(**changes)))
    assert await resolve_canonical_soil_state(tenant_id="t1", field_id="f1") is None
