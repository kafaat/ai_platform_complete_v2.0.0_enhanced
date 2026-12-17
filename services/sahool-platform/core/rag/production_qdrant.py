"""Production-grade Qdrant + BM25 hybrid retrieval for SAHOOL.

This module is intentionally dependency-light. It talks to Qdrant through its
HTTP API and keeps BM25 as a local deterministic sparse index. RAG output is
always an annotation; it never becomes a governing evidence value and never
emits a recommendation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, TypeVar


class RetrievalAdmissionError(ValueError):
    """A known encoder/index admission failure; safe to map to unavailable."""


_TOKEN_RE = re.compile(r"[\w\u0600-\u06FF\.]+", re.UNICODE)
GLOBAL_REFERENCE_TENANT = "__global__"
GLOBAL_REFERENCE_CLASSES = frozenset(
    {"external_reference", "curated_reference", "official_reference", "scientific_reference"}
)
TENANT_DOCUMENT_CLASSES = frozenset({"tenant_document"})
_REQUIRED_EXTERNAL_PROVENANCE = (
    "publisher",
    "source_uri",
    "source_revision",
    "license",
    "content_digest",
)
_REQUIRED_TENANT_PROVENANCE = ("source_uri", "source_revision", "content_digest")

# سقفُ عيّنات المُعرِّفات لكلّ سببِ رفض — تشخيصٌ لا جرد.
_SKIPPED_SAMPLE_CAP = 5

#: مستأجِرُ الحجر: نقاطُ bootstrap مُعلَنةٌ غيرَ خادمة. تبقى للتدقيق والهجرة ولا
#: تدخل حسابَ الخدمة النشطة — فوجودُها ليس انحرافاً يستوجب منعَ الجاهزيّة.
SEED_QUARANTINE_TENANT = "__seed_quarantine__"

#: مفاتيحُ الـmetadata التي يكتبها ``KnowledgeChunk.payload``. الشكلُ القانونيّ
#: للتخزين هو ما يُنتِجه الكاتبُ القانونيّ، لا ما يقبله المحلّل.
_CANONICAL_SERVING_META_KEYS = frozenset(
    {
        "chunk_id",
        "tenant_id",
        "source_type",
        "document_id",
        "chunk_index",
        "total_chunks",
        "evidence_level",
        "source_class",
        "content_digest",
    }
)


def _content_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── D09-C — عقدُ الشكل القانونيّ: سياسةٌ حتميّة، لا نتيجةُ قياسٍ حيّ ──────────


#: R-H14 — فضاءُ uuid5 لنقاط المستأجرين، **منفصلٌ** عن ``NAMESPACE_URL`` الذي تُشتقّ منه
#: نقاطُ المرجع العامّ والحجر. ثابتٌ إلى الأبد: تغييرُه يُيتِّم كلَّ نقطة مستأجِرٍ مكتوبة.
TENANT_POINT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "sahool-rag-tenant-points:v1")

#: المستأجرون الذين تبقى نقاطُهم على الصيغة التاريخيّة ``sahool-rag:{chunk_id}`` — يكتبهم
#: الباذرُ (``services/qdrant-seed/seed.py``) وحده، فتبقى إعادةُ البذر idempotent على
#: المُعرِّفات المكتوبة سلفاً. ``rag-retrieval`` يرفض كليهما مستأجِراً لطلب.
LEGACY_POINT_ID_TENANTS = frozenset({GLOBAL_REFERENCE_TENANT, SEED_QUARANTINE_TENANT})


def canonical_storage_point_id(chunk_id: str, *, tenant_id: str) -> str:
    """إسقاطُ الهويّة المنطقيّة إلى مُعرِّف تخزينٍ حتميّ — **سلطةٌ واحدة**.

    كانت الصيغةُ مضمَّنةً في `upsert` وحدها، فحملت حزمةُ D12 نسختين أخريين (مخطِّطاً
    وحارساً). وثلاثُ نسخٍ لصيغةٍ واحدة تنحرف: تبديلُ الفضاء أو البادئة في الكاتب يجعل
    المخطِّطَ يحسب وجهاتِ هجرةٍ **لا يُنتِجها الكاتبُ أبداً** — بلا رسالةٍ ولا حمرة.
    فصارت هنا، ويستوردها كلُّ من يحتاجها.

    **والاتّجاهُ واحدٌ بالقصد.** لا عكسَ لها ولن يُكتَب: الذهابُ من هويّةٍ منطقيّة إلى
    UUID مشروعٌ لأنّه يبدأ من هويّةٍ مُعلَنة؛ والعكسُ يعني اختلاقَ هويّةٍ منطقيّة من
    مُعرِّف تخزين، وهو ما يمنعه `HOLD_IDENTITY_EVIDENCE` في D12.

    **والهويّةُ (مستأجِر، chunk_id) لا chunk_id وحده** (R-H14). كان المُعرِّف دالّةً في
    ``chunk_id`` وحده، فكاتبٌ لمستأجِرٍ يحمل ``chunk_id="seed:1"`` كتب فوق نقطة المرجع
    العامّ ``seed:1`` وفوق وثائق مستأجِرٍ آخر على Qdrant الحقيقيّ (``PUT points`` استبدال).

    * المرجعُ العامّ والحجر (``LEGACY_POINT_ID_TENANTS``): الصيغة التاريخيّة نفسها بلا
      تغيير — الباذرُ يكتبها مستقلّاً، ومُعرِّفاتُها المكتوبة تبقى ثابتة فيبقى البذرُ
      idempotent بلا هجرة.
    * كلُّ مستأجِرٍ آخر: ``uuid5(TENANT_POINT_NAMESPACE, "<len>:<tenant>:<chunk_id>")``.
      الفضاءُ المنفصل يجعل التصادم مع نقطةٍ عامّة تصادمَ SHA-1 لا اختياراً لاسم، وبادئةُ
      الطول تجعل الاسم غير ملتبس بين مستأجِرَين مهما احتوى المعرّفان من ``:``.

    ``tenant_id`` إلزاميٌّ بلا افتراض: افتراضٌ صامت كان سيُعيد العطلَ نفسَه لمن ينساه.
    """
    logical = str(chunk_id).strip()
    if not logical:
        raise ValueError("non-empty logical chunk_id is required")
    tenant = str(tenant_id or "").strip()
    if not tenant:
        raise ValueError("non-empty tenant_id is required for a storage point id")
    if tenant in LEGACY_POINT_ID_TENANTS:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"sahool-rag:{logical}"))
    return str(uuid.uuid5(TENANT_POINT_NAMESPACE, f"{len(tenant)}:{tenant}:{logical}"))


def canonical_storage_shape(payload: dict[str, Any]) -> bool:
    """هل يحمل ``payload`` شكلَ التخزين القانونيّ الذي يكتبه الكاتبُ القانونيّ؟

    **مُسنَدٌ حتميّ محلّيّ.** لا يقرأ إيصالاً ولا أساساً ولا يتّصل بشيء: جوابُه دالّةٌ
    نقيّة في الـpayload وحده. فهو صالحٌ للاستعمال في أيّ سياق — تشخيصٍ أو جردٍ أو
    قياسِ جاهزيّة — بلا أن يربط أيّاً منها بتوفّر قياسٍ حيّ.

    **وسِعةُ المحلّل مقصودةٌ وأوسع:** ``from_payload`` يقبل ارتداداتٍ في الجذر
    ومُعرِّفَ تخزينٍ بديلاً كي تبقى الهجرةُ والتدقيق ممكنَين على مادّةٍ قديمة. فصفٌّ
    يقبله المحلّلُ ليس بالضرورة قانونيَّ الشكل — والفرقُ بينهما هو ما يُقاس هنا.

    **وما ليس هذا المُسنَد:** ليس مِصفاةَ نتائج. ناتجُه يُغذّي **القياس**
    (``noncanonical_serving_points``) الذي تقرؤه الجاهزيّة؛ ولا يُستعمَل لحذف صفٍّ
    من نتيجةِ بحثٍ — فحذفٌ كهذا يُحوِّل انحرافَ المجموعة إلى ``200`` بنتائجَ ناقصة
    لا يعرف المستهلكُ نقصَها، وهو أخفى من ``503`` وأسوأ منه لمسار RAG.
    """
    if not isinstance(payload.get("page_content"), str):
        return False
    nested = payload.get("metadata")
    if not isinstance(nested, dict):
        return False
    if not _CANONICAL_SERVING_META_KEYS.issubset(nested):
        return False
    for key in ("chunk_id", "tenant_id", "source_type", "document_id", "evidence_level"):
        if not str(nested.get(key) or "").strip():
            return False
    if not isinstance(nested.get("chunk_index"), int):
        return False
    if not isinstance(nested.get("total_chunks"), int):
        return False
    digest = nested.get("content_digest")
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    # وأخيراً: الشكلُ القانونيّ لا يكون قانونيّاً إن رفضه المحلّلُ نفسه. و``fallback_id``
    # معدومٌ عمداً — المُعرِّفُ المنطقيّ يجب أن يكون في الـpayload لا أن يُستعار.
    try:
        KnowledgeChunk.from_payload(payload, fallback_id=None)
    except (TypeError, ValueError):
        return False
    return True


# ── D09-M — هويّةُ المجموعة: مركّبةٌ لا عدد ──────────────────────────────────


def corpus_identity(payload_rows: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """بصمةٌ **مركّبة** للمجموعة الحيّة — ثلاثةُ مكوّناتٍ متعامدة.

    **العددُ وحده دليلٌ ضعيف:** يبقى ``N`` بينما يتبدّل المحتوى كلُّه، فحارسٌ يقارن
    ``count == N`` يمرّ على استبدالِ المجموعة بأكملها. ولذلك تُجمَع ثلاثةُ أشياء،
    ويكفي انحرافُ أحدها لإعلان الانحراف:

    * ``point_count`` — الحجم. يُمسِك الحذفَ والإضافة الصافيين.
    * ``id_set_digest`` — بصمةُ **مجموعة المُعرِّفات المنطقيّة**. تُمسِك الاستبدالَ
      المتوازن (حذفُ واحدٍ وإضافةُ آخر) الذي يُبقي العدد ثابتاً.
    * ``content_digest`` — بصمةٌ فوق أزواج ``(مُعرِّف، بصمةُ محتوًى)``. تُمسِك
      **تبدُّلَ المحتوى مع ثباتِ العدد والمُعرِّفات معاً** — وهي الحالةُ التي تفصل
      حارسَ سلامةٍ عن حارسِ عدد، ولا يمسكها أيٌّ من المكوّنين الآخرين.

    ولا يُخرَج نصُّ مقطعٍ ولا جزءٌ منه — مُعرِّفاتٌ وبصماتٌ وأعدادٌ فقط.
    """
    ids: list[str] = []
    pairs: list[str] = []
    for point_id, payload in payload_rows:
        meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        logical = str(meta.get("chunk_id") or payload.get("chunk_id") or point_id)
        ids.append(logical)
        # البصمةُ المُعلَنة إن وُجِدت، وإلّا تُشتقّ من النصّ — فنقطةٌ بلا
        # ``content_digest`` لا تخرج من القياس صامتةً.
        digest = str(meta.get("content_digest") or "")
        if not digest:
            digest = _content_digest(str(payload.get("page_content", payload.get("text")) or ""))
        pairs.append(f"{logical}\x1f{digest}")

    def _digest(values: list[str]) -> str:
        return hashlib.sha256("\x1e".join(sorted(values)).encode("utf-8")).hexdigest()

    return {
        "point_count": len(payload_rows),
        "id_set_digest": _digest(ids),
        "content_digest": _digest(pairs),
    }


def payload_snapshot_digest(rows: list[tuple[str, dict[str, Any]]]) -> str:
    """Fingerprint actual payloads, including scope metadata, without trusting claimed digests."""
    encoded = json.dumps(
        sorted(rows, key=lambda row: row[0]),
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def visible_corpus_count(report: dict[str, Any], tenant_id: str) -> int:
    """Count readable content for one authenticated tenant; quarantine is never visible."""
    if tenant_id in {GLOBAL_REFERENCE_TENANT, SEED_QUARANTINE_TENANT}:
        return 0
    counts = report.get("serving_chunks_by_tenant", {})
    return counts.get(tenant_id, 0) + counts.get(GLOBAL_REFERENCE_TENANT, 0)


def readiness_problems(report: dict[str, Any]) -> list[str]:
    """حكمُ الجاهزيّة على تقرير إعادة البناء — دالّةٌ نقيّة قابلةٌ للاستدعاء مباشرةً.

    **استُخرِجت كي يُقاس السلوكُ لا نصُّه.** أوّلُ صياغةٍ للعقد فحصت ظهورَ أسماءٍ في
    مصدر ``_ensure_sparse_index``؛ فمرّت على تعطيلٍ صريح (``if False and …``) لأنّ
    الاسمَ يبقى في النصّ بعد التعطيل. والحكمُ هنا يُستدعى بتقريرٍ مُختلَق فيُكذَّب
    بالسلوك.

    تُعاد قائمةُ الأسباب — فارغةٌ تعني ``READY``.
    """
    problems: list[str] = []
    noncanonical = report.get("noncanonical_serving_points") or 0
    if noncanonical:
        samples = report.get("noncanonical_serving_samples") or []
        problems.append(
            f"NOT_READY: {noncanonical} active points are parseable but not canonical "
            f"[samples={','.join(str(s) for s in samples)}]"
        )
    identity = report.get("corpus_identity")
    if not isinstance(identity, dict) or not identity.get("id_set_digest"):
        problems.append("EVIDENCE_MISSING: corpus identity was not measured")
    elif not identity.get("point_count"):
        problems.append("EVIDENCE_MISSING: corpus is empty (empty parity is not parity)")
    counts = report.get("serving_chunks_by_tenant")
    if counts is not None and not sum(counts.values()):
        problems.append(
            "NOT_READY: corpus has no active readable content (quarantine is not coverage)"
        )
    return problems


def _normalized_source_class(source_type: str, metadata: dict[str, Any]) -> str:
    explicit = str(metadata.get("source_class") or "").strip()
    if explicit:
        return explicit
    if source_type == "uploaded_document":
        return "tenant_document"
    if source_type in GLOBAL_REFERENCE_CLASSES:
        return source_type
    return "internal_document"


@dataclass(frozen=True)
class ReferenceProvenance:
    """Curated external-document provenance carried inside RAG metadata.

    This is deliberately not the canonical knowledge source registry. It describes
    a retrieved document and can never grant decision or prescriptive authority.
    """

    publisher: str
    source_uri: str
    source_revision: str
    license: str
    citation: str | None = None
    jurisdiction: str | None = None
    language: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    retrieved_at: str | None = None
    agrovoc_concept_ids: tuple[str, ...] = ()
    source_class: str = "external_reference"

    def metadata(self, *, text: str, evidence_level: str = "document") -> dict[str, Any]:
        required = {
            "publisher": self.publisher,
            "source_uri": self.source_uri,
            "source_revision": self.source_revision,
            "license": self.license,
        }
        missing = [key for key, value in required.items() if not str(value).strip()]
        if missing:
            raise ValueError(f"reference provenance missing: {', '.join(missing)}")
        return {
            **required,
            "citation": self.citation,
            "jurisdiction": self.jurisdiction,
            "language": self.language,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "retrieved_at": self.retrieved_at,
            "agrovoc_concept_ids": list(dict.fromkeys(self.agrovoc_concept_ids)),
            "source_class": self.source_class,
            "evidence_level": evidence_level,
            "content_digest": _content_digest(text),
            "prescriptive_eligible": False,
        }


# ── تصنيفُ الرفض: تصنيفٌ ثابت، لا نصوصُ استثناءاتٍ حرّة ──────────────────────
#
# ``skipped_points = 54`` رقمٌ بلا تشريح: لا يقول أيَّ عقدٍ خُرِق، فلا يُبنى عليه
# تحكيمُ هجرة. والاشتقاق من نصّ ``ValueError`` هشٌّ — تعديلُ صياغةِ رسالةٍ يُعيد
# تصنيفَ جردٍ كامل بلا تغيّرٍ دلاليّ واحد. فالرموز تُشتقّ من **التحقّق نفسه**.
REJECTION_REASONS = (
    "MISSING_CONTENT",
    "MISSING_CHUNK_IDENTITY",
    "MISSING_TENANT",
    "MISSING_SOURCE_TYPE",
    "MISSING_DOCUMENT_ID",
    "MISSING_EVIDENCE_LEVEL",
    "LAB_EVIDENCE_CLAIMED",
    "METADATA_TENANT_MISMATCH",
    "PRESCRIPTIVE_AUTHORITY_INVALID",
    "CONTENT_DIGEST_MISMATCH",
    "GLOBAL_REFERENCE_PROVENANCE_INCOMPLETE",
    "TENANT_DOCUMENT_PROVENANCE_INCOMPLETE",
    "UNSUPPORTED_SOURCE_CLASS",
    "GLOBAL_REFERENCE_CLASS_INVALID",
    "INVALID_CHUNK_SHAPE",
    "OTHER_SCHEMA_ERROR",
)


def classify_rejection(
    payload: dict[str, Any], *, fallback_id: str | None = None
) -> tuple[str, tuple[str, ...]] | None:
    """يُرجِع ``(رمز، حقولٌ ناقصة)`` لِما يرفضه المحلّل، أو ``None`` لِما يقبله.

    **يُنادي المحلّلَ الحقيقيّ أوّلاً** ولا يحاكيه: فلا يمكن أن ينحرف التصنيف عن
    القرار — إن قَبِل المحلّل، لا رمزَ هنا مهما بدا الـpayload ناقصاً. والتصنيف
    يجري بعد الرفض فقط، ويعيد فحصَ الشروط بترتيب ``__post_init__`` نفسه.

    ولا يُعيد نصَّ المقطع ولا أيَّ جزءٍ منه — أسماءُ حقولٍ وأرقامٌ فقط.
    """
    try:
        KnowledgeChunk.from_payload(payload, fallback_id=fallback_id)
        return None
    except (TypeError, ValueError):
        pass

    nested = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    meta = dict(nested)
    text = payload.get("page_content", payload.get("text"))
    chunk_id = meta.get("chunk_id", payload.get("chunk_id", fallback_id))
    tenant = meta.get("tenant_id", payload.get("tenant_id"))
    source_file = meta.get("source_file")
    source_type = meta.get("source_type", payload.get("source_type"))
    if source_type is None and source_file:
        source_type = "uploaded_document"
    document_id = meta.get("document_id", payload.get("document_id"))
    if document_id is None and tenant and source_file:
        document_id = "derived"

    # ① بوّابةُ الهويّة — بترتيب المحلّل، ويُسمّى الحقلُ الغائب بعينه.
    for value, code in (
        (text, "MISSING_CONTENT"),
        (chunk_id, "MISSING_CHUNK_IDENTITY"),
        (tenant, "MISSING_TENANT"),
        (source_type, "MISSING_SOURCE_TYPE"),
        (document_id, "MISSING_DOCUMENT_ID"),
    ):
        if value is None:
            return code, ()

    # ثمّ **الكاذبُ لا الغائبُ وحده**: `__post_init__` يرفض بـ`if not self.tenant_id`
    # و`if not self.source_type` بعد التحويل إلى نصّ. فـ`source_type=""` يرفضه المحلّل
    # وكان يُصنَّف هنا `OTHER_SCHEMA_ERROR` — رقمٌ يهاجر إلى الصنف الخطأ فيُفسِد الجرد
    # الذي سيُبنى عليه تحكيمُ الهجرة. أمسكه مراجعٌ آليّ على #882.
    if not str(tenant):
        return "MISSING_TENANT", ()
    if not str(source_type):
        return "MISSING_SOURCE_TYPE", ()

    # ② شكلُ الأرقام — يرفع ``TypeError``/``ValueError`` عند التحويل لا في التحقّق.
    try:
        int(meta.get("chunk_index", payload.get("chunk_index", 0)))
        int(meta.get("total_chunks", payload.get("total_chunks", 1)))
    except (TypeError, ValueError):
        return "INVALID_CHUNK_SHAPE", ()

    # ③ شروطُ ``__post_init__`` بترتيبها.
    evidence_level = meta.get("evidence_level", payload.get("evidence_level") or "document")
    if not evidence_level:
        return "MISSING_EVIDENCE_LEVEL", ()
    if evidence_level == "lab":
        return "LAB_EVIDENCE_CLAIMED", ()
    if meta.get("tenant_id") not in (None, tenant):
        return "METADATA_TENANT_MISMATCH", ()
    if meta.get("prescriptive_eligible") not in (None, False):
        return "PRESCRIPTIVE_AUTHORITY_INVALID", ()

    probe = dict(meta)
    source_class = _normalized_source_class(str(source_type), probe)
    # **الحضورُ لا الصدق.** `__post_init__` يفعل `setdefault` ثمّ يقارن: فمفتاحٌ حاضرٌ
    # بقيمةٍ كاذبة (`""` · `None` · `0`) لا يُستبدَل، ويسقط في مقارنة عدم التطابق.
    # وحرسٌ بالصدق هنا كان يتخطّاها فيُعطيها رمزاً آخر — أي أنّ `skipped_by_reason`
    # تصير تابعةً لتمثيل الـpayload لا لقرار المحلّل.
    if "content_digest" in probe and probe["content_digest"] != _content_digest(str(text)):
        return "CONTENT_DIGEST_MISMATCH", ()

    probe.setdefault("content_digest", _content_digest(str(text)))
    if source_class in GLOBAL_REFERENCE_CLASSES:
        missing = tuple(
            key for key in _REQUIRED_EXTERNAL_PROVENANCE if not str(probe.get(key) or "").strip()
        )
        if missing:
            return "GLOBAL_REFERENCE_PROVENANCE_INCOMPLETE", missing
    elif source_class in TENANT_DOCUMENT_CLASSES:
        missing = tuple(
            key for key in _REQUIRED_TENANT_PROVENANCE if not str(probe.get(key) or "").strip()
        )
        if missing:
            return "TENANT_DOCUMENT_PROVENANCE_INCOMPLETE", missing
    elif source_class != "internal_document":
        return "UNSUPPORTED_SOURCE_CLASS", ()

    if tenant == GLOBAL_REFERENCE_TENANT and source_class not in GLOBAL_REFERENCE_CLASSES:
        return "GLOBAL_REFERENCE_CLASS_INVALID", ()

    # رُفِض ولم يُطابِق شرطاً معروفاً — يُبلَّغ ولا يُبتلَع.
    return "OTHER_SCHEMA_ERROR", ()


@dataclass(frozen=True)
class KnowledgeChunk:
    chunk_id: str
    tenant_id: str
    text: str
    source_type: str
    document_id: str
    chunk_index: int
    total_chunks: int
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.tenant_id:
            raise ValueError("tenant_id is required for every RAG chunk")
        if not self.source_type:
            raise ValueError("source_type is required for every RAG chunk")
        evidence_level = self.metadata.get("evidence_level")
        if not evidence_level:
            raise ValueError("evidence_level metadata is required")
        if evidence_level == "lab":
            raise ValueError(
                "RAG chunks cannot claim lab evidence; lab_state is the source of lab evidence"
            )
        if self.metadata.get("tenant_id") not in (None, self.tenant_id):
            raise ValueError("metadata tenant_id must match chunk tenant_id")
        if self.metadata.get("prescriptive_eligible") not in (None, False):
            raise ValueError("RAG reference chunks cannot be prescriptive")

        metadata = dict(self.metadata)
        source_class = _normalized_source_class(self.source_type, metadata)
        metadata["source_class"] = source_class
        metadata.setdefault("content_digest", _content_digest(self.text))
        if metadata["content_digest"] != _content_digest(self.text):
            raise ValueError("content_digest does not match RAG chunk text")

        if source_class in GLOBAL_REFERENCE_CLASSES:
            missing = [
                key
                for key in _REQUIRED_EXTERNAL_PROVENANCE
                if not str(metadata.get(key) or "").strip()
            ]
            if missing:
                raise ValueError(f"external reference provenance missing: {', '.join(missing)}")
        elif source_class in TENANT_DOCUMENT_CLASSES:
            missing = [
                key
                for key in _REQUIRED_TENANT_PROVENANCE
                if not str(metadata.get(key) or "").strip()
            ]
            if missing:
                raise ValueError(f"tenant document provenance missing: {', '.join(missing)}")
        elif source_class != "internal_document":
            raise ValueError(f"unsupported RAG source_class: {source_class}")

        if (
            self.tenant_id == GLOBAL_REFERENCE_TENANT
            and source_class not in GLOBAL_REFERENCE_CLASSES
        ):
            raise ValueError("global RAG chunks must be explicitly classified reference data")
        object.__setattr__(self, "metadata", metadata)

    @classmethod
    def from_payload(
        cls, payload: dict[str, Any], *, fallback_id: str | None = None
    ) -> KnowledgeChunk:
        """Parse the canonical LangChain-compatible payload and tolerate legacy EXPAND rows.

        الهويّةُ المنطقيّة ``metadata.chunk_id`` متى وُجِدت. **وعند غيابها يُستعار
        ``fallback_id`` — مُعرِّفُ تخزين Qdrant — ويُعلَن ذلك في
        ``metadata["chunk_id_source"]``.**

        ``RAG-STORAGE-ID-AS-LOGICAL-IDENTITY-01``: كان متنُ هذه الدالّة يقول إنّ
        مُعرِّفَ التخزين **«لا يُسمَح»** أن يصير هويّةَ استرجاع، والكودُ يسمح به في
        السطر التالي — **وثيقةٌ تصف ما لا يفعله الكود**، وهو الصنفُ الذي أمسكَته
        المراجعةُ على #837.

        **والعلاجُ إعلانُ الاستعارة لا نزعُها**، وثلاثةُ أسبابٍ مقيسة:

        * **الارتدادُ مشروعٌ بالقصد.** ``canonical_storage_shape`` يستدعي هذه الدالّة
          بـ``fallback_id=None`` فيرفض الصفَّ المستعير أصلاً — فالخدمةُ القانونيّة
          **لا تقبله اليوم**. والسِّعةُ هنا للهجرة والتدقيق على مادّةٍ قديمة، ونزعُها
          يُعمي التدقيق عن الصفوف التي وُجِد لأجلها.
        * **الصمتُ هو العطل لا الاستعارة.** مستهلِكٌ يقرأ ``chunk_id`` لا يستطيع
          تمييزَ هويّةٍ مُعلَنة من مُستعارة، فتُبنى عليها إحالاتٌ تنكسر عند أوّل
          إعادةِ كتابةٍ تُنتِج المفتاحَ المنطقيّ الحقيقيّ.
        * **وهو نمطُ ``CAPABILITY-EVIDENCE-LISTS-TRUNCATE-SILENTLY-01`` بعينه:**
          أُعلِن الاقتطاعُ ولم يُرفَع السقف. هنا تُعلَن الاستعارةُ ولا يُنزَع الارتداد.

        **ولا تُكتَب هذه الراية في المخزَن:** ``payload()`` تنزعها، لأنّها خاصّيّةُ
        **هذا التحليل** لا خاصّيّةُ الصفّ — وإبقاؤها كان يكذب على صفٍّ أُعيدت كتابتُه
        بمفتاحٍ منطقيٍّ صحيح.
        """
        nested = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        meta = dict(nested)
        text = payload.get("page_content", payload.get("text"))
        declared_id = meta.get("chunk_id", payload.get("chunk_id"))
        chunk_id = declared_id if declared_id is not None else fallback_id
        tenant = meta.get("tenant_id", payload.get("tenant_id"))
        source_file = meta.get("source_file")
        source_type = meta.get("source_type", payload.get("source_type"))
        if source_type is None and source_file:
            source_type = "uploaded_document"
        document_id = meta.get("document_id", payload.get("document_id"))
        if document_id is None and tenant and source_file:
            document_id = hashlib.sha256(f"{tenant}:{source_file}".encode()).hexdigest()
        chunk_index = meta.get("chunk_index", payload.get("chunk_index", 0))
        total_chunks = meta.get("total_chunks", payload.get("total_chunks", 1))
        if not all(v is not None for v in (text, chunk_id, tenant, source_type, document_id)):
            raise ValueError("Qdrant payload is missing canonical RAG identity fields")
        # RAG-LEGACY-DENSE-SPARSE-SCOPE-ASYMMETRY-01 — **تطبيعُ المستأجِر عند القراءة.**
        #
        # المستأجِرُ يُحَلّ من `metadata.tenant_id` **أو** من جذر الحمولة (صفوف
        # EXPAND القديمة تضعه في الجذر)، بينما **البحثُ الكثيف يرشّح على
        # `metadata.tenant_id` حصراً**. فصفٌّ قديم يدخل BM25 ويظهر للمستأجِر
        # **متناثراً**، ولا يظهر له **كثيفاً أبداً**.
        #
        # وأثرُه أعمقُ من نتيجةٍ ناقصة: المسارانِ يريان **مجموعتين مختلفتين**،
        # فلا تُعرَّف «مجموعةُ المستأجِر» تعريفاً واحداً. ولهذا سجّل مِسبارُ
        # `RAG-CORPUS-MEASUREMENT-INTEGRITY-01` أنّ إصلاحَ الترتيب قبل هذا
        # «يُصلِح رقماً لا يُعرَف مصدره» — فهذا التطبيعُ شرطُ ما بعده لا تحسينٌ
        # مستقلّ.
        #
        # ويُكتَب عند القراءة لا بهجرةٍ للمخزَن: الصفُّ القديم يُشفى لحظةَ
        # تحليله، فيتّفق المساران بلا انتظار إعادةِ فهرسةٍ كاملة. و`setdefault`
        # لا يمسّ صفّاً يحمل المفتاحَ سلفاً — فالقيمةُ المُعلَنة في `metadata`
        # تبقى هي المرجع.
        meta.setdefault("tenant_id", tenant)
        # الاستعارةُ تُعلَن لا تُخفى — راجع متنَ الدالّة.
        meta["chunk_id_source"] = "declared" if declared_id is not None else "storage_fallback"
        meta.setdefault("evidence_level", payload.get("evidence_level") or "document")
        meta.setdefault("prescriptive_eligible", False)
        return cls(
            chunk_id=str(chunk_id),
            tenant_id=str(tenant),
            text=str(text),
            source_type=str(source_type),
            document_id=str(document_id),
            chunk_index=int(chunk_index),
            total_chunks=int(total_chunks),
            metadata=meta,
        )

    @property
    def payload(self) -> dict[str, Any]:
        """Canonical Qdrant payload, deliberately compatible with LangChain Qdrant.

        ``page_content`` + ``metadata`` are the shared storage contract.  Canonical
        identifiers live inside metadata so the existing local-ai-rag reader can
        consume canonical writes without a second collection or payload migration.
        """
        metadata = dict(self.metadata)
        # `chunk_id_source` خاصّيّةُ تحليلٍ لا خاصّيّةُ صفّ: إبقاؤها يكذب على
        # صفٍّ أُعيدت كتابتُه بمفتاحٍ منطقيٍّ صحيح (`RAG-STORAGE-ID-AS-LOGICAL-IDENTITY-01`).
        metadata.pop("chunk_id_source", None)
        metadata.setdefault("prescriptive_eligible", False)
        metadata.setdefault("content_digest", _content_digest(self.text))
        metadata.setdefault("source_class", _normalized_source_class(self.source_type, metadata))
        metadata.update(
            {
                "chunk_id": self.chunk_id,
                "tenant_id": self.tenant_id,
                "source_type": self.source_type,
                "document_id": self.document_id,
                "chunk_index": self.chunk_index,
                "total_chunks": self.total_chunks,
            }
        )
        return {"page_content": self.text, "metadata": metadata}


@dataclass(frozen=True)
class RetrievedAnnotation:
    chunk: KnowledgeChunk
    dense_score: float | None
    bm25_score: float | None
    fused_score: float
    rerank_score: float | None = None
    role: str = "hit"
    dense_rank: int | None = None
    bm25_rank: int | None = None
    fusion_method: str = "weighted_rrf"
    fusion_version: str = "weighted_rrf_v1"

    def as_annotation(self) -> dict[str, Any]:
        from shared.ai.seed_claims import seed_claim_details

        return {
            **seed_claim_details(
                {
                    **self.chunk.metadata,
                    "chunk_id": self.chunk.chunk_id,
                    "document_id": self.chunk.document_id,
                }
            ),
            "type": "rag_annotation",
            "verified": False,
            "decision_authority": "none",
            "chunk_id": self.chunk.chunk_id,
            "document_id": self.chunk.document_id,
            "tenant_id": self.chunk.tenant_id,
            # Explicit null distinguishes geometry-only chunks from legacy responses. An empty
            # stored dimension ("" or [], as global references may carry it) is no field: it
            # must stay a general reference, never an explicit field_scope_mismatch.
            "field_id": self.chunk.metadata.get("field_id") or None,
            "spatial_scope": self.chunk.metadata.get(
                "spatial_scope",
                {"field_id": self.chunk.metadata["field_id"]}
                if self.chunk.metadata.get("field_id")
                else None,
            ),
            "source_type": self.chunk.source_type,
            "source_class": self.chunk.metadata.get("source_class"),
            "publisher": self.chunk.metadata.get("publisher"),
            "source_uri": self.chunk.metadata.get("source_uri"),
            "source_revision": self.chunk.metadata.get("source_revision"),
            "content_digest": self.chunk.metadata.get("content_digest"),
            "license": self.chunk.metadata.get("license"),
            "jurisdiction": self.chunk.metadata.get("jurisdiction"),
            "language": self.chunk.metadata.get("language"),
            "evidence_level": self.chunk.metadata.get("evidence_level"),
            "page": self.chunk.metadata.get("page"),
            "section": self.chunk.metadata.get("section"),
            "text": self.chunk.text,
            "score": self.rerank_score if self.rerank_score is not None else self.fused_score,
            "role": self.role,
            # Diagnostic-only retrieval decomposition. These values never become
            # agronomic evidence or decision authority; they let live certification
            # prove that hybrid retrieval remains hybrid after a process restart.
            "retrieval": {
                "dense_score": self.dense_score,
                "bm25_score": self.bm25_score,
                "fused_score": self.fused_score,
                "rerank_score": self.rerank_score,
                "dense_rank": self.dense_rank,
                "bm25_rank": self.bm25_rank,
                "fusion_method": self.fusion_method,
                "fusion_version": self.fusion_version,
            },
        }


#: مفتاحُ مرشَّحٍ في الدمج: ``chunk_id`` منطقيّ، أو ``(chunk_id, tenant_id)`` من
#: ``HybridQdrantRetriever.retrieve`` حيث يتشارك مقطعا السائل والمرجع العامّ المعرّف.
_FusionKeyT = TypeVar("_FusionKeyT", str, tuple[str, str])


def weighted_rrf_scores(
    dense_scores: dict[_FusionKeyT, float],
    sparse_scores: dict[_FusionKeyT, float],
    *,
    dense_weight: float = 0.7,
    sparse_weight: float = 0.3,
    rank_constant: int = 60,
) -> tuple[dict[_FusionKeyT, float], dict[_FusionKeyT, int], dict[_FusionKeyT, int]]:
    """Fuse incomparable dense and BM25 results by rank.

    Raw scores remain diagnostics only.  Ties are broken by logical chunk ID so
    process restarts and provider ordering cannot move an otherwise tied result.
    Keys may be ``(chunk_id, tenant_id)`` tuples; the logical chunk ID still
    breaks ties first.
    """
    if rank_constant < 1:
        raise ValueError("rank_constant must be positive")
    if dense_weight < 0 or sparse_weight < 0 or dense_weight + sparse_weight <= 0:
        raise ValueError("fusion weights must be non-negative with a positive sum")

    dense_ranks = {
        chunk_id: rank
        for rank, (chunk_id, _score) in enumerate(
            sorted(dense_scores.items(), key=lambda item: (-item[1], item[0])), start=1
        )
    }
    sparse_ranks = {
        chunk_id: rank
        for rank, (chunk_id, _score) in enumerate(
            sorted(sparse_scores.items(), key=lambda item: (-item[1], item[0])), start=1
        )
    }
    fused: dict[_FusionKeyT, float] = {}
    for chunk_id in set(dense_ranks) | set(sparse_ranks):
        score = 0.0
        if chunk_id in dense_ranks:
            score += dense_weight / (rank_constant + dense_ranks[chunk_id])
        if chunk_id in sparse_ranks:
            score += sparse_weight / (rank_constant + sparse_ranks[chunk_id])
        fused[chunk_id] = score
    return fused, dense_ranks, sparse_ranks


def tokenize(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text or "") if t.strip()]


# سقفُ مصطلحاتِ الاستعلام في BM25: كلفةُ الترتيب ``O(وثائق × مصطلحات)``، فاستعلامٌ
# بلا حدٍّ يُحوِّل طلباً واحداً إلى حملٍ غيرِ محدود. والسقفُ أعلى بكثيرٍ من أيّ سؤالٍ
# بشريّ، فلا يمسّ ترتيبَ الاستعلامات العاديّة.
MAX_BM25_QUERY_TERMS = 128


def query_terms(query: str) -> list[str]:
    """مصطلحاتُ استعلام BM25 — ``tokenize`` مقصوصةً عند ``MAX_BM25_QUERY_TERMS``."""
    return tokenize(query)[:MAX_BM25_QUERY_TERMS]


class EmbeddingProvider(Protocol):
    def embed(self, text: str) -> list[float]: ...


class HashEmbeddingProvider:
    """Deterministic CPU embedding fallback for tests and offline dev.

    Production deployments should replace this with Ollama/OpenAI/BGE embeddings,
    but keeping this fallback prevents ingestion from failing when GPU services
    are not available in development.
    """

    def __init__(self, dimensions: int = 384) -> None:
        self.dimensions = dimensions

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dimensions
        for token in tokenize(text):
            h = int(hashlib.blake2b(token.encode("utf-8"), digest_size=8).hexdigest(), 16)
            idx = h % self.dimensions
            sign = 1.0 if (h >> 63) == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [round(v / norm, 8) for v in vec]


class OllamaEmbeddingProvider:
    """Ollama embedding provider using the same model contract as local-ai-rag.

    The vector dimension is intentionally learned from the live embedding response,
    not hard-coded.  This prevents a nominal ``EMBEDDING_DIM`` from claiming
    collection compatibility when the configured Ollama model actually emits a
    different vector space.
    """

    def __init__(self, base_url: str, model: str, timeout_s: float = 20.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self._dimensions: int | None = None

    @property
    def dimensions(self) -> int | None:
        return self._dimensions

    def embed(self, text: str) -> list[float]:
        body = json.dumps({"model": self.model, "prompt": text}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/embeddings",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:  # noqa: S310 - internal Ollama URL
            data = json.loads(resp.read().decode("utf-8"))
        vector = data.get("embedding")
        if not isinstance(vector, list) or not vector:
            raise ValueError("Ollama embedding response missing non-empty embedding")
        values = [float(x) for x in vector]
        if self._dimensions is None:
            self._dimensions = len(values)
        elif len(values) != self._dimensions:
            raise ValueError(
                f"Ollama embedding dimension changed: expected {self._dimensions}, got {len(values)}"
            )
        return values


class HttpEmbeddingProvider:
    """HTTP embedding provider for production embedding services.

    Expected response: {"embedding": [..]} or {"data":[{"embedding":[..]}]}.
    """

    def __init__(self, endpoint: str, timeout_s: float = 20.0) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout_s = timeout_s

    def embed(self, text: str) -> list[float]:
        body = json.dumps({"input": text}).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:  # noqa: S310 - endpoint is configured internally
            data = json.loads(resp.read().decode("utf-8"))
        if "embedding" in data:
            return [float(x) for x in data["embedding"]]
        if data.get("data"):
            return [float(x) for x in data["data"][0]["embedding"]]
        raise ValueError("Embedding response missing embedding vector")


ChunkIdentity = tuple[str, str]


def chunk_identity(chunk: KnowledgeChunk) -> ChunkIdentity:
    """هويّةُ المقطع الداخليّة ``(tenant_id, chunk_id)`` — **نفسُ هويّة التخزين** (R-H14).

    ``RAG-BM25-TENANT-CHUNK-IDENTITY-01``: بعد فصل نقاط Qdrant بالمستأجِر بقي الفهرسُ
    المتناثر وذاكرةُ المقاطع مفهرسَين بـ``chunk_id`` وحده: فابتلاعُ B للمقطع ``x``
    يسحب مقطعَ A ``x`` من BM25، وإعادةُ البناء ترفض المجموعةَ كلَّها حين يتشارك
    مستأجِران معرّفاً — فتسقط الجاهزيّةُ لكلّ المستأجرين.

    **الهويّةُ داخليّة فقط:** ``chunk_id`` المنطقيّ يبقى كما هو في كلّ تعليقٍ واستشهاد.
    """
    return (chunk.tenant_id, chunk.chunk_id)


#: The reference corpus and its quarantine form one uniqueness domain (D08-EXT, as narrowed
#: by the owner on 2026-11-13): a chunk_id may not be both a served global seed and a
#: quarantined one. Real tenants are each their own domain.
_REFERENCE_UNIQUENESS_DOMAIN = "__reference_corpus__"


def uniqueness_identity(chunk: KnowledgeChunk) -> ChunkIdentity:
    """Key for the rebuild's duplicate check (not for lookup: lookup stays ``chunk_identity``)."""
    tenant = chunk.tenant_id
    if tenant in (GLOBAL_REFERENCE_TENANT, SEED_QUARANTINE_TENANT):
        tenant = _REFERENCE_UNIQUENESS_DOMAIN
    return (tenant, chunk.chunk_id)


def _fusion_key(chunk: KnowledgeChunk) -> tuple[str, str]:
    """مفتاحُ الدمج والترتيب: ``(chunk_id, tenant_id)`` — المعرّفُ المنطقيّ أوّلاً.

    الهويّةُ نفسُها التي يحملها ``chunk_identity`` بترتيبٍ يُبقي كسرَ التعادل في
    ``weighted_rrf_scores`` وفي الترتيب النهائيّ بالمعرّف المنطقيّ كما كان.
    """
    return (chunk.chunk_id, chunk.tenant_id)


def matches_scope_filters(chunk: KnowledgeChunk, filters: dict[str, Any] | None) -> bool:
    """هل يجتاز المقطعُ مرشِّحاتِ النطاق؟ — **تعريفٌ واحد يُشتقّ منه كلُّ من يرشّح**.

    ``RAG-NEIGHBOR-FILTER-SCOPE-BYPASS-01``: كان هذا الشرط مكتوباً داخل
    ``BM25Index.search`` وحدَه، و``_expand_neighbors`` لا يعرفه أصلاً — فيدخل الجارُ
    بالمستند والترتيب **بلا نطاق**، ويُعيد استعلامُ ``field_id=F1`` مقطعاً من ``F2``.

    **ووضعُ نسخةٍ ثانية في موضع الجيران كان يُصلِح الحادثة ويُبقي الصنف:** شرطانِ
    متطابقانِ يُكتَبان مرّتين ينحرفان عند أوّل تعديلٍ لأحدهما، ولا يُحمِّر ذلك شيئاً.
    وهو الدرسُ المقيس في ``RAG-BM25-CROSS-TENANT-CORPUS-STATS-01``: مجموعةٌ واحدة
    يُشتقّ منها الطرفان، لا شرطان يتّفقان اليوم.

    **و``None`` ليست مُرشِّحاً:** مفتاحٌ قيمتُه ``None`` يعني «لا تُقيّد بهذا البُعد»،
    فلا يُقصي مقطعاً يفتقد المفتاح — وهي دلالةٌ قائمة يحفظها هذا الاستخراج بحرفها.
    """
    if not filters:
        return True
    for key, value in filters.items():
        # source_type is canonical on the chunk even before payload serialization.
        actual = chunk.source_type if key == "source_type" else chunk.metadata.get(key)
        if value is None or actual == value:
            continue
        if (
            chunk.tenant_id == GLOBAL_REFERENCE_TENANT
            and key in {"crop", "region", "field_id"}
            and (actual is None or actual == [])
        ):
            continue
        return False
    return True


class BM25Index:
    """فهرسٌ متناثر **إحصاءاتُه مقصورةٌ على المجموعة المرئيّة للسائل**.

    ``RAG-BM25-CROSS-TENANT-CORPUS-STATS-01``: كان ``score`` يقرأ ``n_docs``
    و``doc_freq`` و``avg_len`` **العالميّة**، و``search`` يرشّح بالمستأجِر
    **بعدها** — فترتيبُ مستأجِرٍ دالّةٌ في محتوًى لا يراه ولا يظهر له. ولا إفشاءَ
    محتوًى في ذلك، لكنّه يُبطِل أيّ قياسِ تكافؤ: الدرجةُ نفسُها تختلف بابتلاعِ
    مستأجِرٍ آخر لوثائقَ لا صلةَ لها.

    **والمجموعةُ المرئيّة صار لها تعريفٌ واحد** بعد
    ``RAG-LEGACY-DENSE-SPARSE-SCOPE-ASYMMETRY-01``: ``{tenant_id,
    GLOBAL_REFERENCE_TENANT}`` — وهي بعينها ما يرشّح عليه البحثُ الكثيف. ولهذا
    أُخِّر هذا الإصلاح خلفَ ذاك: إصلاحُ الترتيب قبل معرفة المجموعة التي يُقاس
    عليها **يُصلِح رقماً لا يُعرَف مصدره**.

    **والمرشِّحاتُ (``filters``) لا تُضيِّق الإحصاء، عمداً:** هي انتقاءٌ **داخل**
    المجموعة لا إعادةُ تعريفٍ لها. ولو حُسِب ``idf`` على المُرشَّح لصارت «ندرةُ
    المصطلح» دالّةً في مرشِّح الاستعلام نفسِه، فتتبدّل بتبدّل سؤالٍ واحد — وذلك
    أسوأُ من العطل الذي يُغلَق هنا.
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        # مفاتيحُ الوثائق ``chunk_identity`` لا ``chunk_id``: المعرّفُ المنطقيّ نفسُه
        # قد يعيش لمستأجِرَين (R-H14)، ولا يسحب ابتلاعُ أحدهما وثيقةَ الآخر.
        self.docs: dict[ChunkIdentity, KnowledgeChunk] = {}
        self.term_freqs: dict[ChunkIdentity, dict[str, int]] = {}
        self.doc_len: dict[ChunkIdentity, int] = {}
        # الإحصاءُ يُمسَك **مُبوَّباً بالمستأجِر**، والمجاميعُ تُشتقّ منه ولا
        # تُمسَك بجانبه: نسختانِ تُحدَّثان بيدَين تنحرفان، والانحرافُ صامت.
        self._tenant_doc_freq: dict[str, dict[str, int]] = {}
        self._tenant_doc_ids: dict[str, set[str]] = {}
        self._tenant_len_sum: dict[str, int] = {}

    @property
    def doc_freq(self) -> dict[str, int]:
        """جردٌ عالميٌّ **مُشتَقّ** — ولم يعد مُدخَلاً في ``score``.

        يبقى معروضاً لأنّه جردُ ابتلاعٍ مفيد (سلامةُ الرفع المُكرَّر تُقاس به)،
        لكنّه لا يدخل الترتيب: هناك ``corpus_stats`` وحدَها.
        """
        merged: dict[str, int] = {}
        for bucket in self._tenant_doc_freq.values():
            for term, df in bucket.items():
                merged[term] = merged.get(term, 0) + df
        return merged

    @property
    def avg_len(self) -> float:
        """متوسّطٌ عالميٌّ مُشتَقّ — تشخيصيٌّ لا يُرتَّب به."""
        return sum(self._tenant_len_sum.values()) / max(len(self.doc_len), 1)

    def _retract(self, key: ChunkIdentity) -> None:
        """نزعُ مساهمةِ صفٍّ من **دلوِ مستأجِرِه المسجَّل**، لا من دلوِ الوارد.

        والمستأجِرُ جزءٌ من المفتاح، فلا يُنزَع من دلوِ مستأجِرٍ إلّا صفُّه هو.
        """
        tenant_id, chunk_id = key
        previous_tf = self.term_freqs.get(key) or {}
        bucket = self._tenant_doc_freq.get(tenant_id)
        if bucket is not None:
            for term in previous_tf:
                remaining = bucket.get(term, 0) - 1
                if remaining <= 0:
                    bucket.pop(term, None)
                else:
                    bucket[term] = remaining
            if not bucket:
                self._tenant_doc_freq.pop(tenant_id, None)
        ids = self._tenant_doc_ids.get(tenant_id)
        if ids is not None:
            ids.discard(chunk_id)
            if not ids:
                self._tenant_doc_ids.pop(tenant_id, None)
        remaining_len = self._tenant_len_sum.get(tenant_id, 0) - self.doc_len.get(key, 0)
        if remaining_len > 0:
            self._tenant_len_sum[tenant_id] = remaining_len
        else:
            self._tenant_len_sum.pop(tenant_id, None)

    def add(self, chunk: KnowledgeChunk) -> None:
        # Upserts must be idempotent for sparse document frequencies.  Re-ingesting
        # an existing canonical chunk replaces its previous sparse contribution
        # instead of counting the same logical document twice.  The replacement is
        # scoped to the same tenant: another tenant's chunk with this chunk_id is a
        # different document and is never retracted here.
        key = chunk_identity(chunk)
        if key in self.docs:
            self._retract(key)

        terms = tokenize(chunk.text)
        tf: dict[str, int] = {}
        for term in terms:
            tf[term] = tf.get(term, 0) + 1
        self.docs[key] = chunk
        self.term_freqs[key] = tf
        self.doc_len[key] = len(terms)

        bucket = self._tenant_doc_freq.setdefault(chunk.tenant_id, {})
        for term in tf:
            bucket[term] = bucket.get(term, 0) + 1
        self._tenant_doc_ids.setdefault(chunk.tenant_id, set()).add(chunk.chunk_id)
        self._tenant_len_sum[chunk.tenant_id] = self._tenant_len_sum.get(chunk.tenant_id, 0) + len(
            terms
        )

    def remove(self, key: ChunkIdentity) -> None:
        """Withdraw one chunk and its contribution to its tenant's corpus statistics."""
        if key not in self.docs:
            return
        self._retract(key)
        del self.docs[key]
        self.term_freqs.pop(key, None)
        self.doc_len.pop(key, None)

    def clear(self) -> None:
        self.docs.clear()
        self.term_freqs.clear()
        self.doc_len.clear()
        self._tenant_doc_freq.clear()
        self._tenant_doc_ids.clear()
        self._tenant_len_sum.clear()

    def rebuild(self, chunks: list[KnowledgeChunk]) -> int:
        self.clear()
        for chunk in chunks:
            self.add(chunk)
        return len(self.docs)

    def __len__(self) -> int:
        return len(self.docs)

    def visible_scope(self, tenant_id: str) -> set[str]:
        """المجموعةُ المرئيّة للسائل — **مجموعةٌ واحدة يُشتقّ منها الطرفان**.

        نفسُ الشرط المكتوب في ``search`` وفي مُرشِّح البحث الكثيف. ووجودُه دالّةً
        يمنع تكرارَ ثلاثةِ تعبيراتٍ تنحرف واحدةً واحدة.
        """
        return {tenant_id, GLOBAL_REFERENCE_TENANT}

    def corpus_stats(self, tenant_id: str) -> tuple[int, dict[str, int], float]:
        """``(عددُ الوثائق، ترددُ الوثائق، متوسّطُ الطول)`` **داخل المرئيّ وحدَه**.

        و``visible_scope`` مجموعةٌ لا قائمة: سؤالُ المرجعِ العامّ عن نفسه لا
        يَعُدّ وثائقَه مرّتين.
        """
        n_docs = 0
        length_sum = 0
        doc_freq: dict[str, int] = {}
        for tenant in self.visible_scope(tenant_id):
            n_docs += len(self._tenant_doc_ids.get(tenant, ()))
            length_sum += self._tenant_len_sum.get(tenant, 0)
            for term, df in self._tenant_doc_freq.get(tenant, {}).items():
                doc_freq[term] = doc_freq.get(term, 0) + df
        return n_docs, doc_freq, (length_sum / n_docs if n_docs else 0.0)

    def score(self, query: str, chunk_id: str, *, tenant_id: str) -> float:
        """``tenant_id`` **مطلوبٌ بلا افتراض**: لا تُرتَّب وثيقةٌ دون قولِ مجموعةِ مَن.

        وافتراضُ «مستأجِرِ الوثيقة» كان سيبدو مقبولاً ويكون خاطئاً: وثيقةُ المرجع
        العامّ تُقاس داخل مجموعةِ **السائل**، فتختلف درجتُها باختلافه — وافتراضٌ
        صامتٌ كان سيُعيد العطلَ نفسَه من بابٍ آخر.

        ووثيقةٌ خارج المرئيّ تُعيد صفراً لا رقماً: خلطُ ``tf`` و``length`` من
        وثيقةٍ مع ``idf`` و``avg_len`` من مجموعةٍ لا تضمّها حسابٌ لا معنى له.

        و``chunk_id`` منطقيّ: يُحَلّ إلى وثيقةِ السائل أوّلاً ثمّ إلى المرجع العامّ،
        ولا يُحَلّ أبداً إلى وثيقةِ مستأجِرٍ آخر بالمعرّف نفسه.
        """
        for owner in (tenant_id, GLOBAL_REFERENCE_TENANT):
            key = (owner, chunk_id)
            if key in self.docs:
                return self._score_terms(query_terms(query), key, self.corpus_stats(tenant_id))
        return 0.0

    def _score_terms(
        self,
        terms: list[str],
        key: ChunkIdentity,
        stats: tuple[int, dict[str, int], float],
    ) -> float:
        """BM25 لوثيقةٍ واحدة بإحصاءاتٍ **محسوبةٍ مسبقاً** لمجموعةِ السائل.

        كان ``search`` يستدعي ``score`` لكلّ وثيقةٍ مرئيّة، و``score`` يُعيد دمجَ
        ``doc_freq`` للمجموعة كلّها في كلّ استدعاء — فاستعلامٌ واحد كلفتُه
        ``O(وثائق × مفردات)``. فتُحسَب الإحصاءاتُ مرّةً في ``search`` وتُمرَّر هنا،
        والمعادلةُ واحدةٌ للطريقين فلا تنحرف درجةُ ``search`` عن ``score``.
        """
        n_docs, doc_freq, avg_len = stats
        if n_docs == 0:
            return 0.0
        length = self.doc_len.get(key, 0) or 1
        score = 0.0
        for term in terms:
            tf = self.term_freqs.get(key, {}).get(term, 0)
            if tf == 0:
                continue
            df = doc_freq.get(term, 0)
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            denom = tf + self.k1 * (1 - self.b + self.b * length / (avg_len or 1))
            score += idf * (tf * (self.k1 + 1) / denom)
        return round(score, 6)

    def search(
        self, query: str, *, tenant_id: str, filters: dict[str, Any] | None = None, limit: int = 12
    ) -> list[tuple[KnowledgeChunk, float]]:
        filters = filters or {}
        rows: list[tuple[KnowledgeChunk, float]] = []
        visible = self.visible_scope(tenant_id)
        terms = query_terms(query)
        stats = self.corpus_stats(tenant_id)
        for key, chunk in self.docs.items():
            if chunk.tenant_id not in visible:
                continue
            if not matches_scope_filters(chunk, filters):
                continue
            s = self._score_terms(terms, key, stats)
            if s > 0:
                rows.append((chunk, s))
        return sorted(rows, key=lambda x: x[1], reverse=True)[:limit]


class DocumentRevisionError(ValueError):
    """Refusal of an ingest batch that is not one complete revision per document.

    ``code`` is the stable machine-readable reason; the message carries the detail.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class IndexingReceipt:
    """What one ingest did to one ``(tenant, document)``: the replace-document answer.

    ``chunks_withdrawn`` counts stored points of that tenant's document that are not
    part of the ingested revision and were deleted from the store. ``revision`` is the
    declared ``source_revision`` (``None`` when the source class does not carry one).
    """

    tenant_id: str
    document_id: str
    revision: str | None
    chunks_written: int
    chunks_withdrawn: int
    # True when another replica published a newer revision of the same document while
    # this one was being written: this revision was written, then withdrawn in its favour.
    superseded: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "document_id": self.document_id,
            "revision": self.revision,
            "chunks_written": self.chunks_written,
            "chunks_withdrawn": self.chunks_withdrawn,
            "superseded": self.superseded,
        }


def chunk_revision(chunk: KnowledgeChunk) -> str | None:
    """The document revision a chunk belongs to: its declared ``source_revision``."""
    return str(chunk.metadata.get("source_revision") or "").strip() or None


# A payload-root stamp (not metadata, which readers sanitise) recording when this point's
# revision was published. Every publisher writes its rows first and only then reads the
# document back: the newest publication it sees ((stamp, revision), highest wins) is kept
# and every other row of the document is withdrawn, its own included when it lost. Two
# replicas publishing at once therefore converge on one complete revision whatever the
# order of their writes and clean-ups: the newest publication's rows are never deleted
# (nobody sees anything newer), and the last publisher to read back has seen every write,
# so it removes the rest (review findings on #1582, lab receipt 1582-v2). Rows written
# before stamps existed carry none and count as older than any stamped row.
PUBLICATION_STAMP_KEY = "revision_published_ns"


def _publication_stamp() -> int:
    return time.time_ns()


def _publication_key(payload: dict[str, Any], stored: KnowledgeChunk) -> tuple[int, str]:
    value = payload.get(PUBLICATION_STAMP_KEY)
    stamp = value if isinstance(value, int) and not isinstance(value, bool) else -1
    return (stamp, chunk_revision(stored) or "")


def document_revisions(
    chunks: list[KnowledgeChunk],
) -> dict[tuple[str, str], list[KnowledgeChunk]]:
    """Group a batch by ``(tenant, document)`` and refuse what cannot replace a document.

    RAG-DOCUMENT-REVISION-WITHDRAWAL-01: an ingest *replaces* the document, so every
    stored chunk outside the batch is withdrawn. That is only sound when the batch is
    the whole revision: one revision, one ``total_chunks``, every index exactly once
    and no chunk id twice. A partial or mixed batch would withdraw live chunks or
    leave two revisions behind, so it is refused before anything is embedded or
    written.

    The reference corpus and its quarantine are grouped but not checked: the seeder
    owns their lifecycle and nothing is ever withdrawn for them here.
    """
    groups: dict[tuple[str, str], list[KnowledgeChunk]] = {}
    for chunk in chunks:
        groups.setdefault((chunk.tenant_id, chunk.document_id), []).append(chunk)
    for (tenant_id, document_id), group in groups.items():
        if tenant_id in LEGACY_POINT_ID_TENANTS:
            continue
        if len({chunk_revision(c) for c in group}) != 1:
            raise DocumentRevisionError(
                "MIXED_DOCUMENT_REVISION",
                f"document {document_id} carries more than one source_revision in one ingest",
            )
        totals = {c.total_chunks for c in group}
        indexes = sorted(c.chunk_index for c in group)
        if (
            len(totals) != 1
            or indexes != list(range(next(iter(totals))))
            or len({c.chunk_id for c in group}) != len(group)
        ):
            raise DocumentRevisionError(
                "INCOMPLETE_DOCUMENT_REVISION",
                f"document {document_id} must be ingested as one complete revision: "
                f"got chunk indexes {indexes} for total_chunks {sorted(totals)}",
            )
    return groups


class QdrantHTTPError(RuntimeError):
    """خطأ HTTP من Qdrant يحفظ **رمز الحالة** بدل دفنه في نصّ الرسالة.

    يرث ``RuntimeError`` عمداً: مستهلكون قائمون يلتقطون ``RuntimeError`` فيبقون
    عاملين بلا تعديل، بينما من يحتاج التصنيف يقرأ ``.status``.
    """

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"Qdrant HTTP {status}: {body}")
        self.status = status
        self.body = body


class CollectionProbeStatus(str, Enum):
    """نتيجة استجلاء وجود المجموعة — مصنَّفة، لا منطقيّة.

    SILENT-EXCEPTION-HANDLERS-11-01: كان ``ensure_collection`` يلتقط ``RuntimeError``
    عارياً ويُعامله «المجموعة غير موجودة»، بينما ``_request`` يطوي **كلّ** ``HTTPError``
    في ``RuntimeError`` واحد. فمفتاح API خاطئ (401) أو خدمة ساقطة (503) كانا يُقرآن
    «أنشِئ المجموعة»، فيفشل الإنشاء بخطأ ثانٍ مُربِك وقد ضاع السبب الجذريّ.
    """

    EXISTS = "exists"
    NOT_FOUND = "not_found"
    UNAUTHORIZED = "unauthorized"
    UNAVAILABLE = "unavailable"
    INVALID_RESPONSE = "invalid_response"


class QdrantHttpClient:
    def __init__(
        self,
        base_url: str,
        collection: str,
        vector_size: int = 0,
        api_key: str | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.collection = collection
        self.vector_size = vector_size
        self.api_key = api_key
        self.timeout_s = timeout_s

    def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["api-key"] = self.api_key
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:  # noqa: S310 - internal service URL
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")
            raise QdrantHTTPError(exc.code, body) from exc

    def probe_collection(self) -> CollectionProbeStatus:
        """يستجلي وجود المجموعة ويُصنّف الفشل — لا يبتلعه ولا يختزله إلى «غير موجودة»."""
        try:
            self._request("GET", f"/collections/{self.collection}")
            return CollectionProbeStatus.EXISTS
        except QdrantHTTPError as exc:
            if exc.status == 404:
                return CollectionProbeStatus.NOT_FOUND
            if exc.status in (401, 403):
                return CollectionProbeStatus.UNAUTHORIZED
            if exc.status in (408, 429) or exc.status >= 500:
                return CollectionProbeStatus.UNAVAILABLE
            return CollectionProbeStatus.INVALID_RESPONSE
        except json.JSONDecodeError:
            return CollectionProbeStatus.INVALID_RESPONSE
        except urllib.error.URLError:
            # تعذّر الوصول/مهلة شبكة — انقطاع مزوّد لا غياب مجموعة.
            return CollectionProbeStatus.UNAVAILABLE

    def collection_vector_size(self) -> int:
        """Return the live unnamed-vector size; fail closed on unsupported schemas."""
        data = self._request("GET", f"/collections/{self.collection}")
        vectors = data.get("result", {}).get("config", {}).get("params", {}).get("vectors")
        if not isinstance(vectors, dict):
            raise ValueError("Qdrant collection vectors schema missing")
        size = vectors.get("size")
        if not isinstance(size, int) or size <= 0:
            raise ValueError("Qdrant named/invalid vector schema is not supported by this contract")
        return size

    def collection_point_count(self) -> int:
        """العدد **الدقيق** عبر Count API — لا ``points_count`` من معلومات المجموعة.

        ``result.points_count`` في ``GET /collections/{c}`` **تقريبيّ بالعقد**: توثيق
        Qdrant يقول صراحةً ألّا يُعتمد عليه عدداً دقيقاً، لأنّه قد ينحرف أثناء عمل
        المُحسِّن. وكان يُستعمَل هنا سلطةً دقيقة في مسار ``readyz`` الحاجب
        (``scroll_count != count ⇒ 503``) — فينتج **رفرفةُ جاهزيّةٍ بلا فقد نقطةٍ
        واحدة**، ويبقى العطل قائماً حتّى بعد أن يصير ``skipped = 0`` وتُهاجَر كلّ نقطة.

        **ولا ارتدادَ إلى التقريبيّ عند الفشل.** ارتدادٌ «لطيف» يُعيد العيب نفسه تحت
        مسارٍ متدهور، وهو أسوأ لأنّه يظهر حين يكون النظام مضطرباً أصلاً. فتعذُّرُ
        العدّ الدقيق يعني أنّ اكتمال المجموعة **لا يمكن إثباته**، والصواب أن يُقال
        ذلك ويُفشَل مغلقاً.
        """
        data = self._request(
            "POST", f"/collections/{self.collection}/points/count", {"exact": True}
        )
        count = data.get("result", {}).get("count")
        if not isinstance(count, int) or count < 0:
            raise ValueError("Qdrant exact points count missing/invalid")
        return count

    def scroll_payloads(
        self,
        *,
        page_size: int = 256,
        max_pages: int = 10000,
        scroll_filter: dict[str, Any] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Read stored payloads deterministically for sparse-index reconstruction.

        BM25 is process memory; rebuilding it from the authoritative Qdrant payloads
        on restart prevents a silent dense-only degradation.
        """
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        rows: list[tuple[str, dict[str, Any]]] = []
        offset: Any = None
        for _ in range(max_pages):
            body: dict[str, Any] = {
                "limit": page_size,
                "with_payload": True,
                "with_vector": False,
            }
            if offset is not None:
                body["offset"] = offset
            if scroll_filter is not None:
                body["filter"] = scroll_filter
            data = self._request("POST", f"/collections/{self.collection}/points/scroll", body)
            result = data.get("result", {})
            points = result.get("points", [])
            if not isinstance(points, list):
                raise ValueError("Qdrant scroll points must be a list")
            for point in points:
                if not isinstance(point, dict) or "id" not in point:
                    raise ValueError("Qdrant scroll returned invalid point")
                payload = point.get("payload")
                if not isinstance(payload, dict):
                    raise ValueError("Qdrant scroll point missing payload")
                rows.append((str(point["id"]), payload))
            offset = result.get("next_page_offset")
            if offset is None:
                return rows
        raise RuntimeError("Qdrant scroll exceeded max_pages")

    def _tenant_payload_index_present(self) -> bool:
        data = self._request("GET", f"/collections/{self.collection}")
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, dict) or data.get("status") != "ok":
            raise ValueError("Qdrant payload schema response missing/invalid")
        schema = result.get("payload_schema")
        if not isinstance(schema, dict):
            raise ValueError("Qdrant payload schema missing/invalid")
        if "metadata.tenant_id" not in schema:
            return False
        index = schema["metadata.tenant_id"]
        if not isinstance(index, dict) or index.get("data_type") != "keyword":
            raise ValueError("Qdrant tenant payload index is not a keyword index")
        params = index.get("params")
        if params is not None and (not isinstance(params, dict) or params.get("type") != "keyword"):
            raise ValueError("Qdrant tenant payload index parameters are incompatible")
        return True

    def ensure_tenant_payload_index(self) -> None:
        """Reconcile the tenant filter's keyword index without replacing any data.

        QDRANT-TENANT-FILTER-HAS-NO-PAYLOAD-INDEX-01: existing collections need
        this too. Existing keyword options are preserved; ``is_tenant`` and
        HNSW tuning are separate optimizations, not requirements for this index.
        HTTP/network/config errors propagate; an unproved index is not success.
        """
        if self._tenant_payload_index_present():
            return
        data = self._request(
            "PUT",
            f"/collections/{self.collection}/index?wait=true",
            {"field_name": "metadata.tenant_id", "field_schema": "keyword"},
        )
        result = data.get("result") if isinstance(data, dict) else None
        if (
            not isinstance(result, dict)
            or data.get("status") != "ok"
            or result.get("status") != "completed"
        ):
            raise RuntimeError("Qdrant tenant payload index creation was not completed")
        if not self._tenant_payload_index_present():
            raise RuntimeError("Qdrant tenant payload index missing after creation")

    def ensure_collection(self, *, vector_size: int | None = None) -> None:
        """Create only on proven 404; verify vector size and reconcile tenant index.

        Called by ingest, not by search/readiness: deploying this code alone
        does not reconcile a collection that receives no subsequent ingest.
        """
        expected = int(vector_size or self.vector_size)
        if expected <= 0:
            raise ValueError("positive vector size is required to create/verify collection")
        status = self.probe_collection()
        if status is CollectionProbeStatus.EXISTS:
            actual = self.collection_vector_size()
            if actual != expected:
                raise ValueError(
                    f"Qdrant vector-size mismatch: collection={actual}, embedding={expected}"
                )
            self.ensure_tenant_payload_index()
            self.vector_size = expected
            return
        if status is not CollectionProbeStatus.NOT_FOUND:
            raise RuntimeError(
                f"Qdrant collection probe inconclusive ({status.value}) — "
                "لا تُنشأ مجموعة على أساس فشل غير مُصنَّف"
            )
        self.vector_size = expected
        self._request(
            "PUT",
            f"/collections/{self.collection}",
            {
                "vectors": {"size": expected, "distance": "Cosine"},
                "optimizers_config": {"default_segment_number": 2},
            },
        )
        self.ensure_tenant_payload_index()

    def upsert(
        self,
        chunks: list[KnowledgeChunk],
        embeddings: list[list[float]],
        *,
        published_ns: int | None = None,
    ) -> None:
        points = []
        for chunk, vector in zip(chunks, embeddings, strict=True):
            # Qdrant point IDs are uint64 or UUID.  External chunk identifiers may
            # be arbitrary strings, so derive a stable UUID while retaining the
            # original chunk_id in metadata.  The projection lives in one place —
            # every other reader imports it instead of restating the formula.
            point_id = canonical_storage_point_id(chunk.chunk_id, tenant_id=chunk.tenant_id)
            payload = chunk.payload
            if published_ns is not None:
                payload = {**payload, PUBLICATION_STAMP_KEY: published_ns}
            points.append({"id": point_id, "vector": vector, "payload": payload})
        self._request("PUT", f"/collections/{self.collection}/points?wait=true", {"points": points})

    def withdraw_document_points(
        self,
        *,
        tenant_id: str,
        document_id: str,
        keep_point_ids: set[str],
    ) -> list[str]:
        """Delete the stored points of one tenant's document that are not in ``keep``.

        RAG-DOCUMENT-REVISION-WITHDRAWAL-01. Returns the withdrawn point ids.

        Tenant isolation is decided here, on each row's own payload, not by the store:
        the filter only narrows the read. A point is deleted only when the parser the
        reader uses (``KnowledgeChunk.from_payload``) attributes it to this tenant and
        this document, and the delete is by explicit id, never a bare filter. Using the
        reader's parser keeps both sides on one definition of "this document": a legacy
        row (tenant at the payload root, document derived from the file name) that the
        reader serves as part of the document is withdrawn with it, and a row the
        reader rejects is left alone. The reference corpus and its quarantine are
        refused outright: the seeder owns them and no tenant ingest may remove them.
        """
        rows = self._document_rows(tenant_id, document_id)
        stale = [point_id for point_id, _ in rows if point_id not in keep_point_ids]
        self._delete_points(stale)
        return stale

    def settle_document_publications(
        self, *, tenant_id: str, document_id: str
    ) -> tuple[list[str], tuple[int, str] | None]:
        """Keep the newest publication of one tenant's document; withdraw every other row.

        The read-back after a write (see ``PUBLICATION_STAMP_KEY``): the rows of the newest
        publication (``_publication_key``) are kept and every other row of the document is
        withdrawn, the caller's own included when another replica published a newer
        revision meanwhile. Returns the withdrawn ids and the newest publication seen, so
        the caller decides whether it lost from the winner itself, not from which request
        happened to delete its rows. Same tenant and document rules as
        ``withdraw_document_points``.
        """
        rows = self._document_rows(tenant_id, document_id)
        newest = max((key for _, key in rows), default=None)
        stale = [point_id for point_id, key in rows if key != newest]
        self._delete_points(stale)
        return stale, newest

    def _delete_points(self, point_ids: list[str]) -> None:
        if point_ids:
            self._request(
                "POST",
                f"/collections/{self.collection}/points/delete?wait=true",
                {"points": point_ids},
            )

    def _document_rows(self, tenant_id: str, document_id: str) -> list[tuple[str, tuple[int, str]]]:
        tenant = str(tenant_id or "").strip()
        document = str(document_id or "").strip()
        if not tenant or not document:
            raise ValueError("tenant_id and document_id are required to withdraw a document")
        if tenant in LEGACY_POINT_ID_TENANTS:
            raise ValueError("the reference corpus is never withdrawn by a document ingest")
        rows = self.scroll_payloads(
            scroll_filter={
                "should": [
                    {"key": "metadata.tenant_id", "match": {"value": tenant}},
                    {"key": "tenant_id", "match": {"value": tenant}},
                ]
            }
        )
        mine: list[tuple[str, tuple[int, str]]] = []
        for point_id, payload in rows:
            try:
                stored = KnowledgeChunk.from_payload(payload, fallback_id=point_id)
            except (TypeError, ValueError):
                continue
            if stored.tenant_id == tenant and stored.document_id == document:
                mine.append((point_id, _publication_key(payload, stored)))
        return mine

    def search(
        self,
        vector: list[float],
        *,
        tenant_id: str,
        filters: dict[str, Any] | None = None,
        limit: int = 12,
    ) -> list[tuple[str, float, dict[str, Any]]]:
        must = []
        for key, value in (filters or {}).items():
            if value is not None:
                exact = {"key": f"metadata.{key}", "match": {"value": value}}
                if key in {"crop", "region", "field_id"}:
                    # A general reference may lack a local scope dimension. Explicit
                    # mismatches still fail, and tenant records never get this exception.
                    must.append(
                        {
                            "should": [
                                exact,
                                {
                                    "must": [
                                        {
                                            "key": "metadata.tenant_id",
                                            "match": {"value": GLOBAL_REFERENCE_TENANT},
                                        },
                                        {
                                            "should": [
                                                {"is_empty": {"key": f"metadata.{key}"}},
                                                {"is_null": {"key": f"metadata.{key}"}},
                                            ]
                                        },
                                    ]
                                },
                            ]
                        }
                    )
                else:
                    must.append(exact)
        tenant_scope = {
            "key": "metadata.tenant_id",
            "match": {"any": [tenant_id, GLOBAL_REFERENCE_TENANT]},
        }
        response = self._request(
            "POST",
            f"/collections/{self.collection}/points/search",
            {
                "vector": vector,
                "limit": limit,
                "with_payload": True,
                "filter": {"must": [tenant_scope, *must]},
            },
        )
        return [
            (str(row["id"]), float(row.get("score", 0.0)), row.get("payload", {}))
            for row in response.get("result", [])
        ]


class HybridQdrantRetriever:
    def __init__(
        self,
        qdrant: QdrantHttpClient,
        embeddings: EmbeddingProvider | None = None,
        bm25: BM25Index | None = None,
        *,
        retrieval_profile=None,
    ) -> None:
        if retrieval_profile is None and getattr(qdrant, "collection", "").startswith(
            "sahool_rag_reindex_"
        ):
            raise RetrievalAdmissionError(
                "shadow collection requires an explicit serving profile manifest; legacy encoder refused"
            )
        self.qdrant = qdrant
        self.embeddings = embeddings or HashEmbeddingProvider(qdrant.vector_size)
        self.bm25 = bm25 or BM25Index()
        # مفهرسٌ بـ``chunk_identity``: ``chunk_id`` نفسه قد يعيش لمستأجِرَين (R-H14).
        self._chunks: dict[ChunkIdentity, KnowledgeChunk] = {}
        self.retrieval_profile = retrieval_profile

    def ingest(self, chunks: list[KnowledgeChunk]) -> int:
        """Chunks written by ``ingest_documents`` — the same replace-document contract."""
        return sum(receipt.chunks_written for receipt in self.ingest_documents(chunks))

    def ingest_documents(self, chunks: list[KnowledgeChunk]) -> list[IndexingReceipt]:
        """Replace each ``(tenant, document)`` in the batch by the revision it carries.

        RAG-DOCUMENT-REVISION-WITHDRAWAL-01: the writer only upserted the incoming
        point ids. ``chunk_id`` includes the text, so an edited file produced new ids
        and the chunks of the earlier revision — and the surplus ones of a shorter
        file — stayed in the store, in BM25 and in neighbour expansion.

        The new revision is written first and the rest of the document is withdrawn
        after it: a rejected write leaves the previous revision whole, and a failed
        withdrawal raises, so no receipt is ever issued for a document that still
        has two revisions. Re-ingesting the same revision writes the same ids and
        withdraws nothing.
        """
        if self.retrieval_profile is not None:
            raise RetrievalAdmissionError(
                "versioned collection is immutable; prepare a new complete reindex"
            )
        documents = document_revisions(chunks)
        vectors = [self.embeddings.embed(chunk.text) for chunk in chunks]
        if not vectors:
            return []
        dimensions = {len(v) for v in vectors}
        if len(dimensions) != 1:
            raise ValueError(f"embedding dimension drift within ingest batch: {sorted(dimensions)}")
        # Persist first. A failed Qdrant write must not leave a process-local BM25
        # index claiming data exists when the authoritative vector store rejected it.
        self.qdrant.ensure_collection(vector_size=next(iter(dimensions)))
        published_ns = _publication_stamp()
        self.qdrant.upsert(chunks, vectors, published_ns=published_ns)
        receipts = []
        lost: set[tuple[str, str]] = set()
        for (tenant_id, document_id), group in documents.items():
            withdrawn: list[str] = []
            newest: tuple[int, str] | None = None
            own = {canonical_storage_point_id(c.chunk_id, tenant_id=tenant_id) for c in group}
            if tenant_id not in LEGACY_POINT_ID_TENANTS:
                withdrawn, newest = self.qdrant.settle_document_publications(
                    tenant_id=tenant_id, document_id=document_id
                )
            # Lost when the read-back saw a newer publication than this one, whichever
            # request deleted this one's rows (review on #1582).
            superseded = newest is not None and newest != (
                published_ns,
                chunk_revision(group[0]) or "",
            )
            if superseded:
                lost.add((tenant_id, document_id))
            receipts.append(
                IndexingReceipt(
                    tenant_id=tenant_id,
                    document_id=document_id,
                    revision=chunk_revision(group[0]),
                    chunks_written=len(group),
                    chunks_withdrawn=len(set(withdrawn) - own),
                    superseded=superseded,
                )
            )
        # The store is settled; only now does process memory follow it.
        incoming = {chunk_identity(chunk) for chunk in chunks}

        def superseded(known: dict[ChunkIdentity, KnowledgeChunk]) -> list[ChunkIdentity]:
            return [
                key
                for key, chunk in known.items()
                if key not in incoming
                and chunk.tenant_id not in LEGACY_POINT_ID_TENANTS
                and (chunk.tenant_id, chunk.document_id) in documents
            ]

        for key in superseded(self._chunks):
            del self._chunks[key]
        for key in superseded(self.bm25.docs):
            self.bm25.remove(key)
        for chunk in chunks:
            # A revision that lost to a newer publication is gone from the store; the
            # sparse index must not keep serving it.
            if (chunk.tenant_id, chunk.document_id) in lost:
                continue
            self.bm25.add(chunk)
            self._chunks[chunk_identity(chunk)] = chunk
        return receipts

    def rebuild_sparse_index(self) -> dict[str, Any]:
        """Reconstruct BM25 and the logical chunk cache from Qdrant payloads.

        **التوصيفُ `Any` لأنّ التقرير مركَّبٌ فعلاً، وكان `dict[str, int]` كاذباً
        قبل D09 أصلاً:** `skipped_by_reason` و`skipped_samples` و`skipped_missing_fields`
        كلُّها غيرُ أعداد على `a1f5da7f`. وD09 وسّع الكذبةَ بحقلين آخرين
        (`noncanonical_serving_samples` قائمة، و`corpus_identity` كائن) — أمسكها
        مراجعٌ آليّ على #885. وتوصيفٌ يَعِد بأعدادٍ فقط يُغري قارئاً لاحقاً بجمعٍ
        أو مقارنةٍ على قيمةٍ ليست عدداً، ويُعطِّل الفحصَ الساكن حيث يلزم أكثر.
        """
        payload_rows = (
            self.retrieval_profile.read_rows(self.qdrant)
            if self.retrieval_profile
            else self.qdrant.scroll_payloads()
        )
        if self.retrieval_profile is not None:
            self.retrieval_profile.validate_encoder(self.qdrant, self.embeddings)
            self.retrieval_profile.validate_rows(payload_rows)
            self.retrieval_profile.validate_vectors(self.qdrant)
        elif any(p.get("metadata", {}).get("document_embedding_prefix") for _, p in payload_rows):
            raise RetrievalAdmissionError("prefixed collection cannot use the legacy query encoder")
        chunks: list[KnowledgeChunk] = []
        skipped = 0
        by_reason: dict[str, int] = {}
        samples: dict[str, list[str]] = {}
        missing_fields: dict[str, int] = {}
        # D09 — قياسٌ لا تصفية. يُعدُّ الصفُّ النشطُ الذي يقبله المحلّل ولا يحمل
        # الشكلَ القانونيّ، وتُقرأ هذه الأعدادُ في مسار الجاهزيّة وحده.
        noncanonical_serving = 0
        noncanonical_samples: list[str] = []
        seen: set[ChunkIdentity] = set()
        for point_id, payload in payload_rows:
            try:
                chunk = KnowledgeChunk.from_payload(payload, fallback_id=point_id)
            except (TypeError, ValueError):
                skipped += 1
                verdict = classify_rejection(payload, fallback_id=point_id)
                reason, absent = verdict if verdict else ("OTHER_SCHEMA_ERROR", ())
                by_reason[reason] = by_reason.get(reason, 0) + 1
                bucket = samples.setdefault(reason, [])
                # سقفٌ صغير بالقصد: التقرير يُشخّص صنفاً ولا يصير جرداً ثانياً،
                # ولا يحمل نصّ المقطع — مُعرِّفاتٌ وأسماءُ حقولٍ فقط.
                if len(bucket) < _SKIPPED_SAMPLE_CAP:
                    bucket.append(str(point_id))
                for key in absent:
                    missing_fields[key] = missing_fields.get(key, 0) + 1
                continue
            # التكرارُ هو المستأجِرُ نفسُه والـchunk_id نفسُه في نقطتين — يُرفَض كما كان.
            # أمّا مستأجِران بالـchunk_id نفسه فوثيقتان مشروعتان (R-H14)، ورفضُهما كان
            # يُسقِط إعادةَ البناء والجاهزيّةَ لكلّ مستأجِر.
            # Owner ruling (2026-11-13, hybrid, narrowing D08-EXT): uniqueness is per tenant,
            # but the global reference corpus and __seed_quarantine__ stay ONE domain, so the
            # duplicated-seed incident D08-EXT ruled on (a global seed also in quarantine)
            # still fails the rebuild closed.
            identity = uniqueness_identity(chunk)
            if identity in seen:
                raise ValueError(
                    "duplicate canonical chunk_id in Qdrant: "
                    f"{chunk.chunk_id} (tenant {chunk.tenant_id})"
                )
            seen.add(identity)
            chunks.append(chunk)
            # **يُعَدُّ ولا يُحذَف.** الحجرُ المُعلَن ليس انحرافاً — هو مُعلَنٌ غيرُ
            # خادمٍ بالقصد. والصفُّ النشطُ غيرُ القانونيّ يُعَدّ ويُعيَّن، ويبقى
            # في `chunks` وفي BM25 كما هو؛ الحكمُ عليه في الجاهزيّة لا هنا.
            if chunk.tenant_id != SEED_QUARANTINE_TENANT and not canonical_storage_shape(payload):
                noncanonical_serving += 1
                if len(noncanonical_samples) < _SKIPPED_SAMPLE_CAP:
                    noncanonical_samples.append(str(point_id))
        self._chunks = {chunk_identity(chunk): chunk for chunk in chunks}
        loaded = self.bm25.rebuild(chunks)
        serving_counts: dict[str, int] = {}
        for chunk in chunks:
            if chunk.tenant_id != SEED_QUARANTINE_TENANT and chunk.text.strip():
                serving_counts[chunk.tenant_id] = serving_counts.get(chunk.tenant_id, 0) + 1
        return {
            "total_points": len(payload_rows),
            "loaded_chunks": loaded,
            "skipped_points": skipped,
            "skipped_by_reason": dict(sorted(by_reason.items())),
            "skipped_samples": {k: sorted(v) for k, v in sorted(samples.items())},
            "skipped_missing_fields": dict(sorted(missing_fields.items())),
            "noncanonical_serving_points": noncanonical_serving,
            "noncanonical_serving_samples": sorted(noncanonical_samples),
            "corpus_identity": corpus_identity(payload_rows),
            "payload_snapshot_digest": payload_snapshot_digest(payload_rows),
            "serving_chunks_by_tenant": serving_counts,
        }

    def retrieve(
        self,
        query: str,
        *,
        tenant_id: str,
        filters: dict[str, Any] | None = None,
        top_k_initial: int = 12,
        final_k: int = 5,
    ) -> list[RetrievedAnnotation]:
        if self.retrieval_profile is not None:
            self.retrieval_profile.validate_encoder(self.qdrant, self.embeddings)
            self.retrieval_profile.validate_rows(self.retrieval_profile.read_rows(self.qdrant))
            self.retrieval_profile.validate_vectors(self.qdrant)
        query_vector = self.embeddings.embed(
            ("search_query: " if self.retrieval_profile else "") + query
        )
        if self.retrieval_profile is not None:
            self.retrieval_profile.validate_encoder(self.qdrant, self.embeddings)
        if self.retrieval_profile is not None and (
            len(query_vector) != 768
            or not all(math.isfinite(v) for v in query_vector)
            or not any(query_vector)
        ):
            raise RetrievalAdmissionError("profile embedding dimension mismatch")
        dense_rows = self.qdrant.search(
            query_vector, tenant_id=tenant_id, filters=filters, limit=top_k_initial
        )
        # Qdrant returns storage UUIDs. Fusion MUST use the canonical logical
        # ``metadata.chunk_id`` or dense and sparse scores for the same chunk split
        # into two candidates.
        # R-H14: المرشَّحون يُحَلّون من صفوف **هذا الطلب** المرئيّة للسائل لا من
        # ``self._chunks`` المشترك المفهرس بـ``chunk_id`` وحده: بعد فصل مُعرِّفات التخزين
        # بالمستأجِر صار ``chunk_id`` نفسه يعيش لمستأجِرَين، فكان مرشَّحٌ متناثر لـB يُحَلّ
        # إلى نصّ A الذي كتبه استرجاعُ A الكثيف في الذاكرة المشتركة.
        # RAG-BM25-TENANT-CHUNK-IDENTITY-01: ومفتاحُ الدمج ``(chunk_id, tenant_id)`` لا
        # ``chunk_id`` وحده — مقطعُ السائل ومقطعُ المرجع العامّ بالمعرّف نفسه كلاهما
        # مرئيّ، وكان الدمجُ يطويهما في مرشَّحٍ واحد يُسقِط أحدهما ويخلط درجتَيهما.
        # والترتيبُ ``chunk_id`` أوّلاً ليبقى كسرُ التعادل بالمعرّف المنطقيّ كما كان.
        visible: dict[tuple[str, str], KnowledgeChunk] = {}
        dense_map: dict[tuple[str, str], float] = {}
        for point_id, score, payload in dense_rows:
            if self.retrieval_profile is not None:
                self.retrieval_profile.validate_payload(payload)
            elif payload.get("metadata", {}).get("document_embedding_prefix"):
                raise RetrievalAdmissionError(
                    "prefixed collection cannot use the legacy query encoder"
                )
            try:
                chunk = KnowledgeChunk.from_payload(payload, fallback_id=point_id)
            except (TypeError, ValueError):
                continue
            if chunk.tenant_id not in {tenant_id, GLOBAL_REFERENCE_TENANT}:
                continue
            # A vector-store match can include multi-valued dimensions. Apply the
            # same scope as BM25 and neighbors before caching or assigning ranks.
            if not matches_scope_filters(chunk, filters):
                continue
            self._chunks[chunk_identity(chunk)] = chunk
            fkey = _fusion_key(chunk)
            visible[fkey] = chunk
            dense_map[fkey] = max(score, dense_map.get(fkey, float("-inf")))
        sparse_rows = self.bm25.search(
            query, tenant_id=tenant_id, filters=filters, limit=top_k_initial
        )
        sparse_map: dict[tuple[str, str], float] = {
            _fusion_key(chunk): score for chunk, score in sparse_rows
        }
        for chunk, _score in sparse_rows:
            visible.setdefault(_fusion_key(chunk), chunk)
        fused_scores, dense_ranks, sparse_ranks = weighted_rrf_scores(
            dense_map,
            sparse_map,
            dense_weight=0.1 if self.retrieval_profile else 0.7,
            sparse_weight=0.9 if self.retrieval_profile else 0.3,
        )
        candidates = set(fused_scores)
        fused: list[RetrievedAnnotation] = []
        for cid in candidates:
            chunk = visible.get(cid)
            if chunk is None or chunk.tenant_id not in {tenant_id, GLOBAL_REFERENCE_TENANT}:
                continue
            dense = dense_map.get(cid)
            sparse = sparse_map.get(cid)
            fused.append(
                RetrievedAnnotation(
                    chunk,
                    dense,
                    sparse,
                    fused_scores[cid],
                    dense_rank=dense_ranks.get(cid),
                    bm25_rank=sparse_ranks.get(cid),
                )
            )
        expanded = self._expand_neighbors(
            sorted(fused, key=lambda r: (-r.fused_score, *_fusion_key(r.chunk)))[:top_k_initial],
            filters=filters,
        )
        reranked = self._rerank(query, expanded)
        return reranked[:final_k]

    def _expand_neighbors(
        self, hits: list[RetrievedAnnotation], *, filters: dict[str, Any] | None = None
    ) -> list[RetrievedAnnotation]:
        """يُدخِل الجارَ المتاخم — **بعد إعادة تطبيق مرشِّحات النطاق عليه**.

        ``RAG-NEIGHBOR-FILTER-SCOPE-BYPASS-01``: كان الجارُ يدخل بالمستند والترتيب
        وحدَهما، فيُعيد استعلامُ ``field_id=F1`` مقطعاً من ``F2``. والمرشِّحُ يُطبَّق
        على الكثيف والمتناثر ثمّ **يُتجاوَز في آخر خطوةٍ تُضيف صفوفاً**.

        **وحدُّه مقيسٌ ولا يُوسَّع فوقه:** ``by_doc_idx`` مفتاحُه يحمل ``tenant_id``،
        **فعزلُ المستأجِر كان محفوظاً ولا يزال**. المتجاوَزُ مرشِّحاتُ النطاق وحدها
        — عطلُ دقّةٍ لا خرقُ عزل، وتصنيفُه خرقاً كان سيرفعه فوق أولويّته.

        **و``filters`` كلمةٌ مفتاحيّةٌ بلا افتراضٍ صامت:** الافتراضيُّ ``None`` يعني
        «بلا تقييد» وهو الصواب لمن يستدعيه بلا نطاق (المِسبار، والاختبارات)، بينما
        ``retrieve`` يُمرِّر نطاقَه صراحةً — فلا يُخفي التوقيعُ أنّ للنطاق معنًى هنا.
        """
        out = list(hits)
        seen = {chunk_identity(h.chunk) for h in out}
        # RAG-DOCUMENT-REVISION-WITHDRAWAL-01: the key carries the revision. Index N of
        # one revision is not the neighbour of index N-1 of another.
        by_doc_idx = {
            (c.tenant_id, c.document_id, chunk_revision(c), c.chunk_index): c
            for c in self._chunks.values()
        }
        for hit in hits:
            hit_revision = chunk_revision(hit.chunk)
            for idx in (hit.chunk.chunk_index - 1, hit.chunk.chunk_index + 1):
                neighbor = by_doc_idx.get(
                    (hit.chunk.tenant_id, hit.chunk.document_id, hit_revision, idx)
                )
                if neighbor is None or chunk_identity(neighbor) in seen:
                    continue
                if not matches_scope_filters(neighbor, filters):
                    continue
                seen.add(chunk_identity(neighbor))
                # REPORT3-RAG-08-01: neither leg scored the neighbour, so its
                # dense/BM25 scores are absent (None), not a measured 0.0.
                out.append(
                    RetrievedAnnotation(
                        neighbor, None, None, hit.fused_score * 0.65, role="neighbor"
                    )
                )
        return out

    def _rerank(self, query: str, rows: list[RetrievedAnnotation]) -> list[RetrievedAnnotation]:
        terms = set(tokenize(query))
        scored: list[tuple[int, RetrievedAnnotation]] = []
        for row in rows:
            overlap = sum(1 for t in terms if t in row.chunk.text.lower())
            # Pure lexicographic tie-breaker: preserve full-precision fused_score order
            # across all RRF weights and ranks, breaking only exact fused_score ties by
            # lexical overlap and then stable chunk identity.
            scored.append(
                (
                    overlap,
                    RetrievedAnnotation(
                        chunk=row.chunk,
                        dense_score=row.dense_score,
                        bm25_score=row.bm25_score,
                        fused_score=row.fused_score,
                        rerank_score=round(row.fused_score, 6),
                        role=row.role,
                        dense_rank=row.dense_rank,
                        bm25_rank=row.bm25_rank,
                        fusion_method=row.fusion_method,
                        fusion_version=row.fusion_version,
                    ),
                )
            )
        scored.sort(
            key=lambda item: (
                -item[1].fused_score,
                -item[0],
                *_fusion_key(item[1].chunk),
            ),
        )
        return [item[1] for item in scored]
