#!/usr/bin/env python3
"""Live certification for SAHOOL's local AI/RAG runtime.

The default probes validate the deployed chain without mutating production data:
  operational RAG and advisor readiness
  -> Ollama version/models/chat/embed
  -> Qdrant auth + vector schema
  -> canonical RAG readiness + tenant guards
  -> hybrid retrieval (dense and BM25 both contribute)
  -> AI Agronomist provider snapshot
  -> optional grounded chat proof when a canonical field/policy is supplied.

--require-generation requests /v1/chat with the advisor's configured policies,
tool loop and persistence, including advice, tool audit and pending approval
records. Reports label the advisor_chat request as a possible write even if the
answer fails certification; a request alone does not prove persistence.
On a harness error, a generation-enabled run conservatively reports read_only
false and audit_write_requested null because the request stage may be unknown.

The default probes never pull models, ingest chunks, edit Qdrant, change
authority policy, or execute tools. A missing canonical field/policy for grounded
generation is EVIDENCE_REQUIRED, not a fabricated PASS.

Exit codes:
  0  PASS
  2  FAIL (runtime reached but a required invariant failed)
  3  EVIDENCE_REQUIRED (only optional/explicit live evidence is missing)
  4  HARNESS_INVALID / unreachable dependency
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Direct checkout execution needs the repo on sys.path. When Compose streams
# this script to python -, the retrieval image already provides /app/shared.
if __file__ != "<stdin>":
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))

from shared.ai.rag_readiness import rag_operational_ready  # noqa: E402
from shared.ai.structured_advisory import digest as advisory_digest  # noqa: E402

DEFAULT_OLLAMA_URL = "http://sahool-ollama:11434"
DEFAULT_QDRANT_URL = "http://sahool-qdrant:6333"
DEFAULT_RAG_URL = "http://sahool-rag-retrieval:8000"
DEFAULT_AI_URL = "http://sahool-ai-agronomist:8000"
DEFAULT_COLLECTION = "sahool_agri_kb"
DEFAULT_OLLAMA_VERSION = "0.32.5"
DEFAULT_CHAT_MODEL = "llama3.2:3b"
DEFAULT_EMBED_MODEL = "nomic-embed-text"
GLOBAL_REFERENCE_TENANT = "__global__"
DEFAULT_HYBRID_QUERY = "القمح GDD النضج المناخ اليمني"


@dataclass
class Check:
    name: str
    status: str
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class HTTPResult:
    status: int
    body: dict[str, Any] | None
    text: str


def _signed_tenant(tenant_id: str) -> dict[str, str]:
    """The signed tenant rag-retrieval requires (F180-N06, ADR-0053) when its hop key is in the
    environment; without the key the receiver accepts the bare header in development only."""
    key = os.getenv("RAG_RETRIEVAL_TENANT_ASSERTION_KEY", "")
    if not key:
        return {}
    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    return tenant_assertion_headers(
        key=key,
        key_id=os.getenv("RAG_RETRIEVAL_TENANT_ASSERTION_KEY_ID", "current"),
        service="sahool-platform",
        tenant_id=tenant_id,
        method="POST",
        path="/v1/search",
    )


def _request(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout_s: float = 20.0,
) -> HTTPResult:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    for name, value in (headers or {}).items():
        req.add_unredirected_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - configured internal endpoints
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw else {}
            return HTTPResult(resp.status, parsed if isinstance(parsed, dict) else None, raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = None
        return HTTPResult(exc.code, parsed if isinstance(parsed, dict) else None, raw)


def _model_ids(payload: dict[str, Any] | None) -> list[str]:
    rows = (payload or {}).get("data")
    if not isinstance(rows, list):
        return []
    return sorted(str(row.get("id")) for row in rows if isinstance(row, dict) and row.get("id"))


def _canonical_model(value: str) -> str:
    value = (value or "").strip()
    return value[:-7] if value.endswith(":latest") else value


def _model_present(ids: list[str], expected: str) -> bool:
    target = _canonical_model(expected)
    return any(_canonical_model(x) == target for x in ids)


def _sha256_digest(value: Any) -> str | None:
    digest = value.removeprefix("sha256:") if isinstance(value, str) else ""
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else None


def _live_model_digest(payload: dict[str, Any] | None, model: str) -> str | None:
    rows = (payload or {}).get("models")
    if not isinstance(rows, list):
        return None
    target = _canonical_model(model)
    digests = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name") or row.get("model")
        if isinstance(name, str) and _canonical_model(name) == target:
            digests.add(_sha256_digest(row.get("digest")))
    return digests.pop() if len(digests) == 1 else None


def _finite_number(value: Any) -> bool:
    return type(value) in (int, float) and -math.inf < value < math.inf


def _qdrant_vector_size(payload: dict[str, Any] | None) -> int | None:
    vectors = (
        (((payload or {}).get("result") or {}).get("config") or {}).get("params", {}).get("vectors")
    )
    if (
        isinstance(vectors, dict)
        and vectors.get("distance") == "Cosine"
        and type(vectors.get("size")) is int
    ):
        return int(vectors["size"])
    return None


def _pass(name: str, detail: str, **evidence: Any) -> Check:
    return Check(name, "PASS", detail, evidence)


def _fail(name: str, detail: str, **evidence: Any) -> Check:
    return Check(name, "FAIL", detail, evidence)


def _evidence_required(name: str, detail: str, **evidence: Any) -> Check:
    return Check(name, "EVIDENCE_REQUIRED", detail, evidence)


def _in_scope(row: Any, tenant_id: str, field_id: str | None) -> bool:
    if not isinstance(row, dict) or row.get("generation_hold_reason"):
        return False
    if (
        row.get("source_type") == "legacy_seed_quarantine"
        or row.get("claim_verification") == "not_verified_against_original"
    ):
        return False
    if row.get("tenant_id") == GLOBAL_REFERENCE_TENANT:
        return row.get("field_id") is None or row.get("field_id") == field_id
    return row.get("tenant_id") == tenant_id and (
        field_id is None or row.get("field_id") == field_id
    )


def _citations_ok(
    rows: Any, evidence_ids: Any, tenant_id: str, field_id: str, hits: list[dict]
) -> bool:
    # The advisor applies the approval manifest to the owner's crop and region.
    # Recheck the actual returned text and its link to the evidence envelope.
    if not isinstance(rows, list) or not rows or not isinstance(evidence_ids, list):
        return False
    for row in rows:
        if not _in_scope(row, tenant_id, field_id):
            return False
        if not all(
            isinstance(row.get(k), str) and row[k].strip()
            for k in ("chunk_id", "source_revision", "source_uri", "text")
        ):
            return False
        if (
            row["chunk_id"] not in evidence_ids
            or row.get("content_digest") != hashlib.sha256(row["text"].encode("utf-8")).hexdigest()
        ):
            return False
    # The advisor can expand the query using graph terms. At least one
    # tenant citation must still bind to a measured field-scoped hybrid hit.
    keys = ("tenant_id", "field_id", "chunk_id", "source_revision", "content_digest", "source_uri")
    return any(
        row["tenant_id"] == tenant_id and all(hit.get(k) == row.get(k) for k in keys)
        for row in rows
        for hit in hits
    )


def _complete_advisory(doc: dict[str, Any]) -> bool:
    envelope = doc.get("advisory")
    readiness = doc.get("ai_context_pack_readiness")
    return (
        isinstance(readiness, dict)
        and readiness.get("complete") is True
        and not readiness.get("warnings")
        and isinstance(envelope, dict)
        and envelope.get("schema") == "sahool.advisory_envelope/1"
        and envelope.get("decision") == "advisory_only"
        and envelope.get("requires_human_review") is False
        and envelope.get("evidence_missing") == []
        and envelope.get("limitations") == []
        and envelope.get("evidence_used") == doc.get("evidence_ids")
        and doc.get("pending_approvals") == []
        and _finite_number(doc.get("confidence"))
        and 0 <= doc["confidence"] <= 1
        and envelope.get("confidence") == doc["confidence"]
    )


def _advisor_ready(result: HTTPResult, identity: Any) -> bool:
    doc = result.body or {}
    deps = doc.get("dependencies")
    details = doc.get("details")
    rag = details.get("rag") if isinstance(details, dict) else None
    return (
        result.status == 200
        and doc.get("service") == "ai-agronomist"
        and doc.get("status") == "ready"
        and isinstance(deps, dict)
        and {"rag", "knowledge_graph", "guardrails"} <= deps.keys()
        and all(value is True for value in deps.values())
        and isinstance(rag, dict)
        and rag.get("status") == "ready"
        and "reason" in rag
        and rag["reason"] is None
        and isinstance(identity, dict)
        and identity.get("basis") == "profile_bound"
        and rag.get("embedding_space_identity") == identity
    )


def certify(
    *,
    tenant_id: str,
    field_id: str | None,
    crop: str | None,
    ollama_url: str,
    qdrant_url: str,
    rag_url: str,
    ai_url: str,
    collection: str,
    qdrant_api_key: str | None,
    expected_ollama_version: str,
    chat_model: str,
    embed_model: str,
    hybrid_query: str,
    require_generation: bool,
    timeout_s: float,
) -> dict[str, Any]:
    checks: list[Check] = []
    audit_write_requested = False

    def report() -> dict[str, Any]:
        statuses = {c.status for c in checks}
        status = (
            "FAIL"
            if "FAIL" in statuses
            else ("EVIDENCE_REQUIRED" if "EVIDENCE_REQUIRED" in statuses else "PASS")
        )
        return {
            "schema": "sahool.ai-rag-live-certification/v1",
            "observed_at": datetime.now(UTC).isoformat(),
            "status": status,
            "evidence_scope": "grounded_chat_requested"
            if require_generation
            else "runtime_transport",
            "read_only": not audit_write_requested,
            "audit_write_requested": audit_write_requested,
            "audit_write_scope": "advisor_chat" if audit_write_requested else None,
            "authority_promotion": False,
            "tenant_id": tenant_id,
            "field_id": field_id,
            "collection": collection,
            "expected_ollama_version": expected_ollama_version,
            "chat_model": chat_model,
            "embedding_model": embed_model,
            "checks": [asdict(c) for c in checks],
        }

    # A diagnostic preflight is the only request permitted on an empty corpus.
    ready = _request("GET", f"{rag_url.rstrip('/')}/readyz", timeout_s=timeout_s)
    r = ready.body or {}
    if not (ready.status == 200 and rag_operational_ready(r)):
        checks.append(
            _fail(
                "rag_ready",
                f"HTTP {ready.status}: no operational retrieval proof",
                http_status=ready.status,
                embedding_parity=r.get("embedding_contract_parity") is True,
                sparse_hydrated=r.get("sparse_index_hydrated") is True,
            )
        )
        return report()
    advisor = _request("GET", f"{ai_url.rstrip('/')}/readyz", timeout_s=timeout_s)
    if not _advisor_ready(advisor, r.get("embedding_space_identity")):
        checks.append(_fail("rag_ready", "Advisor did not confirm the same live RAG profile"))
        checks.append(_fail("advisor_ready", f"HTTP {advisor.status}: prerequisites not confirmed"))
        return report()
    checks.append(_pass("advisor_ready", "Dependencies ready on the same RAG profile"))

    # Import the owner contract after preflight so --help and diagnostics
    # still work in an older image. The official retrieval image has /app on
    # PYTHONPATH. A direct checkout needs the two service source directories.
    if __file__ != "<stdin>":
        for service in ("sahool-platform", "rag-retrieval"):
            path = str(_REPO_ROOT / "services" / service)
            if path not in sys.path:
                sys.path.insert(0, path)
    from retrieval_profile import (
        DENSE_WEIGHT,
        NOMIC_DIGEST,
        NOMIC_PROFILE,
        NOMIC_VECTOR_SIZE,
        SPARSE_WEIGHT,
    )

    # Ollama: exact version and model inventory.
    version = _request("GET", f"{ollama_url.rstrip('/')}/api/version", timeout_s=timeout_s)
    if version.status != 200 or not version.body:
        raise RuntimeError(f"Ollama version endpoint unavailable: HTTP {version.status}")
    actual_version = str(version.body.get("version") or "")
    checks.append(
        _pass("ollama_version", actual_version, actual_version=actual_version)
        if actual_version == expected_ollama_version
        else _fail(
            "ollama_version",
            f"expected={expected_ollama_version} actual={actual_version or '<missing>'}",
            actual_version=actual_version,
        )
    )

    models = _request("GET", f"{ollama_url.rstrip('/')}/v1/models", timeout_s=timeout_s)
    if models.status != 200 or not models.body:
        raise RuntimeError(f"Ollama model endpoint unavailable: HTTP {models.status}")
    ids = _model_ids(models.body)
    checks.append(
        _pass("ollama_chat_model", chat_model, models=ids)
        if _model_present(ids, chat_model)
        else _fail("ollama_chat_model", f"missing {chat_model}", models=ids)
    )
    checks.append(
        _pass("ollama_embed_model", embed_model, models=ids)
        if _model_present(ids, embed_model)
        else _fail("ollama_embed_model", f"missing {embed_model}", models=ids)
    )

    embedding = _request(
        "POST",
        f"{ollama_url.rstrip('/')}/api/embeddings",
        payload={"model": embed_model, "prompt": "SAHOOL AI/RAG live certification"},
        timeout_s=timeout_s,
    )
    vec = (embedding.body or {}).get("embedding") if embedding.status == 200 else None
    if not isinstance(vec, list) or not any(vec) or not all(_finite_number(x) for x in vec):
        checks.append(
            _fail("ollama_embedding_smoke", f"HTTP {embedding.status}: invalid embedding")
        )
        embedding_dim = 0
    else:
        embedding_dim = len(vec)
        checks.append(
            _pass("ollama_embedding_smoke", f"dimensions={embedding_dim}", dimensions=embedding_dim)
        )

    chat = _request(
        "POST",
        f"{ollama_url.rstrip('/')}/v1/chat/completions",
        payload={
            "model": chat_model,
            "messages": [{"role": "user", "content": "Reply with exactly SAHOOL_OK"}],
            "temperature": 0,
            "max_tokens": 16,
            "stream": False,
        },
        timeout_s=timeout_s,
    )
    choices = (chat.body or {}).get("choices") if chat.status == 200 else None
    content = ""
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            content = str(message.get("content") or "").strip()
    checks.append(
        _pass("ollama_chat_smoke", content[:120], response_nonempty=True)
        if content
        else _fail("ollama_chat_smoke", f"HTTP {chat.status}: empty response")
    )

    # Qdrant must enforce the API key; missing/wrong credentials cannot look like an empty collection.
    collection_url = f"{qdrant_url.rstrip('/')}/collections/{collection}"
    if not qdrant_api_key:
        checks.append(
            _fail(
                "qdrant_api_key_configured", "QDRANT_API_KEY missing from certification environment"
            )
        )
        qdrant = None
    else:
        no_key = _request("GET", collection_url, timeout_s=timeout_s)
        checks.append(
            _pass("qdrant_rejects_missing_key", f"HTTP {no_key.status}")
            if no_key.status in {401, 403}
            else _fail("qdrant_rejects_missing_key", f"expected 401/403, got {no_key.status}")
        )
        bad_key = _request(
            "GET",
            collection_url,
            headers={"api-key": "sahool-invalid-cert-key"},
            timeout_s=timeout_s,
        )
        checks.append(
            _pass("qdrant_rejects_wrong_key", f"HTTP {bad_key.status}")
            if bad_key.status in {401, 403}
            else _fail("qdrant_rejects_wrong_key", f"expected 401/403, got {bad_key.status}")
        )
        qdrant = _request(
            "GET", collection_url, headers={"api-key": qdrant_api_key}, timeout_s=timeout_s
        )
        checks.append(
            _pass("qdrant_authenticated", f"HTTP {qdrant.status}")
            if qdrant.status == 200 and qdrant.body
            else _fail("qdrant_authenticated", f"HTTP {qdrant.status}")
        )

    qdrant_dim = _qdrant_vector_size(qdrant.body if qdrant else None)
    checks.append(
        _pass("embedding_collection_dimension_parity", f"{embedding_dim}", vector_size=qdrant_dim)
        if embedding_dim > 0 and qdrant_dim == embedding_dim
        else _fail(
            "embedding_collection_dimension_parity",
            f"embedding={embedding_dim} qdrant={qdrant_dim}",
            embedding_dimensions=embedding_dim,
            qdrant_dimensions=qdrant_dim,
        )
    )

    tags = _request("GET", f"{ollama_url.rstrip('/')}/api/tags", timeout_s=timeout_s)
    live_digest = _live_model_digest(tags.body, embed_model) if tags.status == 200 else None
    identity = r.get("embedding_space_identity")
    profile_age = r.get("profile_index_revalidation")
    age = profile_age.get("age_seconds") if isinstance(profile_age, dict) else None
    interval = (
        profile_age.get("refresh_interval_seconds") if isinstance(profile_age, dict) else None
    )
    rag_model = r.get("embedding_model")
    binding = {
        "collection_matches": r.get("collection") == collection
        and bool(re.fullmatch(r"sahool_rag_reindex_[a-zA-Z0-9_-]+", collection)),
        "dimensions_match": (
            embedding_dim > 0
            and type(r.get("vector_size")) is int
            and r["vector_size"] == qdrant_dim == embedding_dim == NOMIC_VECTOR_SIZE
        ),
        "model_matches": (
            r.get("embedding_provider") == "ollama"
            and isinstance(rag_model, str)
            and _canonical_model(rag_model) == _canonical_model(embed_model)
        ),
        "live_profile_digest_matches": (
            live_digest == NOMIC_DIGEST
            and isinstance(identity, dict)
            and identity.get("retrieval_profile") == NOMIC_PROFILE
            and identity.get("basis") == "profile_bound"
            and all(
                isinstance(identity.get(key), str) and identity[key].strip()
                for key in ("retrieval_profile", "reindex_revision")
            )
            and _sha256_digest(identity.get("embedding_model_digest")) == live_digest
        ),
        "profile_revalidation_fresh": (
            _finite_number(age) and _finite_number(interval) and 0 <= age < interval
        ),
    }
    ready_ok = ready.status == 200 and rag_operational_ready(r) and all(binding.values())
    checks.append(
        _pass(
            "rag_ready",
            f"sparse_index_count={r.get('sparse_index_count')}",
            sparse_index_count=r.get("sparse_index_count"),
            vector_size=r.get("vector_size"),
            **binding,
        )
        if ready_ok
        else _fail("rag_ready", f"HTTP {ready.status}: operational retrieval not proven", **binding)
    )

    if any(check.status != "PASS" for check in checks):
        return report()

    mismatch = _request(
        "POST",
        f"{rag_url.rstrip('/')}/v1/search",
        payload={"tenant_id": tenant_id + "-other", "query": hybrid_query, "final_k": 5},
        headers={
            "X-Tenant-Id": tenant_id,
            "X-Agent-Token": os.getenv("SAHOOL_AGENT_TOKEN", ""),
            **_signed_tenant(tenant_id),
        },
        timeout_s=timeout_s,
    )
    checks.append(
        _pass("rag_tenant_mismatch_rejected", f"HTTP {mismatch.status}")
        if mismatch.status == 403
        else _fail("rag_tenant_mismatch_rejected", f"expected 403, got {mismatch.status}")
    )

    reserved = _request(
        "POST",
        f"{rag_url.rstrip('/')}/v1/search",
        payload={"tenant_id": GLOBAL_REFERENCE_TENANT, "query": hybrid_query, "final_k": 5},
        headers={
            "X-Tenant-Id": GLOBAL_REFERENCE_TENANT,
            "X-Agent-Token": os.getenv("SAHOOL_AGENT_TOKEN", ""),
            **_signed_tenant(GLOBAL_REFERENCE_TENANT),
        },
        timeout_s=timeout_s,
    )
    checks.append(
        _pass("rag_global_tenant_reserved", f"HTTP {reserved.status}")
        if reserved.status == 403
        else _fail("rag_global_tenant_reserved", f"expected 403, got {reserved.status}")
    )

    if any(check.status != "PASS" for check in checks):
        return report()

    hybrid = _request(
        "POST",
        f"{rag_url.rstrip('/')}/v1/search",
        payload={
            "tenant_id": tenant_id,
            "query": hybrid_query,
            "final_k": 5,
            "field_id": field_id,
            "crop": crop,
        },
        headers={
            "X-Tenant-Id": tenant_id,
            "X-Agent-Token": os.getenv("SAHOOL_AGENT_TOKEN", ""),
            **_signed_tenant(tenant_id),
        },
        timeout_s=timeout_s,
    )
    annotations = (hybrid.body or {}).get("annotations") if hybrid.status == 200 else None
    rows = annotations if isinstance(annotations, list) else []
    hybrid_rows = []
    measured_hits = []
    rankings = []
    scoped = all(_in_scope(row, tenant_id, field_id) for row in rows)
    for row in rows:
        if not isinstance(row, dict):
            continue
        retr = row.get("retrieval")
        if not isinstance(retr, dict):
            continue
        chunk_id = row.get("chunk_id")
        dense = retr.get("dense_score")
        sparse = retr.get("bm25_score")
        if (
            isinstance(chunk_id, str)
            and chunk_id.strip()
            and _finite_number(dense)
            and _finite_number(sparse)
            and dense > 0
            and sparse > 0
            and row.get("role") == "hit"
            and (not field_id or row.get("tenant_id") == tenant_id)
            and all(
                type(retr.get(k)) is int and 1 <= retr[k] <= 12 for k in ("dense_rank", "bm25_rank")
            )
            and retr.get("fusion_method") == "weighted_rrf"
            and retr.get("fusion_version") == "weighted_rrf_v1"
            and _finite_number(retr.get("fused_score"))
            and math.isclose(
                retr["fused_score"],
                DENSE_WEIGHT / (60 + retr["dense_rank"]) + SPARSE_WEIGHT / (60 + retr["bm25_rank"]),
            )
            and _finite_number(retr.get("rerank_score"))
            and retr["rerank_score"] == round(retr["fused_score"], 6)
        ):
            hybrid_rows.append(chunk_id)
            measured_hits.append(row)
            rankings.append(
                {
                    "chunk_id": chunk_id,
                    **{
                        k: retr[k]
                        for k in (
                            "dense_rank",
                            "bm25_rank",
                            "fused_score",
                            "rerank_score",
                            "fusion_version",
                        )
                    },
                }
            )
    hybrid_ok = hybrid.status == 200 and scoped and bool(hybrid_rows)
    checks.append(
        _pass(
            "rag_hybrid_query",
            f"hits={len(rows)} hybrid_hits={len(hybrid_rows)}",
            hit_count=len(rows),
            hybrid_hit_count=len(hybrid_rows),
            hybrid_chunk_ids=hybrid_rows[:5],
            # Bind every ranked result without storing the private excerpts.
            annotations_sha256=advisory_digest(rows),
            profile_sha256=_sha256_digest(hybrid.body.get("profile_sha256")),
            ranking_trace=rankings[:5],
        )
        if hybrid_ok
        else _fail(
            "rag_hybrid_query",
            f"HTTP {hybrid.status} hits={len(rows)} hybrid_hits={len(hybrid_rows)}",
            hit_count=len(rows),
            hybrid_hit_count=len(hybrid_rows),
            scope_verified=scoped,
        )
    )
    if not hybrid_ok:
        return report()

    # Provider snapshot proves the AI Agronomist is actually bound to the upgraded local runtime.
    provider = _request("GET", f"{ai_url.rstrip('/')}/healthz/ai-provider", timeout_s=timeout_s)
    p = provider.body or {}
    provider_ok = (
        provider.status == 200
        and p.get("provider") == "local"
        and p.get("provider_class") == "local"
        and p.get("available") is True
        and p.get("model") == chat_model
        and p.get("wire_format") == "openai_chat"
    )
    checks.append(
        _pass(
            "ai_local_provider_binding",
            f"provider={p.get('provider')} model={p.get('model')}",
            generation_enabled=p.get("generation_enabled"),
            provider=p.get("provider"),
            model=p.get("model"),
            wire_format=p.get("wire_format"),
        )
        if provider_ok
        else _fail("ai_local_provider_binding", f"HTTP {provider.status}: binding not verified")
    )

    # Optional end-to-end generation must use a real canonical field/policy. We do not inject a fake field state.
    if require_generation:
        if p.get("generation_enabled") is not True:
            checks.append(
                _evidence_required(
                    "grounded_generation",
                    "AI_GENERATION_ENABLED is false; enable explicitly for live grounded-generation certification",
                )
            )
        elif not field_id:
            checks.append(
                _evidence_required(
                    "grounded_generation",
                    "--field-id is required to prove generation against canonical field state/policy",
                )
            )
        elif not provider_ok:
            checks.append(
                _evidence_required(
                    "grounded_generation",
                    "Verify local provider binding before requesting chat",
                )
            )
        else:
            # Chat can persist advice and tool/approval records. A timeout or
            # rejected answer cannot establish that persistent data is unchanged.
            audit_write_requested = True
            generated = _request(
                "POST",
                f"{ai_url.rstrip('/')}/v1/chat",
                payload={
                    "tenant_id": tenant_id,
                    "field_id": field_id,
                    "crop": crop,
                    "question": hybrid_query,
                    "language": "ar",
                    "final_k": 5,
                },
                headers={"X-Tenant-Id": tenant_id},
                timeout_s=max(timeout_s, 60.0),
            )
            g = generated.body or {}
            annotations = g.get("annotations")
            rag_evidence = annotations.get("rag") if isinstance(annotations, dict) else None
            guardrail = g.get("guardrail_result")
            validation = g.get("advisory_validation")
            audit_event = g.get("audit_event")
            # A provider attempt is not a published answer. The advisor only
            # surfaces structured facts after the owner verifies and persists
            # the receipt; suppressed/failed output remains evidence-only.
            gen_ok = (
                generated.status == 200
                and g.get("status") == "ok"
                and g.get("mode") == "validated_field_facts"
                and g.get("generation_status") == "validated_structured_facts"
                and g.get("generation_surfaced") is True
                and g.get("generation_attempted_provider") == "local"
                and g.get("generation_attempted_model") == chat_model
                and g.get("generation_provider") == "local"
                and g.get("generation_model") == chat_model
                and g.get("tenant_id") == tenant_id
                and g.get("field_id") == field_id
                and g.get("decision_authority") == "field_intelligence_coordinator"
                and isinstance(guardrail, dict)
                and guardrail.get("status") == "validated_field_facts"
                and guardrail.get("decision_validation") == "not_requested"
                and guardrail.get("executes_action") is False
                and isinstance(validation, dict)
                and validation.get("status") == "verified"
                and validation.get("schema_version") == "sahool.structured_advisory.v1"
                and validation.get("tenant_id") == tenant_id
                and validation.get("field_id") == field_id
                and validation.get("executes_action") is False
                and validation.get("creates_decision") is False
                and validation.get("candidate_previews") == []
                and isinstance(validation.get("claims"), list)
                and bool(validation["claims"])
                and isinstance(g.get("answer_ar"), str)
                and bool(g["answer_ar"].strip())
                and g["answer_ar"] == validation.get("answer_ar")
                and isinstance(audit_event, dict)
                and audit_event.get("persisted") is True
                and audit_event.get("status") == "recorded"
                and _complete_advisory(g)
                and (not crop or g.get("retrieval_crop") == crop)
                and audit_event.get("advisory_validation") == validation
                and g.get("rag_available") is True
                and _citations_ok(
                    rag_evidence, g.get("evidence_ids"), tenant_id, field_id, measured_hits
                )
            )
            checks.append(
                _pass(
                    "grounded_generation",
                    f"mode={g.get('mode')} evidence={len(rag_evidence)}",
                    mode=g.get("mode"),
                    generation_status=g.get("generation_status"),
                    generation_surfaced=g.get("generation_surfaced"),
                    generation_attempted_provider=g.get("generation_attempted_provider"),
                    generation_attempted_model=g.get("generation_attempted_model"),
                    generation_provider=g.get("generation_provider"),
                    generation_model=g.get("generation_model"),
                )
                if gen_ok
                else _fail(
                    "grounded_generation",
                    f"HTTP {generated.status}: grounded publication not verified",
                    http_status=generated.status,
                )
            )

    return report()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tenant-id", required=True)
    ap.add_argument("--field-id")
    ap.add_argument("--crop")
    ap.add_argument("--ollama-url", default=os.getenv("OLLAMA_BASE_URL", DEFAULT_OLLAMA_URL))
    ap.add_argument("--qdrant-url", default=os.getenv("QDRANT_URL", DEFAULT_QDRANT_URL))
    ap.add_argument("--rag-url", default=os.getenv("RAG_RETRIEVAL_URL", DEFAULT_RAG_URL))
    ap.add_argument("--ai-url", default=os.getenv("AI_AGRONOMIST_URL", DEFAULT_AI_URL))
    ap.add_argument("--collection", default=os.getenv("QDRANT_COLLECTION", DEFAULT_COLLECTION))
    ap.add_argument("--expected-ollama-version", default=DEFAULT_OLLAMA_VERSION)
    ap.add_argument("--chat-model", default=os.getenv("LOCAL_LLM_MODEL", DEFAULT_CHAT_MODEL))
    ap.add_argument("--embed-model", default=os.getenv("EMBEDDING_MODEL", DEFAULT_EMBED_MODEL))
    ap.add_argument("--hybrid-query", default=DEFAULT_HYBRID_QUERY)
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument(
        "--require-generation",
        action="store_true",
        help="Request grounded chat certification with advisor policies, tools and persistence",
    )
    ap.add_argument("--out", default="-")
    args = ap.parse_args(argv)

    try:
        result = certify(
            tenant_id=args.tenant_id,
            field_id=args.field_id,
            crop=args.crop,
            ollama_url=args.ollama_url,
            qdrant_url=args.qdrant_url,
            rag_url=args.rag_url,
            ai_url=args.ai_url,
            collection=args.collection,
            qdrant_api_key=os.getenv("QDRANT_API_KEY") or None,
            expected_ollama_version=args.expected_ollama_version,
            chat_model=args.chat_model,
            embed_model=args.embed_model,
            hybrid_query=args.hybrid_query,
            require_generation=args.require_generation,
            timeout_s=args.timeout,
        )
    except (
        ImportError,
        urllib.error.URLError,
        TimeoutError,
        ConnectionError,
        RuntimeError,
        json.JSONDecodeError,
    ) as exc:
        result = {
            "schema": "sahool.ai-rag-live-certification/v1",
            "observed_at": datetime.now(UTC).isoformat(),
            "status": "HARNESS_INVALID",
            "evidence_scope": "grounded_chat_requested"
            if args.require_generation
            else "runtime_transport",
            # An exception does not reveal whether chat persisted advice or
            # tool/approval records. Do not call that uncertainty read-only.
            "read_only": not args.require_generation,
            "audit_write_requested": None if args.require_generation else False,
            "audit_write_scope": "advisor_chat" if args.require_generation else None,
            "authority_promotion": False,
            "error": type(exc).__name__,
        }

    rendered = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.out == "-":
        print(rendered, end="")
    else:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(rendered)
        print(f"ai_rag_live_certification_written status={result['status']} out={args.out}")

    return {"PASS": 0, "FAIL": 2, "EVIDENCE_REQUIRED": 3, "HARNESS_INVALID": 4}.get(
        result.get("status"), 4
    )


if __name__ == "__main__":
    sys.exit(main())
