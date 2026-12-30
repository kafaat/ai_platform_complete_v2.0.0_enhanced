from __future__ import annotations

import os
import sys
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any

from core.rag.production_qdrant import (
    GLOBAL_REFERENCE_TENANT,
    DocumentRevisionError,
    HybridQdrantRetriever,
    IndexingReceipt,
    KnowledgeChunk,
    OllamaEmbeddingProvider,
    QdrantHttpClient,
    QdrantHTTPError,
    payload_snapshot_digest,
    readiness_problems,
    visible_corpus_count,
)
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from shared.security.access_tokens import access_token_verification_key, verify_access_token
from shared.security.gateway_deps import (
    AssertionChannel,
    assertion_enforced,
    require_service_token,
    verify_channel_tenant,
)
from shared.security.trusted_tenant import (
    TrustedTenantError,
    resolve_trusted_tenant,
    service_token_ok,
)

# The profile and transport belong to the canonical retrieval runtime.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from retrieval_profile import RetrievalAdmissionError, RetrievalProfile  # noqa: E402
from runtime_transport import (  # noqa: E402
    ReindexOllamaProvider,
    ReindexQdrantClient,
    RetrievalDependencyError,
)

_RETRIEVAL_UNAVAILABLE_ERRORS = (
    RetrievalAdmissionError,
    RetrievalDependencyError,
    QdrantHTTPError,
    urllib.error.URLError,
    TimeoutError,
    ConnectionError,
)

app = FastAPI(title="SAHOOL Production RAG Retrieval", version="2026.2")
QDRANT_URL = os.getenv("QDRANT_URL", "http://sahool-qdrant:6333")
COLLECTION = os.getenv("QDRANT_COLLECTION", "sahool_agri_kb")
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://sahool-ollama:11434")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "nomic-embed-text")
_embedding_provider = OllamaEmbeddingProvider(OLLAMA_BASE_URL, EMBEDDING_MODEL)
_qdrant = QdrantHttpClient(
    QDRANT_URL,
    COLLECTION,
    vector_size=0,  # learned from live Ollama embedding response before collection creation
    api_key=os.getenv("QDRANT_API_KEY") or None,
)
_profile_path = os.getenv("RAG_REINDEX_PROFILE_MANIFEST")
_profile = RetrievalProfile.from_file(_profile_path) if _profile_path else None
if _profile is not None:
    _embedding_provider = ReindexOllamaProvider(OLLAMA_BASE_URL, EMBEDDING_MODEL)
    _qdrant = ReindexQdrantClient(
        QDRANT_URL, COLLECTION, vector_size=768, api_key=os.getenv("QDRANT_API_KEY") or None
    )
_retriever = HybridQdrantRetriever(_qdrant, _embedding_provider, retrieval_profile=_profile)
_sparse_ready = False
_sparse_report: dict[str, Any] = {"total_points": 0, "loaded_chunks": 0, "skipped_points": 0}
# D10 — لحظةُ آخرِ إعادةِ تحقّقٍ من صلاحيّة الفهرس الدافئ، وعمرُها.
# العمرُ مقايضةٌ مُعلَنة: كلُّ نداءٍ عدٌّ إضافيّ، وكلُّ ثانيةٍ نافذةُ تقادمٍ ممكنة.
_sparse_checked_at: float = 0.0
_sparse_payload_checked_at: float = 0.0
# Count checks cannot detect external in-place updates or tenant/scope changes.
_SPARSE_PAYLOAD_REVALIDATE_SECONDS = 30.0
_SPARSE_REVALIDATE_SECONDS = float(os.getenv("RAG_SPARSE_REVALIDATE_SECONDS", "30"))
# Blocking Ollama/Qdrant I/O runs in FastAPI's threadpool so one slow upstream call
# (20 s timeouts, full scrolls) cannot stall the single-worker event loop. The
# sparse-index globals and the retriever's process-local BM25/chunk maps are then
# reachable from several threads, so every path that rebuilds, reads or invalidates
# them holds this lock.
_RETRIEVAL_LOCK = threading.Lock()


def _ensure_sparse_index(*, force: bool = False) -> dict[str, Any]:
    """Hydrate BM25 and refresh payload and profile checks on the same window.

    Readiness fails closed if any stored point cannot be reconstructed; otherwise a
    restart would silently advertise hybrid retrieval while serving dense-only.
    """
    global _sparse_ready, _sparse_report, _sparse_checked_at, _sparse_payload_checked_at
    if force:
        _sparse_ready = False
    if _sparse_ready and not force:
        now = time.monotonic()
        if now - _sparse_payload_checked_at >= _SPARSE_PAYLOAD_REVALIDATE_SECONDS:
            # A refresh failure must never renew the age of the cached index.
            _sparse_ready = False
            rows = (
                _profile.read_rows(_qdrant) if _profile is not None else _qdrant.scroll_payloads()
            )
            if len(rows) != _qdrant.collection_point_count():
                raise ValueError("Qdrant payload refresh scroll/count mismatch")
            if payload_snapshot_digest(rows) == _sparse_report.get("payload_snapshot_digest"):
                if _profile is not None:
                    _profile.validate_rows(rows)
                    _profile.validate_vectors(_qdrant)
                _sparse_payload_checked_at = time.monotonic()
                _sparse_checked_at = _sparse_payload_checked_at
                _sparse_ready = True
                return _sparse_report
    if _sparse_ready and not force:
        # D10 — **صلاحيّةُ الفهرس الدافئ تُراجَع، ولا تُفترَض دائمة.**
        #
        # العطل: شرطُ المطابقة (`scroll == count`) يُفحَص **عند البناء** فقط، ثمّ
        # يعود المسارُ الدافئ بلا إعادة قياس. المقيس: بدأت المجموعةُ بعددٍ 1، وبعد
        # البناء صار المصدرُ 2 — فعاد النداءُ التالي بالعدد **1** ولم يستدعِ
        # `count` ولا `rebuild`. فيُخدَم استرجاعٌ متقادمٌ بثقةِ فهرسٍ مُتحقَّقٍ منه.
        #
        # **والحدُّ مُعلَن:** الاستيعابُ داخل العمليّة نفسِها يُبطِل `_sparse_ready`،
        # فالخطرُ يخصّ **كاتباً خارجيّاً** أو نسخةً أخرى أو تغيُّرَ المجموعة خارج
        # هذا المسار. ولم يُثبَت تقادمُ استرجاعٍ حيّ ولا وجودُ Qdrant منشورة.
        #
        # وإعادةُ التحقّق **عدٌّ واحدٌ رخيص** لا إعادةَ بناء: إن طابق العددُ ما بُني
        # عليه فالفهرسُ صالح، وإن اختلف أُعيد البناءُ مرّةً بدل خدمةِ متقادم.
        now = time.monotonic()
        if now - _sparse_checked_at < _SPARSE_REVALIDATE_SECONDS:
            return _sparse_report
        try:
            current = _qdrant.collection_point_count()
        except Exception:  # noqa: BLE001 — تعذُّرُ العدّ لا يُسقِط فهرساً صالحاً
            _sparse_checked_at = now  # لا نُعيد المحاولةَ في كلّ نداء
            return _sparse_report
        if current == _sparse_report.get("total_points"):
            _sparse_checked_at = now
            return _sparse_report
        # تغيَّرت المجموعةُ تحت فهرسٍ دافئ ⇒ يُعاد البناءُ بدل خدمةِ متقادم.
        _sparse_ready = False
    report = _retriever.rebuild_sparse_index()
    # العدّ الدقيق شرطُ إثباتٍ لا رفاهية: بلا عددٍ يمكن الوثوق به لا يُثبَت اكتمالُ
    # المجموعة أصلاً. وتعذُّرُه يفشل **مغلقاً** بسببٍ مسمًّى — ولا يرتدّ إلى العدّ
    # التقريبيّ، فارتدادٌ كهذا يُعيد العيب تحت مسارٍ متدهور وهو أخفى وأسوأ.
    try:
        live_count = _qdrant.collection_point_count()
    except Exception as exc:  # noqa: BLE001 - سببٌ مسمًّى بدل انتشار غامض
        raise ValueError(f"Qdrant exact point count unavailable: {exc}") from exc
    if report["total_points"] != live_count:
        raise ValueError(
            f"Qdrant scroll/count mismatch: scroll={report['total_points']} count={live_count}"
        )
    if report["skipped_points"]:
        # التشخيصُ يدخل الرسالة: رقمٌ بلا تشريح لا يُبنى عليه تحكيمُ هجرة.
        reasons = report.get("skipped_by_reason") or {}
        detail = " · ".join(f"{k}={v}" for k, v in sorted(reasons.items())) or "unclassified"
        raise ValueError(
            f"canonical sparse rebuild skipped {report['skipped_points']} Qdrant points [{detail}]"
        )
    # ── D09-E — انحرافُ المجموعة حالةُ **خدمة**، لا شرطُ تصفيةٍ لكلّ نتيجة ──────
    #
    # المسارُ لا يحذف الصفَّ غيرَ القانونيّ من النتائج: حذفٌ كهذا يُنتِج `200`
    # بنتائجَ ناقصة لا يعرف المستهلكُ نقصَها — إجابةٌ مبتورة تُقرَأ كاملة، وهي أسوأُ
    # من `503` صريح في مسار RAG. فالحكمُ: إمّا الخدمةُ جاهزةٌ فتُخدَم كلُّ الصفوف،
    # وإمّا غيرُ جاهزةٍ فيُمنَع المسارُ كلُّه.
    #
    # والحكمُ نفسُه في `readiness_problems` — دالّةٌ نقيّة تُستدعى بتقريرٍ مُختلَق
    # فتُكذَّب بالسلوك. ولو بقي هنا لَما أمكن تكذيبُه إلّا بنصٍّ، والنصُّ يبقى قائماً
    # بعد التعطيل الصريح (`if False and …`) فيمرّ العقدُ على حارسٍ معطَّل.
    problems = readiness_problems(report)
    if problems:
        raise _readiness_error(report, problems)  # W0-02: typed "no readable content"
    _sparse_report = report
    _sparse_ready = True
    _sparse_checked_at = time.monotonic()
    _sparse_payload_checked_at = _sparse_checked_at
    return report


# S14: مفاتيح عقد الترميز/التحليل يكتبها مسار إعادة الفهرسة والمحلّل وحدهما. وصولُها من
# metadata مُستدعٍ (مثلاً مفتاحٌ مخصّص في PDF) كان يُسمِّم المجموعة: صفٌّ واحد يحمل
# ``document_embedding_prefix`` يُسقِط إعادة بناء BM25 فيُرَدّ 503 لبحث كلّ المستأجرين.
_RESERVED_INGEST_METADATA_KEYS = frozenset(
    {
        "document_embedding_prefix",
        "reindex_revision",
        "embedding_model_digest",
        "retrieval_profile",
        "chunk_id_source",
    }
)


class ChunkIn(BaseModel):
    chunk_id: str
    tenant_id: str
    text: str
    source_type: str
    document_id: str
    chunk_index: int
    total_chunks: int
    metadata: dict[str, Any] = Field(default_factory=dict)


class IngestRequest(BaseModel):
    chunks: list[ChunkIn]


class SearchRequest(BaseModel):
    tenant_id: str
    query: str
    crop: str | None = None
    field_id: str | None = None
    region: str | None = None
    source_type: str | None = None
    final_k: int = Field(default=5, ge=1, le=10)


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "service": "rag-retrieval"}


@app.get("/metrics")
async def metrics():
    body = "\n".join(
        [
            "# HELP sahool_rag_retrieval_info Static service info",
            "# TYPE sahool_rag_retrieval_info gauge",
            f'sahool_rag_retrieval_info{{collection="{COLLECTION}",embedding_provider="ollama",embedding_model="{EMBEDDING_MODEL}"}} 1',
            "",
        ]
    )
    return Response(content=body, media_type="text/plain; version=0.0.4")


def _embedding_space_identity() -> dict[str, Any]:
    if _profile is None:
        return {"basis": "dimension_only"}
    manifest = _profile.manifest
    return {
        "basis": "profile_bound",
        "retrieval_profile": manifest["retrieval_profile"],
        "reindex_revision": manifest["revision"],
        "embedding_model_digest": manifest["model_digest"],
    }


def _readiness_probe() -> tuple[int, dict[str, Any], float | None]:
    # **المرحلةُ تُسمّى في الـ503** (تدقيقُ التشغيل الحيّ 2026-09-29): نموذجُ تضمينٍ لم يُسحَب
    # كان يُعيد `rag retrieval not ready: HTTP Error 404: Not Found` عارياً — لا يُسمّي Ollama ولا
    # النموذج (مقيسٌ على Ollama بلا نماذج)، ومالكُه sahool-ollama-models لا sahool-qdrant-seed.
    # والمجموعةُ الغائبة أو الفارغة كانت 503 صادقةً أصلاً؛ تُوسَم مرحلتُها للتمييز فقط.
    stage = f"embedding[{EMBEDDING_MODEL}]"
    try:
        # Readiness checks the embedding dimension against the *live* Qdrant schema.
        # A reachable Qdrant alone is insufficient, and a matching dimension alone does
        # not prove the same vector space: ``embedding_space_identity`` says which was shown.
        vector = _embedding_provider.embed("SAHOOL retrieval readiness probe")
        stage = "collection"
        collection_dim = _qdrant.collection_vector_size()
        if len(vector) != collection_dim:
            raise ValueError(
                f"embedding/Qdrant dimension mismatch: embedding={len(vector)} collection={collection_dim}"
            )
        with _RETRIEVAL_LOCK:
            if _profile is not None:
                stage = "embedding_profile"
                _profile.validate_encoder(_qdrant, _embedding_provider)
            stage = "corpus"
            sparse = _ensure_sparse_index()
            profile_index_age = (
                time.monotonic() - _sparse_payload_checked_at if _profile is not None else None
            )
    except Exception as exc:  # noqa: BLE001
        detail = (
            type(exc).__name__
            if _profile is not None and not isinstance(exc, RetrievalAdmissionError)
            else str(exc)
        )
        raise HTTPException(503, f"rag retrieval not ready: {stage}: {detail}") from exc
    return collection_dim, sparse, profile_index_age


@app.get("/readyz")
async def readyz():
    collection_dim, sparse, profile_index_age = await run_in_threadpool(_readiness_probe)
    identity = _embedding_space_identity()
    response = {
        "status": "ready",
        "service": "rag-retrieval",
        "qdrant_url": QDRANT_URL,
        "collection": COLLECTION,
        "embedding_provider": "ollama",
        "embedding_model": EMBEDDING_MODEL,
        "vector_size": collection_dim,
        # Only a bound profile proves the embedding contract (model digest, prefix and
        # reindex revision). A matching dimension alone does not, so the dimension-only
        # basis reports False and the live certification refuses it.
        "embedding_contract_parity": identity["basis"] == "profile_bound",
        # **ما أثبته هذا الفحصُ لفضاء التضمين، باسمه** (REPORT3-RAG-05-01): بلا profile لم يُقَس
        # إلّا تطابقُ البُعد — لا digest نموذجٍ ولا بادئةٌ ولا مراجعةُ corpus. ومع profile يُتحقَّق
        # الـdigest الحيّ والبادئة والمراجعة عند البناء وفي كلّ استرجاع (production_qdrant).
        # حقلٌ إضافيّ: لا يُغيّر مفتاحاً تقرؤه الشهادةُ الحيّة.
        "embedding_space_identity": identity,
        # **الفصلُ يمرّ إلى المستهلكين، لا يقف عند الحارس.** كان `readyz` يُعيد
        # `collection_schema_parity: True` بلا شرط — فيقرأ كلُّ مستهلكٍ تكافؤَ الـpayload
        # أخضرَ لمجرّد نجاح إعادة البناء. وفصلُ الاسمين في حارس القبول وحده كان يترك
        # الادّعاءَ الواسع حيّاً في المسار الذي يقرؤه التشغيل فعلاً.
        "collection_vector_schema_parity": True,
        # ونجاحُ التحليل ليس أهليّةَ payload قانونيّة: الارتداداتُ القديمة تبقى مقروءةً
        # للتشخيص والهجرة حتّى يأتي جردُ المجموعة الحيّ بالدليل.
        "canonical_payload_parity": False,
        "sparse_index_hydrated": True,
        "sparse_index_count": sparse["loaded_chunks"],
    }
    if _profile is not None:
        from shared.ai.structured_advisory import digest

        response["profile_sha256"] = digest(_profile.manifest)
    if profile_index_age is not None:
        response["profile_index_revalidation"] = {
            "age_seconds": profile_index_age,
            "refresh_interval_seconds": _SPARSE_PAYLOAD_REVALIDATE_SECONDS,
        }
    return response


# F180-N06 (ADR-0053): the shared service token proves a mesh service, not a tenant. A service
# that names the tenant in X-Tenant-Id signs the W0-05 tenant assertion with this hop's key.
RAG_TENANT = AssertionChannel(
    name="rag-retrieval",
    key_env="RAG_RETRIEVAL_TENANT_ASSERTION_KEY",
    allowed_env="RAG_RETRIEVAL_ALLOWED_CALLERS",
    default_allowed=("ai_agronomist", "local-ai-rag", "sahool-platform"),
)


def _service_tenant(request: Request, x_tenant_id: str | None) -> str | None:
    """The tenant a service-token caller may act for: the signed one, or, in development
    before the hop's key is set, the header (field-management staging)."""
    if request.headers.get("x-tenant-assertion") or assertion_enforced(RAG_TENANT):
        return verify_channel_tenant(RAG_TENANT, request, (x_tenant_id or "").strip())
    return x_tenant_id


@app.post("/v1/ingest")
async def ingest(
    req: IngestRequest,
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    _token: None = Depends(require_service_token),
):
    x_tenant_id = _service_tenant(request, x_tenant_id)
    # SEC-4: internal data-plane write. Mirrors knowledge-graph writes — requires the
    # trusted service token (X-Agent-Token == SAHOOL_AGENT_TOKEN), fail-closed 403.
    # C4: RAG ingestion mutates tenant-scoped evidence. The tenant source of truth is
    # the gateway/service header; per-chunk tenant_id values may only echo that header.
    chunks = []
    for c in req.chunks:
        try:
            tenant_id = resolve_trusted_tenant(x_tenant_id, c.tenant_id)
        except TrustedTenantError as exc:
            raise HTTPException(status_code=403, detail=exc.code) from exc
        if tenant_id == GLOBAL_REFERENCE_TENANT:
            raise HTTPException(status_code=403, detail="GLOBAL_REFERENCE_INGEST_RESERVED")
        if tenant_id == "__seed_quarantine__":
            raise HTTPException(status_code=403, detail="SEED_QUARANTINE_TENANT_RESERVED")
        reserved = sorted(_RESERVED_INGEST_METADATA_KEYS & c.metadata.keys())
        if reserved:
            raise HTTPException(
                status_code=422,
                detail={"code": "RESERVED_RAG_METADATA", "keys": reserved},
            )
        payload = c.model_dump()
        payload["tenant_id"] = tenant_id
        # Canonical retrieval owns the storage metadata contract. Callers provide
        # source provenance; the retrieval authority supplies the baseline level
        # required by KnowledgeChunk instead of forcing every generation runtime
        # to duplicate storage-specific metadata.
        payload["metadata"].setdefault("evidence_level", "document")
        try:
            chunks.append(KnowledgeChunk(**payload))
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_RAG_PROVENANCE", "message": str(exc)},
            ) from exc
    try:
        receipts = await run_in_threadpool(_ingest_blocking, chunks)
    except DocumentRevisionError as exc:
        raise HTTPException(
            status_code=422, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, str(exc)) from exc
    # ``ingested`` stays the total the upload service already checks; ``receipts`` is
    # the replace-document answer, one per document (RAG-DOCUMENT-REVISION-WITHDRAWAL-01).
    return {
        "ingested": sum(receipt.chunks_written for receipt in receipts),
        "receipts": [receipt.as_dict() for receipt in receipts],
    }


def _ingest_blocking(chunks: list[KnowledgeChunk]) -> list[IndexingReceipt]:
    global _sparse_ready
    with _RETRIEVAL_LOCK:
        try:
            return _retriever.ingest_documents(chunks)
        finally:
            # Qdrant has changed; force the next read/readiness to reconstruct the complete
            # sparse corpus instead of assuming this process saw every historical ingest.
            # Also on failure: a write that landed before a failed withdrawal must be
            # re-read from the store, not served from the index built before it.
            _sparse_ready = False


def _verify_search_user(authorization: str) -> str:
    """Verify the auth-issued token with the shared verifier; gateway checks revocation."""
    try:
        access_token_verification_key()
    except ValueError as exc:
        raise HTTPException(503, "rag_search_authentication_unavailable") from exc
    try:
        claims = verify_access_token(authorization.split(None, 1)[1].strip())
    except (ValueError, IndexError) as exc:
        raise HTTPException(403, "rag_search_authentication_failed") from exc
    return claims["tenant_id"]


async def _search_identity(
    request: Request,
    x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    authorization: str | None = Header(default=None),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
) -> str:
    if service_token_ok(x_agent_token, os.getenv("SAHOOL_AGENT_TOKEN", "")):
        trusted = _service_tenant(request, x_tenant_id)
    elif authorization and authorization.lower().startswith("bearer "):
        trusted = _verify_search_user(authorization)
        if x_tenant_id and trusted != x_tenant_id.strip():
            raise HTTPException(403, "tenant_mismatch")
    else:
        raise HTTPException(403, "rag_search_authentication_required")
    try:
        return resolve_trusted_tenant(trusted, None)
    except TrustedTenantError as exc:
        raise HTTPException(403, exc.code) from exc


@app.post("/v1/search")
async def search(req: SearchRequest, x_tenant_id: str = Depends(_search_identity)):
    # The body may only echo the verified JWT tenant or authenticated service tenant.
    try:
        tenant_id = resolve_trusted_tenant(x_tenant_id, req.tenant_id)
    except TrustedTenantError as exc:
        raise HTTPException(status_code=403, detail=exc.code) from exc
    if tenant_id == GLOBAL_REFERENCE_TENANT:
        raise HTTPException(status_code=403, detail="GLOBAL_REFERENCE_TENANT_RESERVED")
    if tenant_id == "__seed_quarantine__":
        raise HTTPException(status_code=403, detail="SEED_QUARANTINE_TENANT_RESERVED")
    return await run_in_threadpool(_search_blocking, req, tenant_id)


# W0-02 (knowledge-1/x-4): a tenant with no readable corpus is not an outage. The
# service and its index are healthy; this tenant simply has nothing to retrieve. A
# distinct 424 + stable reason code lets callers (ai_agronomist) degrade to
# ``rag_available: false`` instead of reporting the whole advisory request as failed.
TENANT_CORPUS_EMPTY = "TENANT_CORPUS_EMPTY"
RAG_CORPUS_UNINITIALIZED = "RAG_CORPUS_UNINITIALIZED"


class CorpusCollectionUninitialized(ValueError):
    """The successfully read collection contains zero indexed points."""


class CorpusHasNoReadableContent(ValueError):
    """The index rebuilt cleanly, but no stored point is active readable content.

    Subclasses ValueError so every existing readiness consumer still fails closed; only
    ``/v1/search`` distinguishes it, as a per-tenant 424 rather than an outage.
    """


def _no_readable_content_only(report: dict[str, Any], problems: list[str]) -> bool:
    """True only when the single readiness problem is "no active readable content".

    Judged on the report's structure, not on message text: canonical payloads only,
    a measured non-empty corpus identity, and zero serving chunks for every tenant.
    """
    identity = report.get("corpus_identity")
    counts = report.get("serving_chunks_by_tenant")
    return (
        len(problems) == 1
        and not (report.get("noncanonical_serving_points") or 0)
        and isinstance(identity, dict)
        and bool(identity.get("id_set_digest"))
        and bool(identity.get("point_count"))
        and counts is not None
        and not sum(counts.values())
    )


def _readiness_error(report: dict[str, Any], problems: list[str]) -> ValueError:
    """W0-02: a well-formed, non-empty collection whose only fault is that no point is
    active readable content (default compose: every seed sits in ``__seed_quarantine__``)
    is typed, so search can answer 424 TENANT_CORPUS_EMPTY instead of an outage-shaped
    503. It is still a ValueError, so /readyz stays NOT_READY. An empty collection
    with a verified zero count keeps 503 and carries its own search reason."""
    message = " · ".join(problems)
    if _no_readable_content_only(report, problems):
        return CorpusHasNoReadableContent(message)
    # The caller already proved exact Qdrant count/scroll agreement and rejected
    # malformed points. A measured empty identity is different from failed I/O.
    identity = report.get("corpus_identity")
    if (
        isinstance(identity, dict)
        and identity.get("id_set_digest")
        and report.get("total_points") == identity.get("point_count") == 0
        and report.get("serving_chunks_by_tenant") == {}
    ):
        return CorpusCollectionUninitialized(message)
    return ValueError(message)


def _tenant_corpus_empty() -> HTTPException:
    return HTTPException(
        424,
        {
            "code": TENANT_CORPUS_EMPTY,
            "message": "tenant has no active readable corpus",
        },
    )


def _search_blocking(req: SearchRequest, tenant_id: str) -> dict[str, Any]:
    with _RETRIEVAL_LOCK:
        try:
            sparse = _ensure_sparse_index()
            corpus_count = visible_corpus_count(sparse, tenant_id)
        except CorpusHasNoReadableContent as exc:
            # No tenant (and no __global__) has readable content, so neither does this
            # one: the default-compose state where all seeds are quarantined.
            raise _tenant_corpus_empty() from exc
        except CorpusCollectionUninitialized as exc:
            raise HTTPException(
                503, {"code": RAG_CORPUS_UNINITIALIZED, "message": "corpus is empty"}
            ) from exc
        except _RETRIEVAL_UNAVAILABLE_ERRORS as exc:
            raise HTTPException(503, "rag_retrieval_unavailable") from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(503, f"hybrid sparse index not ready: {exc}") from exc
        if corpus_count == 0:
            raise _tenant_corpus_empty()
        filters = {
            "crop": req.crop,
            "field_id": req.field_id,
            "region": req.region,
            "source_type": req.source_type,
        }
        try:
            rows = _retriever.retrieve(
                req.query, tenant_id=tenant_id, filters=filters, final_k=req.final_k
            )
        except _RETRIEVAL_UNAVAILABLE_ERRORS as exc:
            # Warm-index admission is rechecked inside retrieve. Never expose upstream
            # URLs, response bodies or credentials, and never fall back to legacy.
            raise HTTPException(503, "rag_retrieval_unavailable") from exc
    result = {"annotations": [r.as_annotation() for r in rows]}
    if _profile is not None:
        from shared.ai.structured_advisory import digest

        result["profile_sha256"] = digest(_profile.manifest)
    return result
