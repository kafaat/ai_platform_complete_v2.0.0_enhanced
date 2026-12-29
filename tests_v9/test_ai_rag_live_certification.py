from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "scripts/ci/ai_rag_live_certification.py"
_DIGEST = "0a109f422b47e3a30ba2b10eca18548e944e8a23073ee3f3e947efcf3c45e59f"


def mod():
    spec = importlib.util.spec_from_file_location("ai_rag_live_cert", P)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _ok_qdrant(dimension=768):
    return {
        "result": {
            "config": {"params": {"vectors": {"size": dimension, "distance": "Cosine"}}},
            "points_count": 10,
        }
    }


def _ok_rag_ready():
    return {
        "status": "ready",
        "collection": "sahool_rag_reindex_fixture",
        "embedding_provider": "ollama",
        "embedding_model": "nomic-embed-text",
        "embedding_contract_parity": True,
        "collection_vector_schema_parity": True,
        "sparse_index_hydrated": True,
        "sparse_index_count": 10,
        "vector_size": 768,
        "embedding_space_identity": {
            "basis": "profile_bound",
            "retrieval_profile": "nomic-ar-seed-v1",
            "reindex_revision": "fixture-revision",
            "embedding_model_digest": _DIGEST,
        },
        "profile_index_revalidation": {"age_seconds": 2, "refresh_interval_seconds": 30},
    }


def _ok_advisor():
    return {
        "service": "ai-agronomist",
        "status": "ready",
        "dependencies": {"rag": True, "knowledge_graph": True, "guardrails": True},
        "details": {
            "rag": {
                "status": "ready",
                "reason": None,
                "embedding_space_identity": _ok_rag_ready()["embedding_space_identity"],
            }
        },
    }


def _hit(tenant, field=None):
    return {
        "chunk_id": "ref:1",
        "tenant_id": tenant,
        "field_id": field,
        "role": "hit",
        "source_revision": "unit-rev",
        "source_uri": "https://example.invalid/test",
        "content_digest": hashlib.sha256("مرجع القمح".encode()).hexdigest(),
        "retrieval": {
            "dense_score": 0.8,
            "bm25_score": 0.5,
            "fused_score": 1 / 61,
            "rerank_score": 0.016393,
            "dense_rank": 1,
            "bm25_rank": 1,
            "fusion_method": "weighted_rrf",
            "fusion_version": "weighted_rrf_v1",
        },
    }


def _ollama_tags(digest=_DIGEST):
    return {"models": [{"name": "nomic-embed-text:latest", "digest": digest}]}


@pytest.mark.parametrize(
    ("dimensions", "readiness_override", "live_digest", "expected"),
    [
        (768, {}, _DIGEST, "PASS"),
        (3, {"vector_size": 3}, _DIGEST, "FAIL"),
        (8, {"collection": "another_collection", "vector_size": 768}, _DIGEST, "FAIL"),
        (768, {"collection": "another_collection"}, _DIGEST, "FAIL"),
        (768, {"embedding_model": "different-model"}, _DIGEST, "FAIL"),
        (768, {}, "b" * 64, "FAIL"),
        (768, {"embedding_space_identity": {"basis": "dimension_only"}}, _DIGEST, "FAIL"),
        (
            768,
            {"profile_index_revalidation": {"age_seconds": 30, "refresh_interval_seconds": 30}},
            _DIGEST,
            "FAIL",
        ),
    ],
)
def test_live_certification_binds_the_read_only_chain(
    monkeypatch, dimensions, readiness_override, live_digest, expected
):
    m = mod()

    def req(method, url, payload=None, headers=None, timeout_s=20.0):
        if url in {"http://ai/readyz", "a/readyz"}:
            return m.HTTPResult(200, _ok_advisor(), "")
        if url.endswith("/api/version"):
            return m.HTTPResult(200, {"version": "0.32.5"}, "")
        if url.endswith("/api/tags"):
            return m.HTTPResult(200, _ollama_tags(live_digest), "")
        if url.endswith("/v1/models"):
            return m.HTTPResult(
                200, {"data": [{"id": "llama3.2:3b"}, {"id": "nomic-embed-text"}]}, ""
            )
        if url.endswith("/api/embeddings"):
            return m.HTTPResult(200, {"embedding": [0.1] * dimensions}, "")
        if url.endswith("/v1/chat/completions"):
            return m.HTTPResult(200, {"choices": [{"message": {"content": "SAHOOL_OK"}}]}, "")
        if "/collections/" in url:
            key = (headers or {}).get("api-key")
            if key == "secret":
                return m.HTTPResult(200, _ok_qdrant(dimensions), "")
            return m.HTTPResult(401, {"status": "unauthorized"}, "")
        if url.endswith("/readyz") and "rag" in url:
            return m.HTTPResult(
                200,
                {**_ok_rag_ready(), **readiness_override},
                "",
            )
        if url.endswith("/v1/search"):
            if payload["tenant_id"].endswith("-other") or payload["tenant_id"] == "__global__":
                return m.HTTPResult(403, {"detail": "blocked"}, "")
            return m.HTTPResult(
                200,
                {"annotations": [_hit("tenant-a")]},
                "",
            )
        if url.endswith("/healthz/ai-provider"):
            return m.HTTPResult(
                200,
                {
                    "generation_enabled": False,
                    "provider": "local",
                    "provider_class": "local",
                    "available": True,
                    "model": "llama3.2:3b",
                    "wire_format": "openai_chat",
                },
                "",
            )
        raise AssertionError((method, url, payload, headers))

    monkeypatch.setattr(m, "_request", req)
    result = m.certify(
        tenant_id="tenant-a",
        field_id=None,
        crop=None,
        ollama_url="http://ollama",
        qdrant_url="http://qdrant",
        rag_url="http://rag",
        ai_url="http://ai",
        collection="sahool_rag_reindex_fixture",
        qdrant_api_key="secret",
        expected_ollama_version="0.32.5",
        chat_model="llama3.2:3b",
        embed_model="nomic-embed-text",
        hybrid_query="القمح GDD",
        require_generation=False,
        timeout_s=1,
    )
    assert result["status"] == expected
    assert result["read_only"] is True
    assert result["audit_write_requested"] is False
    assert result["audit_write_scope"] is None
    assert result["authority_promotion"] is False
    assert next(c for c in result["checks"] if c["name"] == "rag_ready")["status"] == expected
    if expected == "PASS":
        hit = next(c for c in result["checks"] if c["name"] == "rag_hybrid_query")
        assert hit["evidence"]["annotations_sha256"] == m.advisory_digest([_hit("tenant-a")])


def test_generation_requirement_is_evidence_required_not_fake_pass(monkeypatch):
    m = mod()

    def req(method, url, payload=None, headers=None, timeout_s=20.0):
        if url in {"http://ai/readyz", "a/readyz"}:
            return m.HTTPResult(200, _ok_advisor(), "")
        if url.endswith("/api/version"):
            return m.HTTPResult(200, {"version": "0.32.5"}, "")
        if url.endswith("/api/tags"):
            return m.HTTPResult(200, _ollama_tags(), "")
        if url.endswith("/v1/models"):
            return m.HTTPResult(
                200, {"data": [{"id": "llama3.2:3b"}, {"id": "nomic-embed-text"}]}, ""
            )
        if url.endswith("/api/embeddings"):
            return m.HTTPResult(200, {"embedding": [0.1] * 768}, "")
        if url.endswith("/v1/chat/completions"):
            return m.HTTPResult(200, {"choices": [{"message": {"content": "ok"}}]}, "")
        if "/collections/" in url:
            return (
                m.HTTPResult(200, _ok_qdrant(), "")
                if (headers or {}).get("api-key") == "secret"
                else m.HTTPResult(403, {}, "")
            )
        if url.endswith("/readyz"):
            return m.HTTPResult(
                200,
                _ok_rag_ready(),
                "",
            )
        if url.endswith("/v1/search"):
            if payload["tenant_id"] != "t":
                return m.HTTPResult(403, {}, "")
            return m.HTTPResult(
                200,
                {"annotations": [_hit("t")]},
                "",
            )
        if url.endswith("/healthz/ai-provider"):
            return m.HTTPResult(
                200,
                {
                    "generation_enabled": False,
                    "provider": "local",
                    "provider_class": "local",
                    "available": True,
                    "model": "llama3.2:3b",
                    "wire_format": "openai_chat",
                },
                "",
            )
        raise AssertionError(url)

    monkeypatch.setattr(m, "_request", req)
    result = m.certify(
        tenant_id="t",
        field_id=None,
        crop=None,
        ollama_url="o",
        qdrant_url="q",
        rag_url="r",
        ai_url="a",
        collection="sahool_rag_reindex_fixture",
        qdrant_api_key="secret",
        expected_ollama_version="0.32.5",
        chat_model="llama3.2:3b",
        embed_model="nomic-embed-text",
        hybrid_query="q",
        require_generation=True,
        timeout_s=1,
    )
    assert result["status"] == "EVIDENCE_REQUIRED"
    assert result["read_only"] is True
    assert result["audit_write_requested"] is False
    assert any(
        c["name"] == "grounded_generation" and c["status"] == "EVIDENCE_REQUIRED"
        for c in result["checks"]
    )


def test_certification_fails_if_hybrid_is_dense_only(monkeypatch):
    m = mod()

    # Reuse a compact fake and intentionally report bm25=0 for the real query.
    def req(method, url, payload=None, headers=None, timeout_s=20.0):
        if url in {"http://ai/readyz", "a/readyz"}:
            return m.HTTPResult(200, _ok_advisor(), "")
        if url.endswith("/api/version"):
            return m.HTTPResult(200, {"version": "0.32.5"}, "")
        if url.endswith("/api/tags"):
            return m.HTTPResult(200, _ollama_tags(), "")
        if url.endswith("/v1/models"):
            return m.HTTPResult(
                200, {"data": [{"id": "llama3.2:3b"}, {"id": "nomic-embed-text"}]}, ""
            )
        if url.endswith("/api/embeddings"):
            return m.HTTPResult(200, {"embedding": [0.1] * 768}, "")
        if url.endswith("/v1/chat/completions"):
            return m.HTTPResult(200, {"choices": [{"message": {"content": "ok"}}]}, "")
        if "/collections/" in url:
            return (
                m.HTTPResult(200, _ok_qdrant(), "")
                if (headers or {}).get("api-key") == "secret"
                else m.HTTPResult(401, {}, "")
            )
        if url.endswith("/readyz"):
            return m.HTTPResult(
                200,
                _ok_rag_ready(),
                "",
            )
        if url.endswith("/v1/search"):
            if payload["tenant_id"] != "t":
                return m.HTTPResult(403, {}, "")
            return m.HTTPResult(
                200,
                {
                    "annotations": [
                        {**_hit("t"), "retrieval": {**_hit("t")["retrieval"], "bm25_score": 0.0}}
                    ]
                },
                "",
            )
        if url.endswith("/healthz/ai-provider"):
            return m.HTTPResult(
                200,
                {
                    "generation_enabled": False,
                    "provider": "local",
                    "provider_class": "local",
                    "available": True,
                    "model": "llama3.2:3b",
                    "wire_format": "openai_chat",
                },
                "",
            )
        raise AssertionError(url)

    monkeypatch.setattr(m, "_request", req)
    result = m.certify(
        tenant_id="t",
        field_id=None,
        crop=None,
        ollama_url="o",
        qdrant_url="q",
        rag_url="r",
        ai_url="a",
        collection="sahool_rag_reindex_fixture",
        qdrant_api_key="secret",
        expected_ollama_version="0.32.5",
        chat_model="llama3.2:3b",
        embed_model="nomic-embed-text",
        hybrid_query="q",
        require_generation=False,
        timeout_s=1,
    )
    assert result["status"] == "FAIL"
    assert any(c["name"] == "rag_hybrid_query" and c["status"] == "FAIL" for c in result["checks"])


@pytest.fixture
def published_facts(monkeypatch):
    """Exercise the real advisor publication boundary, with no provider or DB I/O."""
    from unittest.mock import AsyncMock

    import httpx

    from services.ai_agronomist import ai_evidence_runtime as runtime
    from services.ai_agronomist.ai_generation import GenResult
    from services.ai_agronomist.main import AdvisorQuery
    from shared.ai.structured_advisory import digest, preview_advisory
    from tests_v9.test_b6m4_structured_advisory import FIELD, TENANT, document, state

    canonical = state()
    canonical["ai_context_pack"] = {
        "tenant_id": TENANT,
        "field_id": FIELD,
        "readiness": {"complete": True, "warnings": []},
    }
    model_text = json.dumps(document(canonical))
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=canonical))
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: True)
    monkeypatch.setattr(runtime.ai_generation, "resolve_generation", lambda _: None)
    monkeypatch.setattr(
        runtime.policy_envelope, "gate_generation", lambda *a, **k: {"decision": "allowed"}
    )
    monkeypatch.setattr(
        runtime.ai_generation,
        "generate",
        AsyncMock(return_value=GenResult(text=model_text, model="llama3.2:3b", provider="local")),
    )
    # Grounding needs an approved excerpt; the shipped manifest approves none.
    from shared.ai.reference_approvals import content_digest
    from tests_v9.test_reference_approval_manifest import admit_fixture_excerpts

    excerpt = {
        **_hit(TENANT, FIELD),
        "source_revision": "unit-rev",
        "text": "مرجع القمح",
        "source_uri": "https://example.invalid/test",
        "content_digest": content_digest("مرجع القمح"),
    }
    admit_fixture_excerpts(monkeypatch, excerpt)
    client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"annotations": [excerpt], "edges": []})
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))

    async def record(**kwargs):
        validation = await preview_advisory(
            kwargs["model_output"],
            tenant_id=kwargs["tenant_id"],
            field_id=kwargs["field_id"],
            state=canonical,
            candidates=[],
        )
        return {
            "persisted": True,
            "status": "recorded",
            "receipt_id": "beef5325-5f2d-4632-8538-09214dd05db2",
            "advisory_validation": {
                "status": "verified",
                "model_output_digest": digest(kwargs["model_output"]),
                **validation,
            },
        }

    monkeypatch.setattr(runtime, "_record_ai_advice_event", record)
    return asyncio.run(
        runtime.build_evidence_response(
            AdvisorQuery(question="ما قياسات الحقل؟", field_id=FIELD),
            endpoint_mode="chat",
            x_tenant_id=TENANT,
            save_agent_tool_audit=lambda _: None,
            save_pending_approval=lambda _: None,
        )
    )


def _certify_generation(monkeypatch, response, *, intercept=None):
    m = mod()

    def req(method, url, payload=None, headers=None, timeout_s=20.0):
        if intercept is not None:
            answer = intercept(m, url, payload)
            if answer is not None:
                return answer
        if url == "http://ai/readyz":
            return m.HTTPResult(200, _ok_advisor(), "")
        bodies = {
            "/api/version": {"version": "0.32.5"},
            "/api/tags": _ollama_tags(),
            "/v1/models": {"data": [{"id": "llama3.2:3b"}, {"id": "nomic-embed-text"}]},
            "/api/embeddings": {"embedding": [0.1] * 768},
            "/v1/chat/completions": {"choices": [{"message": {"content": "ok"}}]},
            "/readyz": _ok_rag_ready(),
            "/healthz/ai-provider": {
                "generation_enabled": True,
                "provider": "local",
                "provider_class": "local",
                "available": True,
                "model": "llama3.2:3b",
                "wire_format": "openai_chat",
            },
        }
        if url.endswith("/v1/chat"):
            return m.HTTPResult(200, response, "")
        if "/collections/" in url:
            return (
                m.HTTPResult(200, _ok_qdrant(), "")
                if (headers or {}).get("api-key") == "secret"
                else m.HTTPResult(401, {}, "")
            )
        if url.endswith("/v1/search"):
            if payload["tenant_id"] != response["tenant_id"]:
                return m.HTTPResult(403, {}, "")
            return m.HTTPResult(
                200,
                {"annotations": [_hit(response["tenant_id"], response["field_id"])]},
                "",
            )
        for suffix, body in bodies.items():
            if url.endswith(suffix):
                return m.HTTPResult(200, body, "")
        raise AssertionError((method, url))

    monkeypatch.setattr(m, "_request", req)
    return m.certify(
        tenant_id=response["tenant_id"],
        field_id=response["field_id"],
        crop=None,
        ollama_url="http://ollama",
        qdrant_url="http://qdrant",
        rag_url="http://rag",
        ai_url="http://ai",
        collection="sahool_rag_reindex_fixture",
        qdrant_api_key="secret",
        expected_ollama_version="0.32.5",
        chat_model="llama3.2:3b",
        embed_model="nomic-embed-text",
        hybrid_query="القمح GDD",
        require_generation=True,
        timeout_s=1,
    )


def test_grounded_certification_accepts_the_actual_published_fact_contract(
    monkeypatch, published_facts
):
    result = _certify_generation(monkeypatch, published_facts)
    assert result["status"] == "PASS"
    assert result["read_only"] is False
    assert result["audit_write_requested"] is True
    assert result["audit_write_scope"] == "advisor_chat"
    check = next(c for c in result["checks"] if c["name"] == "grounded_generation")
    assert check["evidence"]["generation_surfaced"] is True
    assert check["evidence"]["generation_attempted_provider"] == "local"
    assert check["evidence"]["generation_attempted_model"] == "llama3.2:3b"


@pytest.mark.parametrize(
    "updates",
    [
        {
            "mode": "generated_grounded",
            "generation_status": "succeeded",
            "guardrail_result": {"status": "not_executed"},
        },
        {"mode": "evidence_only"},
        {"generation_status": "suppressed_unvalidated_output"},
        {"generation_status": "suppressed_ungrounded"},
        {"generation_status": "attempted_failed"},
        {"generation_status": "blocked_by_policy"},
        {"generation_status": "not_attempted"},
        {"generation_surfaced": False},
        {"generation_surfaced": "true"},
        {"generation_surfaced": None},
        {"generation_provider": None, "generation_model": None},
        {"generation_provider": "external"},
        {"generation_model": "another-model"},
        {"generation_attempted_provider": None},
        {"generation_attempted_model": "another-model"},
        {"annotations": {"rag": []}},
        {"annotations": {"rag": [{}]}},
        {"rag_available": False},
        {"evidence_ids": []},
        {"ai_context_pack_readiness": {"complete": False}},
        {"confidence": None},
        {"pending_approvals": [{"status": "pending"}]},
        {"guardrail_result": {"status": "not_executed"}},
        {"advisory_validation": {"status": "blocked"}},
        {"audit_event": {"persisted": False}},
    ],
)
def test_grounded_certification_rejects_attempts_fallbacks_and_invalid_receipts(
    monkeypatch, published_facts, updates
):
    response = copy.deepcopy(published_facts)
    response.update(updates)
    result = _certify_generation(monkeypatch, response)
    assert result["status"] == "FAIL"
    # Even a rejected answer follows a chat request that can have persisted an audit.
    assert result["read_only"] is False
    assert result["audit_write_requested"] is True
    assert any(
        c["name"] == "grounded_generation" and c["status"] == "FAIL" for c in result["checks"]
    )


@pytest.mark.parametrize("require_generation", [False, True])
def test_harness_failure_does_not_claim_a_possible_audit_write_was_read_only(
    monkeypatch, capsys, require_generation
):
    m = mod()

    def unavailable(**kwargs):
        raise TimeoutError("response unavailable; persistence cannot be inferred")

    monkeypatch.setattr(m, "certify", unavailable)
    args = ["--tenant-id", "tenant-a", "--field-id", "field-a"]
    if require_generation:
        args.append("--require-generation")
    assert m.main(args) == 4
    result = json.loads(capsys.readouterr().out)
    assert result["read_only"] is (not require_generation)
    assert result["audit_write_requested"] is (None if require_generation else False)
    assert result["audit_write_scope"] == ("advisor_chat" if require_generation else None)


def test_streamed_probe_can_start_from_container_workdir_depth():
    # The acceptance wrapper streams the script into python - in /app. / is
    # equally unable to provide two ancestor directories and always exists.
    result = subprocess.run(
        [sys.executable, "-", "--help"],
        cwd="/",
        input=P.read_text(encoding="utf-8"),
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--require-generation" in result.stdout


@pytest.mark.parametrize(
    ("method", "headers"),
    [
        ("GET", {"api-key": "fixture-vector-key"}),
        ("POST", {"X-Agent-Token": "fixture-service-token", "X-Tenant-Id": "fixture-tenant"}),
    ],
)
def test_internal_certification_headers_stay_with_the_original_request(
    monkeypatch, method, headers
):
    m = mod()

    def receive(original, *, timeout):
        assert original.get_method() == method
        redirect = urllib.request.HTTPRedirectHandler().redirect_request(
            original, None, 302, "Found", {}, "https://redirect.invalid/endpoint"
        )
        for name, value in headers.items():
            assert original.get_header(name.capitalize()) == value
            assert not redirect.has_header(name.capitalize())
        response = io.BytesIO(b"{}")
        response.status = 200
        return response

    monkeypatch.setattr(urllib.request, "urlopen", receive)
    payload = {"query": "fixture"} if method == "POST" else None
    result = m._request(
        method, "https://service.invalid/endpoint", headers=headers, payload=payload
    )
    assert result.status == 200 and result.body == {}


@pytest.mark.parametrize(
    "status,override",
    [(503, {}), (200, {"sparse_index_count": 0}), (200, {"embedding_contract_parity": False})],
)
def test_rag_failure_stops_before_any_other_probe(monkeypatch, published_facts, status, override):
    def intercept(m, url, payload):
        assert url == "http://rag/readyz"
        return m.HTTPResult(status, {**_ok_rag_ready(), **override}, "")

    result = _certify_generation(monkeypatch, published_facts, intercept=intercept)
    assert result["status"] == "FAIL"
    assert result["checks"][0]["name"] == "rag_ready"
    assert result["read_only"] and result["audit_write_requested"] is False


@pytest.mark.parametrize(
    "reason",
    [
        "unavailable",
        "replay",
        "stale",
        "wrong_profile",
        "tenant_guard",
        "wrong_field",
        "wrong_tenant",
        "rerank_missing",
        "rank_bool",
        "fused_wrong",
        "excessive_rank",
        "only_global",
        "malformed_neighbor",
    ],
)
def test_certification_wont_request_chat_after_failed_evidence(
    monkeypatch, published_facts, reason
):
    tenant, field = published_facts["tenant_id"], published_facts["field_id"]

    def intercept(m, url, payload):
        assert not url.endswith("/v1/chat")
        if url == "http://ai/readyz":
            doc = _ok_advisor()
            if reason == "replay":
                doc["dependencies"]["request_replay_aof"] = False
            if reason == "stale":
                doc["details"]["rag"]["reason"] = "profile_revalidation_stale"
            if reason == "wrong_profile":
                doc["details"]["rag"]["embedding_space_identity"]["reindex_revision"] = "old"
            return m.HTTPResult(503 if reason == "unavailable" else 200, doc, "")
        if url.endswith("/v1/search"):
            if payload["tenant_id"] != tenant:
                return m.HTTPResult(200 if reason == "tenant_guard" else 403, {}, "")
            assert payload.get("field_id") == field
            hit = _hit(tenant, field)
            if reason == "wrong_field":
                hit["field_id"] = "wrong"
            if reason == "wrong_tenant":
                hit["tenant_id"] = "wrong"
            if reason == "only_global":
                hit.update(tenant_id="__global__", field_id=None)
            if reason == "rerank_missing":
                hit["retrieval"].pop("rerank_score")
            if reason == "fused_wrong":
                hit["retrieval"].update(fused_score=1.0, rerank_score=1.0)
            if reason == "excessive_rank":
                hit["retrieval"].update(
                    dense_rank=99, bm25_rank=99, fused_score=1 / 159, rerank_score=round(1 / 159, 6)
                )
            if reason == "rank_bool":
                hit["retrieval"]["dense_rank"] = True
            rows = [hit, _hit(tenant, "wrong")] if reason == "malformed_neighbor" else [hit]
            return m.HTTPResult(200, {"annotations": rows}, "")

    result = _certify_generation(monkeypatch, published_facts, intercept=intercept)
    assert result["status"] == "FAIL"
    assert result["read_only"] and not result["audit_write_requested"]


@pytest.mark.parametrize(
    "key, value",
    [
        ("content_digest", "1" * 64),
        ("source_revision", ""),
        ("source_revision", "no-approval"),
        ("source_uri", "https://example.invalid/other"),
        ("tenant_id", "__seed_quarantine__"),
        ("field_id", "another"),
        ("text", "changed"),
    ],
)
def test_grounded_certification_rechecks_citations(monkeypatch, published_facts, key, value):
    cited = published_facts["annotations"]["rag"][0]
    cited[key] = value
    result = _certify_generation(monkeypatch, published_facts)
    assert result["status"] == "FAIL"
    assert "مرجع القمح" not in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize(
    "section,updates",
    [
        ("audit_event", {"status": "unconfirmed"}),
        ("advisory", {"decision": "execute"}),
        ("advisory", {"evidence_missing": ["tool_execution_claim_requires_review"]}),
        ("advisory", {"requires_human_review": True}),
        ("advisory", {"limitations": ["audit_record_unconfirmed"]}),
    ],
)
def test_grounded_receipt_rejects_unconfirmed_or_unsafe_answer(
    monkeypatch, published_facts, section, updates
):
    published_facts[section].update(updates)
    assert _certify_generation(monkeypatch, published_facts)["status"] == "FAIL"
