"""The Advisor reports the RAG owner's readiness evidence without exposing raw diagnostics."""

import json

import httpx
import pytest

from services.ai_agronomist import main

pytestmark = pytest.mark.unit

_IDENTITY = {
    "basis": "profile_bound",
    "retrieval_profile": "nomic-ar-seed-v1",
    "reindex_revision": "fixture-revision",
    "embedding_model_digest": "a" * 64,
}
_PROOF = {
    "status": "ready",
    "embedding_contract_parity": True,
    "collection_vector_schema_parity": True,
    "sparse_index_hydrated": True,
    "sparse_index_count": 1,
    "canonical_payload_parity": False,
    "embedding_space_identity": _IDENTITY,
}
_PRIVATE = "synthetic-private-diagnostic"


async def _readiness(monkeypatch, rag, *, kg_status=200):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(main, "RAG_BASE_URL", "http://rag")
    monkeypatch.setattr(main, "KNOWLEDGE_GRAPH_URL", "http://kg")
    monkeypatch.setattr(main, "GUARDRAILS_URL", "http://guardrails")

    def owner_response(request):
        assert request.url.path == "/readyz"
        if request.url.host == "rag":
            return rag
        return httpx.Response(
            kg_status if request.url.host == "kg" else 200,
            json={"status": "ready", "detail": _PRIVATE},
        )

    owner_transport = httpx.MockTransport(owner_response)
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda: real_client(transport=owner_transport))
    transport = httpx.ASGITransport(app=main.app)
    async with real_client(transport=transport, base_url="http://advisor") as client:
        return await client.get("/readyz")


async def test_readyz_reports_only_safe_owner_measurements(monkeypatch):
    age = {"age_seconds": 2.5, "refresh_interval_seconds": 30}
    owner_body = {
        **_PROOF,
        "profile_index_revalidation": {**age, "debug": _PRIVATE},
        "embedding_space_identity": {**_IDENTITY, "raw_manifest": _PRIVATE},
        "qdrant_url": f"http://user:{_PRIVATE}@qdrant",
        "detail": _PRIVATE,
    }
    startup = {"status": "disabled"}
    monkeypatch.setattr(main.app.state, "generation_startup", startup, raising=False)

    response = await _readiness(monkeypatch, httpx.Response(200, json=owner_body))

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "service": "ai-agronomist",
        "dependencies": {"rag": True, "knowledge_graph": True, "guardrails": True},
        "generation_startup": startup,
        "details": {
            "rag": {
                "status": "ready",
                "embedding_space_identity": _IDENTITY,
                "profile_index_revalidation": age,
                "reason": None,
            },
            "knowledge_graph": {"status": "ready"},
            "guardrails": {"status": "ready"},
        },
    }
    assert _PRIVATE not in response.text


@pytest.mark.parametrize(
    ("index", "reason", "measured"),
    [
        ({"age_seconds": 30, "refresh_interval_seconds": 30}, "profile_revalidation_stale", True),
        (None, "profile_revalidation_unverified", False),
        (
            {"age_seconds": -1, "refresh_interval_seconds": 30},
            "profile_revalidation_unverified",
            False,
        ),
        (
            {"age_seconds": float("nan"), "refresh_interval_seconds": 30},
            "profile_revalidation_unverified",
            False,
        ),
        (
            {"age_seconds": 1, "refresh_interval_seconds": True},
            "profile_revalidation_unverified",
            False,
        ),
        (
            {"age_seconds": 1, "refresh_interval_seconds": 0},
            "profile_revalidation_unverified",
            False,
        ),
    ],
)
async def test_readyz_retains_http_status_with_stale_or_unverified_measurement(
    monkeypatch, index, reason, measured
):
    reply = httpx.Response(200, content=json.dumps({**_PROOF, "profile_index_revalidation": index}))

    response = await _readiness(monkeypatch, reply)

    assert response.status_code == 200
    rag = response.json()["details"]["rag"]
    assert rag["reason"] == reason
    assert ("profile_index_revalidation" in rag) is measured
    if measured:
        assert rag["profile_index_revalidation"] == index


@pytest.mark.parametrize("parity", [False, True])
async def test_unready_dependency_details_are_sanitized(monkeypatch, parity):
    reply = httpx.Response(
        200,
        json={
            **_PROOF,
            "embedding_contract_parity": parity,
            "embedding_space_identity": {
                "basis": "dimension_only",
                "reindex_revision": f"http://qdrant/{_PRIVATE}",
                "embedding_model_digest": _PRIVATE,
            },
            "detail": _PRIVATE,
        },
    )

    response = await _readiness(monkeypatch, reply, kg_status=503)

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["status"] == "not_ready"
    assert detail["dependencies"] == {"rag": parity, "knowledge_graph": False, "guardrails": True}
    assert detail["details"]["rag"] == {
        "status": "ready" if parity else "not_ready",
        "embedding_space_identity": {"basis": "dimension_only"},
        "reason": "operational_proof_missing",
    }
    assert detail["details"]["knowledge_graph"] == {"status": "unavailable"}
    assert _PRIVATE not in response.text


@pytest.mark.parametrize("status", [200, 503])
async def test_missing_owner_readiness_does_not_publish_its_failure_text(monkeypatch, status):
    reply = httpx.Response(status, json={"detail": _PRIVATE})

    response = await _readiness(monkeypatch, reply)

    assert response.status_code == 503
    assert response.json()["detail"]["details"]["rag"]["reason"] == "owner_unavailable"
    assert _PRIVATE not in response.text
