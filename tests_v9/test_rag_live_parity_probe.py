from __future__ import annotations

import importlib.util
import io
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "scripts/architecture/rag_live_parity_probe.py"


def mod():
    s = importlib.util.spec_from_file_location("ragprobe", P)
    assert s and s.loader
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


@pytest.fixture(autouse=True)
def _internal_probe_credentials(monkeypatch):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-parity-service-token")


def test_live_probe_is_read_only_and_dimension_bound(monkeypatch):
    m = mod()
    monkeypatch.setattr(
        m, "_get", lambda *_a, **_k: {"result": {"config": {"params": {"vectors": {"size": 3}}}}}
    )

    def post(url, payload, headers=None):
        if "/api/embeddings" in url:
            assert not headers
            return {"embedding": [1, 2, 3]}
        if "/points/search" in url:
            assert headers == {"api-key": "test-vector-key"}
            return {"result": [{"payload": {"page_content": "same text"}}]}
        assert headers == {"X-Tenant-Id": "t1", "X-Agent-Token": "test-parity-service-token"}
        return {"annotations": [{"text": "same text"}]}

    monkeypatch.setattr(m, "_post", post)
    r = m.run_probe(
        tenant_id="t1",
        queries=["water"],
        qdrant_api_key="test-vector-key",
        final_k=5,
        qdrant_url="http://q",
        collection="c",
        ollama_url="http://o",
        model="m",
        retrieval_url="http://r",
        subject_sha="a" * 40,
        contract_sha256="b" * 64,
    )
    assert "test-parity-service-token" not in str(r)
    assert "test-vector-key" not in str(r)
    assert r["min_jaccard"] == 1.0
    assert r["comparable_query_count"] == 1
    assert r["read_only"] is True and r["authority_promotion"] is False


def test_live_probe_rejects_vector_dimension_mismatch(monkeypatch):
    m = mod()
    monkeypatch.setattr(
        m, "_get", lambda *_a, **_k: {"result": {"config": {"params": {"vectors": {"size": 4}}}}}
    )
    monkeypatch.setattr(m, "_post", lambda *_a, **_k: {"embedding": [1, 2, 3]})
    with pytest.raises(ValueError, match="dimension mismatch"):
        m.run_probe(
            tenant_id="t",
            queries=["q"],
            final_k=5,
            qdrant_url="q",
            collection="c",
            ollama_url="o",
            model="m",
            retrieval_url="r",
            subject_sha="a" * 40,
            contract_sha256="b" * 64,
        )


def test_live_probe_empty_vs_empty_is_not_false_parity(monkeypatch):
    m = mod()
    monkeypatch.setattr(
        m, "_get", lambda *_a, **_k: {"result": {"config": {"params": {"vectors": {"size": 3}}}}}
    )

    def post(url, payload, headers=None):
        if "/api/embeddings" in url:
            return {"embedding": [1, 2, 3]}
        if "/points/search" in url:
            # Also assert direct parity uses the same tenant OR global scope as canonical retrieval.
            scope = payload["filter"]["must"][0]
            assert scope["match"]["any"] == ["t1", "__global__"]
            return {"result": []}
        return {"annotations": []}

    monkeypatch.setattr(m, "_post", post)
    r = m.run_probe(
        tenant_id="t1",
        queries=["water"],
        final_k=5,
        qdrant_url="http://q",
        collection="c",
        ollama_url="http://o",
        model="m",
        retrieval_url="http://r",
        subject_sha="a" * 40,
        contract_sha256="b" * 64,
    )
    assert r["min_jaccard"] == 0.0
    assert r["comparable_query_count"] == 0


def test_live_probe_requires_service_identity_before_any_network_call(monkeypatch):
    m = mod()
    monkeypatch.delenv("SAHOOL_AGENT_TOKEN")
    monkeypatch.setattr(m, "_get", lambda *a, **kw: pytest.fail("unexpected network call"))
    with pytest.raises(ValueError, match="SAHOOL_AGENT_TOKEN"):
        m.run_probe(
            tenant_id="t1",
            queries=["water"],
            final_k=5,
            qdrant_url="http://q",
            collection="c",
            ollama_url="http://o",
            model="m",
            retrieval_url="http://r",
            subject_sha="a" * 40,
            contract_sha256="b" * 64,
        )


def test_qdrant_collection_key_is_scoped_to_the_original_get(monkeypatch):
    m = mod()

    def receive(request, *, timeout):
        assert request.get_method() == "GET"
        assert request.get_header("Api-key") == "fixture-collection-key"
        redirect = urllib.request.HTTPRedirectHandler().redirect_request(
            request, None, 302, "Found", {}, "https://redirect.invalid/collection"
        )
        assert not redirect.has_header("Api-key")
        return io.BytesIO(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", receive)
    assert (
        m._get("https://vector.invalid/collections/c", {"api-key": "fixture-collection-key"}) == {}
    )


def test_canonical_retrieval_credentials_are_scoped_to_the_original_post(monkeypatch):
    """Lab 1790-v1 R2: the service token and tenant must not follow a redirect."""
    m = mod()

    def receive(request, *, timeout):
        assert request.get_method() == "POST"
        assert request.get_header("X-agent-token") == "fixture-service-token"
        redirect = urllib.request.HTTPRedirectHandler().redirect_request(
            request, None, 302, "Found", {}, "https://redirect.invalid/v1/search"
        )
        assert not redirect.has_header("X-agent-token")
        assert not redirect.has_header("X-tenant-id")
        assert not request.headers.get("X-agent-token")
        return io.BytesIO(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", receive)
    headers = {"X-Tenant-Id": "t1", "X-Agent-Token": "fixture-service-token"}
    assert m._post("https://retrieval.invalid/v1/search", {"query": "q"}, headers) == {}


def test_streamed_probe_without_contract_digest_fails_with_a_clear_message(tmp_path):
    """`python - < probe.py` inside a container has no repository path for the contract.

    Without --contract-sha256 the probe resolved ``Path("<stdin>").parents[2]`` and died
    with an IndexError (or read an unrelated path) before any network call; it now names
    the missing flag (advisor review residual after F10).
    """
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-",
            "--tenant-id",
            "t1",
            "--query",
            "q",
            "--out",
            str(tmp_path / "r.json"),
        ],
        input=P.read_text(encoding="utf-8"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd="/",
        env={"PATH": "/usr/bin:/bin", "GITHUB_SHA": "a" * 40, "SAHOOL_AGENT_TOKEN": "t"},
        timeout=60,
    )
    assert proc.returncode != 0
    assert "--contract-sha256 is required when the probe is streamed on stdin" in proc.stderr
    assert "Traceback" not in proc.stderr
    assert not (tmp_path / "r.json").exists()
