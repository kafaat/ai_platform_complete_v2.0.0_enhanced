from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import math
import os
import re
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from shared.ai.advice_audit_receipt import FIELD_DIGEST_KEY
from shared.ai.structured_advisory import (
    MAX_ADVICE_EVIDENCE_IDS,
    AdvisoryRejected,
    confirmed_fact_answer,
    fact_catalog,
    model_selection_context,
    parse_model_output,
)
from shared.ai.structured_advisory import (
    SCHEMA as ADVISORY_SCHEMA,
)
from shared.ai.structured_advisory import (
    digest as advisory_digest,
)
from shared.contracts.soil.reclamation_evidence import verified_reclamation
from shared.security.tenant_assertion_headers import (
    TenantAssertionError,
    tenant_assertion_headers,
)
from shared.security.trusted_tenant import (
    TrustedTenantError,
    resolve_trusted_tenant,
    service_token_ok,
)

from . import (
    advisory_contract,
    ai_generation,
    harness_transparency,
    observation_context,
    policy_envelope,
    runtime_evidence,
    tool_governance,
    tool_loop,
)
from .approval_receipts import HeldApprovals, _receipt_refusal, owner_receipt_id
from .decision_contracts import (
    EvidenceItem,
    EvidenceStrength,
    assert_no_decision_keys,
    compose_confidence,
)
from .field_boundary_ai import propose_boundaries
from .field_measurements import acquisition_day as _acquisition_day
from .field_measurements import index_day
from .productivity_zones import propose_productivity_zones, with_proposed_outlines
from .soil_sampling_planner import plan_copies_for_platform, plan_soil_sampling
from .tenant_policies import build_store_from_env, normalize_policy
from .vra_prescription_engine import generate_vra_prescription

# Runtime evidence/advisory policy is intentionally colocated with evidence execution.
TENANT_POLICY = build_store_from_env()

RAG_BASE_URL = os.getenv("RAG_BASE_URL", "http://sahool-rag-retrieval:8000")
KNOWLEDGE_GRAPH_URL = os.getenv("KNOWLEDGE_GRAPH_URL", "http://sahool-knowledge-graph:8000")
PLATFORM_URL = os.getenv("PLATFORM_URL", "http://sahool-platform:8000")

logger = logging.getLogger("ai_agronomist.evidence_runtime")

# The web and Flutter clients and both gateway configurations allow 120 seconds.
_ADVISOR_REQUEST_TIMEOUT_SECONDS = 110.0
_EXTENDED_AUDIT_TIMEOUT_SECONDS = 35.0


def _remaining_seconds(deadline: float, cap: float) -> float:
    return min(cap, deadline - asyncio.get_running_loop().time())


# S2 — صيغة معرّف الحقل القانونيّة (``fields.field_id VARCHAR(50)``: ``fld_<hex>`` أو UUID).
# كان المعرّف يُحقَن خاماً في مسارٍ داخليّ يحمل رمز الخدمة، فـ``../../x#`` يبلغ مسارات
# داخليّة أخرى. الفارغ مقبول = «بلا حقل». The canonical field-id shape; anything else is rejected.
FIELD_ID_PATTERN = r"^[A-Za-z0-9_-]{0,50}$"
_FIELD_ID_RE = re.compile(FIELD_ID_PATTERN)
# المقطع يُرمَّز دائماً (quote safe="") — دفاعٌ ثانٍ إن تجاوز معرّفٌ التحقّق.
_FIELD_STATE_PATH = "/internal/fields/{field_id}/state"


def is_canonical_field_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and bool(_FIELD_ID_RE.fullmatch(value))


def _upstream_unavailable(reason: str, **log_fields: Any) -> dict[str, Any]:
    """Generic, caller-safe failure: neither the caller nor the log sees an upstream body.

    Lab receipt for #1471: the log carried ``resp.text`` and ``repr(exc)`` (a credentialed URL in
    a ConnectError). Only the reason, the HTTP status, the exception type and the correlation
    id are logged now, as ``_dependency_http_failure`` does for KG/RAG.

    S2 — كان جسم خطأ المنصّة (``resp.text``) ونصّ الاستثناء يُعادان للمتّصل عبر 502؛
    الآن يُسجَّلان خادميّاً مع معرّف ارتباط، والمتّصل يرى المعرّف وحده.
    """
    correlation_id = uuid.uuid4().hex
    logger.warning(
        "canonical field state unavailable reason=%s correlation_id=%s %s",
        reason,
        correlation_id,
        log_fields,
    )
    return {"status": "unavailable", "reason": reason, "correlation_id": correlation_id}


def _dependency_http_failure(dependency: str, upstream_status: int) -> HTTPException:
    """Return a caller-safe 502 without reflecting internal KG/RAG HTTP response bodies.

    A correlation ID ties the client error to the server's status-only log entry.
    Neither upstream payloads, credentials nor farmer questions are logged.
    """
    correlation_id = uuid.uuid4().hex
    logger.warning(
        "advisory upstream HTTP error dependency=%s upstream_status=%s correlation_id=%s",
        dependency,
        upstream_status,
        correlation_id,
    )
    return HTTPException(
        502,
        {
            "dependency": dependency,
            "reason_code": "advisory_dependency_unavailable",
            "message_ar": "تعذّر جلب أدلة المستشار؛ أعد المحاولة لاحقاً.",
            "correlation_id": correlation_id,
        },
    )


AGENT_TOKEN = os.getenv("SAHOOL_AGENT_TOKEN", "")
# W0-05: the platform's internal routes also need a tenant assertion signed with this key for
# the tenant this runtime verified (resolve_trusted_tenant), not only the shared service token.
PLATFORM_ASSERTION_SERVICE = "ai_agronomist"


def _platform_tenant_headers(tenant_id: str, method: str, path: str) -> dict[str, str] | None:
    """Signed tenant headers for a platform internal call, or None when no key is configured."""
    key = os.getenv("PLATFORM_TENANT_ASSERTION_KEY", "")
    if not key:
        return None
    try:
        headers = tenant_assertion_headers(
            key=key,
            key_id=os.getenv("PLATFORM_TENANT_ASSERTION_KEY_ID", "current"),
            service=PLATFORM_ASSERTION_SERVICE,
            tenant_id=tenant_id,
            method=method,
            path=path,
        )
    except TenantAssertionError:
        return None
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        # Send W3C trace context only on signed owner calls. Never forward baggage.
        TraceContextTextMapPropagator().inject(headers)
    return headers


def _hop_tenant_headers(
    key_env: str, dependency: str, tenant_id: str, method: str, path: str
) -> dict[str, str]:
    """Signed tenant headers for one call to ``dependency`` (F180-N06, ADR-0053).

    No key configured: the bare tenant header, which the receiver accepts only in development.
    A configured key that cannot sign fails the call instead of sending it unsigned."""
    key = os.getenv(key_env, "")
    if not key:
        return {"X-Tenant-Id": tenant_id}
    try:
        return tenant_assertion_headers(
            key=key,
            key_id=os.getenv(f"{key_env}_ID", "current"),
            service=PLATFORM_ASSERTION_SERVICE,
            tenant_id=tenant_id,
            method=method,
            path=path,
        )
    except TenantAssertionError:
        raise _dependency_http_failure(dependency, 503) from None


# W0-02 (knowledge-1/x-4): rag-retrieval answers 424 TENANT_CORPUS_EMPTY when the tenant
# has no readable corpus, and 503 when retrieval is unavailable. Neither is a reason to
# fail the whole advisory request: like the KG path, the answer degrades to field-state
# evidence and *declares* ``rag_available: false`` so "RAG absent" never reads as "RAG
# found nothing". Every other status (auth/tenant refusals, 500, 502...) still fails as 502.
_RAG_DEGRADABLE_STATUSES = frozenset({424, 503})
# Only these upstream codes are echoed; anything else (raw bodies, stack text) is never
# reflected and is replaced by a status-derived code.
_RAG_UNAVAILABLE_REASON_CODES = frozenset(
    {"TENANT_CORPUS_EMPTY", "RAG_CORPUS_UNINITIALIZED", "rag_retrieval_unavailable"}
)


def _rag_unavailable(resp: httpx.Response) -> dict[str, Any]:
    """Caller-safe degradation record for a degradable rag-retrieval status."""
    try:
        detail = resp.json().get("detail")
    except Exception:  # noqa: BLE001 — non-JSON upstream body is never reflected
        detail = None
    code = detail.get("code") if isinstance(detail, dict) else detail
    reason_code = (
        code
        if isinstance(code, str) and code in _RAG_UNAVAILABLE_REASON_CODES
        else f"rag_upstream_http_{resp.status_code}"
    )
    correlation_id = uuid.uuid4().hex
    logger.warning(
        "advisory rag-retrieval degraded upstream_status=%s reason_code=%s correlation_id=%s",
        resp.status_code,
        reason_code,
        correlation_id,
    )
    return {
        "available": False,
        "reason_code": reason_code,
        "upstream_status": resp.status_code,
        "correlation_id": correlation_id,
    }


@asynccontextmanager
async def _dependency_boundary(dependency: str, timeout_s: float):
    """Bound the whole retrieval hop and retain its identity on transport failure."""
    try:
        if timeout_s <= 0:
            raise TimeoutError
        async with asyncio.timeout(timeout_s):
            yield
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise HTTPException(
            504,
            {
                "dependency": dependency,
                "reason_code": "advisory_dependency_timeout",
                "message_ar": "انتهت مهلة جلب أدلة المستشار؛ أعد المحاولة لاحقاً.",
            },
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            502,
            {
                "dependency": dependency,
                "reason_code": "advisory_dependency_unavailable",
                "message_ar": "تعذّر جلب أدلة المستشار؛ أعد المحاولة لاحقاً.",
            },
        ) from exc


async def _fetch_canonical_field_state(
    client: httpx.AsyncClient,
    *,
    tenant_id: str,
    field_id: str | None,
    actor_headers: dict[str, str] | None = None,
    projection_read_only: bool = False,
) -> dict[str, Any] | None:
    """Fetch CanonicalFieldState from sahool-platform through the internal S2S endpoint.

    This runtime is evidence-only. The field state is included as context and evidence; final decision
    authority remains with field_intelligence_coordinator and guardrails.
    """
    if not field_id:
        return None
    # S2 — دفاعٌ في العمق: لا يُرسَل رمز الخدمة إلى مسارٍ بُني من معرّفٍ غير قانونيّ.
    if not is_canonical_field_id(field_id):
        return {"status": "unavailable", "reason": "invalid_field_id"}
    if not AGENT_TOKEN:
        return {"status": "unavailable", "reason": "SAHOOL_AGENT_TOKEN not configured"}
    path = _FIELD_STATE_PATH.format(field_id=quote(field_id, safe=""))
    signed = _platform_tenant_headers(tenant_id, "GET", path)
    if signed is None:
        return {"status": "unavailable", "reason": "PLATFORM_TENANT_ASSERTION_KEY not configured"}
    params = {"tenant_id": tenant_id, "canonical": "true", "ai_context": "true"}
    if projection_read_only:
        # Legacy owners ignore projection_read_only but honor engine_proposals, a read-only
        # branch. Require the projection marker before retaining any of the response.
        params.update(projection_read_only="true", engine_proposals="true")
    try:
        resp = await client.get(
            PLATFORM_URL.rstrip("/") + path,
            params=params,
            headers={"X-Agent-Token": AGENT_TOKEN, **signed, **(actor_headers or {})},
            timeout=30.0,
        )
        if resp.status_code == 404:
            return {"status": "not_found", "field_id": field_id}
        if resp.status_code >= 400:
            return _upstream_unavailable("platform_http_error", http_status=resp.status_code)
        payload = resp.json()
        if projection_read_only and (
            not isinstance(payload, dict) or payload.get("projection_mode") != "read_only"
        ):
            raise HTTPException(503, "advisor_read_only_projection_unavailable")
        canonical = payload.get("canonical_field_state")
        pack = payload.get("ai_context_pack")
        if (
            not isinstance(canonical, dict)
            or canonical.get("schema_version") != "canonical_field_state.v1"
            or canonical.get("field_id") != field_id
            or canonical.get("tenant_id", tenant_id) != tenant_id
            or not isinstance(pack, dict)
            or pack.get("field_id") != field_id
            or str(pack.get("tenant_id")) != tenant_id
        ):
            return {"status": "unavailable", "reason": "canonical_context_identity_mismatch"}
        return {
            **canonical,
            "ai_context_pack": pack,
            FIELD_DIGEST_KEY: payload.get(FIELD_DIGEST_KEY),
        }
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return _upstream_unavailable("platform_request_failed", error_type=type(exc).__name__)


# العلاقات المحكومة التي **دورها البيانيّ مرجعيّ ودلالتها الدليليّة سياقُ استرجاع
# فقط**، مأخوذةً بالاسم من `docs/architecture/knowledge_relation_registry.json`.
# يفرض التطابقَ `knowledge_relation_registry_guard.py`، فلا تنزلق علاقةٌ إلى هنا
# بلا تسجيل ولا يبقى الاسمان مستقلَّين يتباعدان بصمت.
RETRIEVAL_CONTEXT_RELATIONS = frozenset(
    {
        "historically_susceptible_to",
        "historically_favored_by",
        "historically_limits",
        "historically_used_for",
    }
)


def _safe_graph_expansion_terms(kg_payload: dict[str, Any], *, limit: int = 6) -> list[str]:
    """Return governed reference-relation terms for retrieval expansion only.

    An edge expands the query only when its ``relation`` is a **registered**
    retrieval-context relation.  Unknown or unregistered relations are ignored
    fail-closed, together with anything not explicitly ``confidence=reference`` and
    ``prescriptive=false``.  The terms improve recall; they never become decision
    authority, and their influence is surfaced in annotations for auditability.
    """
    terms: list[str] = []
    for row in kg_payload.get("edges", []) or []:
        if not isinstance(row, dict):
            continue
        # ── الحقلان وحدهما لا يُرشِّحان شيئاً ────────────────────────────────────
        # رفعه المالك وأصاب: `kg_store` يفرض بقيدٍ في الجدول `confidence='reference'`
        # و`prescriptive=0`، فشرطٌ عليهما يقبل **كلّ حافّةٍ يمكن للمخزن أن يحملها** —
        # حشوٌ لا مُرشِّح. و`/v1/edges` لا يُلحِق `graph_role` من السجلّ، فعلاقةٌ
        # جديدة غير مُسجَّلة كانت تدخل توسعة الاستدعاء بمجرّد كونها غير آمرة، وهي
        # الحالة الافتراضيّة للمخزن. فالتقييد صار بالاسم المُسجَّل نفسه.
        if row.get("relation") not in RETRIEVAL_CONTEXT_RELATIONS:
            continue
        if row.get("confidence") != "reference" or row.get("prescriptive") not in (False, 0):
            continue
        for key in ("object_name", "object_id"):
            value = row.get(key)
            if not isinstance(value, str):
                continue
            value = " ".join(value.replace("_", " ").split()).strip()
            if not value or len(value) > 96 or value in terms:
                continue
            terms.append(value)
            break
        if len(terms) >= limit:
            break
    return terms


def _graph_conditioned_retrieval_query(
    question: str, kg_payload: dict[str, Any]
) -> tuple[str, list[str]]:
    terms = _safe_graph_expansion_terms(kg_payload)
    if not terms:
        return question, []
    # Deliberately retrieval-only: no imperative/prescriptive wording is introduced.
    return f"{question}\nReference graph context: {'; '.join(terms)}", terms


def _extract_evidence_ids(rag_payload: dict[str, Any], kg_payload: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for row in rag_payload.get("annotations", []) or []:
        if isinstance(row, dict):
            ids.append(str(row.get("chunk_id") or row.get("id") or row.get("document_id") or "rag"))
    for row in kg_payload.get("edges", []) or []:
        if isinstance(row, dict):
            ids.append(
                str(
                    row.get("edge_id")
                    or f"{row.get('subject_id', 'kg')}:{row.get('relation', 'rel')}:{row.get('object_id', 'obj')}"
                )
            )
    return ids[:20]


def _confidence_assessment(
    field_state: dict[str, Any] | None,
) -> tuple[float | None, dict[str, str]]:
    """Owner-declared evidence quality, and why each canonical product did not count.

    ``None`` means not measured: no product declared a usable confidence. It is never 0, which
    would read as a measured zero (AI-EVIDENCE-QUALITY-STRUCTURAL-ZERO-01: no canonical
    product owner emits a top-level numeric ``confidence`` today, so a zero here was shown as
    "evidence quality 0%" on every answer).
    """
    if (
        not isinstance(field_state, dict)
        or field_state.get("schema_version") != "canonical_field_state.v1"
    ):
        return None, {"field_state": "not_canonical_field_state"}
    items: list[EvidenceItem] = []
    unscored: dict[str, str] = {}
    for name, strength in (
        ("soil", EvidenceStrength.LAB),
        ("weather", EvidenceStrength.WEATHER),
        ("spectral", EvidenceStrength.SATELLITE),
    ):
        product = field_state.get(name)
        if not isinstance(product, dict):
            unscored[name] = "product_absent"
            continue
        if product.get("quality_status") not in {"validated", "verified"}:
            unscored[name] = "quality_not_validated"
            continue
        if product.get("operational_eligible") is False:
            unscored[name] = "not_operationally_eligible"
            continue
        if product.get("limitations"):
            unscored[name] = "limitations_declared"
            continue
        # Preserve an explicit zero. Availability alone never supplies a score.
        value = product.get("confidence")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            unscored[name] = "no_numeric_confidence"
            continue
        if not (math.isfinite(value) and 0 <= value <= 1):
            unscored[name] = "confidence_out_of_range"
            continue
        items.append(EvidenceItem(strength, value, verified=True))
    if not items:
        return None, unscored
    return compose_confidence(items), unscored


def _confidence_from_payloads(
    rag_payload: dict[str, Any], kg_payload: dict[str, Any], field_state: dict[str, Any] | None
) -> float | None:
    # Retrieval ranking scores (including RRF) and KG edges are not calibrated
    # confidence. Only owner-declared, usable canonical products contribute.
    return _confidence_assessment(field_state)[0]


async def _record_ai_advice_event(
    *,
    tenant_id: str,
    field_id: str | None,
    question: str,
    evidence_ids: list[str],
    confidence: float | None,
    selected_imagery_date: str | None,
    endpoint_mode: str,
    model_output: str | None = None,
    answer_digest: str | None = None,
    soil_sampling_plans: list[dict[str, Any]] | None = None,
    deadline: float | None = None,
    actor_headers: dict[str, str] | None = None,
    before_owner_write: Callable[[], None] | None = None,
    field_digest: str | None = None,
) -> dict[str, Any]:
    """Best-effort audit event for the AI advice runtime.

    This deliberately records an AI_SUGGESTION event only. It does not create
    prescriptions, tasks, actuator commands, or recommendations. Event failure
    must not hide the advisory answer, but the status is returned for runtime
    visibility and E2E verification.
    """
    if not AGENT_TOKEN:
        return {"status": "skipped", "reason": "SAHOOL_AGENT_TOKEN not configured"}
    signed = _platform_tenant_headers(tenant_id, "POST", "/internal/events/ai-advice")
    if signed is None:
        return {"status": "skipped", "reason": "PLATFORM_TENANT_ASSERTION_KEY not configured"}
    # The owner needs a longer window when validating facts or persisting sampling plans.
    timeout_s = (
        _EXTENDED_AUDIT_TIMEOUT_SECONDS if model_output is not None or soil_sampling_plans else 3.0
    )
    if deadline is not None:
        timeout_s = _remaining_seconds(deadline, timeout_s)
    if timeout_s <= 0:
        return {"status": "skipped", "reason": "advisory_request_deadline"}
    if before_owner_write is not None:
        # Establish the reservation before sending, after the checks that can skip the event.
        await asyncio.to_thread(before_owner_write)
        if deadline is not None:
            timeout_s = _remaining_seconds(deadline, timeout_s)
            if timeout_s <= 0:
                return {"status": "skipped", "reason": "advisory_request_deadline"}
    try:
        async with asyncio.timeout(timeout_s), httpx.AsyncClient() as client:
            resp = await client.post(
                f"{PLATFORM_URL.rstrip('/')}/internal/events/ai-advice",
                json={
                    "tenant_id": tenant_id,
                    "field_id": field_id,
                    "question": question,
                    "evidence_ids": evidence_ids,
                    # Not measured is left out, never sent as 0: a platform that predates
                    # nullable confidence still accepts the body (it records its old default).
                    **({"confidence": confidence} if confidence is not None else {}),
                    "selected_imagery_date": selected_imagery_date,
                    "endpoint_mode": endpoint_mode,
                    **({"model_output": model_output} if model_output is not None else {}),
                    **({"answer_digest": answer_digest} if answer_digest is not None else {}),
                    **({"soil_sampling_plans": soil_sampling_plans} if soil_sampling_plans else {}),
                    **({FIELD_DIGEST_KEY: field_digest} if field_digest else {}),
                },
                headers={"X-Agent-Token": AGENT_TOKEN, **signed, **(actor_headers or {})},
                timeout=timeout_s,
            )
        if resp.status_code in (502, 504):
            return {"status": "unconfirmed", "http_status": resp.status_code}
        if resp.status_code >= 400:
            # ``audit_event`` is returned to the client: no platform body in it (review of #1471).
            return {"status": "failed", "http_status": resp.status_code}
        try:
            payload = resp.json()
        except ValueError:
            return {"status": "unconfirmed", "reason": "invalid_owner_receipt"}
        if not isinstance(payload, dict):
            return {"status": "unconfirmed", "reason": "invalid_owner_receipt"}
        # AI-GENERATION-ATTRIBUTED-TO-SUPPRESSED-OUTPUT-01 (الصنفُ نفسُه: صمتٌ يُقرأ نجاحاً):
        # ردٌّ بلا ``persisted`` كان يُقرأ «recorded» — منصّةٌ أقدم، أو ردٌّ مُشوَّه، يصير
        # إيصالَ حفظٍ لم يُرَ. كلُّ فروع المنصّة المنشورة تُعيده اليوم (main وdeploy/*)،
        # فالغيابُ لا يصف منصّةً قائمة: يُسمّى ``unconfirmed`` لا نجاحاً ولا فشلاً.
        # والحكمُ يُكتَب **بعد** الحمولة كي لا يَغلِبه مفتاحُ ``status`` في الردّ.
        persisted = payload.get("persisted")
        if persisted is True:
            status = "recorded"
        elif persisted is False:
            status = "not_persisted"
        else:
            status = "unconfirmed"
        return {**payload, "status": status}
    except (
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.ReadError,
        httpx.WriteError,
        httpx.RemoteProtocolError,
        TimeoutError,
    ) as exc:
        # The owner may have recorded the event before the reply was lost.
        return {"status": "unconfirmed", "reason": type(exc).__name__}
    except Exception as exc:  # noqa: BLE001
        # The exception text can hold a credentialed URL; the client sees only its type.
        return {"status": "failed", "reason": type(exc).__name__}


def _generation_allowed(tenant_id: str) -> bool:
    """بوّابة مزدوجة: الراية العامّة + سياسة المستأجِر (المنع الصريح يُحترَم)."""
    if not ai_generation.generation_enabled():
        return False
    return ai_generation.tenant_allows_generation(TENANT_POLICY.get_policy(tenant_id))


def _utc_timestamp() -> str:
    """وقت UTC موحّد لسجلات الأدوات (حتميّ في الاختبارات عبر حقنه خارجياً عند الحاجة)."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _trusted_crop_for_retrieval(
    requested_crop: str | None,
    field_state: dict[str, Any] | None,
    field_id: str | None,
) -> str | None:
    """Field queries use the owner-read crop card, not the client's claim."""
    if not field_id:
        if isinstance(requested_crop, str) and requested_crop.strip():
            return requested_crop.strip()
        return None
    pack = _extract_ai_context_pack(field_state)
    reference = (pack or {}).get("crop_knowledge") or {}
    if isinstance(reference, dict) and reference.get("status") == "reference_only":
        crop_id = reference.get("crop_id")
        if isinstance(crop_id, str) and crop_id.strip():
            return crop_id
    return None


def _trusted_region_for_generation(
    field_state: dict[str, Any] | None, field_id: str | None, tenant_id: str | None
) -> str | None:
    """A field question's region, read from the owner's field record.

    The platform's AI context pack carries the field row as ``field_profile``
    (``to_jsonb(f.*)`` in ``field_ai_context._fetch_field_profile``), so ``fields.region``
    (v33/v104) arrives with the same owner read that supplies the crop card. A general
    question has no owner record, so this returns None for it.

    The pack must name this field and this tenant. The owner read already checks that, but a
    service caller may supply ``current_field_state`` itself, and another field's region must
    not decide which approved references this question may use. ``fields.region`` is what the
    tenant saved for its own field (client value or reverse geocoding at creation), not a
    verified location; it is trusted per question only in that it is not sent with the question.
    """
    if not field_id:
        return None
    pack = _extract_ai_context_pack(field_state)
    if not isinstance(pack, dict) or pack.get("field_id") != field_id:
        return None
    if tenant_id is None or str(pack.get("tenant_id")) != str(tenant_id):
        return None
    profile = (pack or {}).get("field_profile")
    region = profile.get("region") if isinstance(profile, dict) else None
    if isinstance(region, str) and region.strip():
        return region.strip()
    return None


def _owner_jurisdiction(
    field_state: dict[str, Any] | None, field_id: str | None, tenant_id: str | None
) -> str | None:
    """Recheck applicability against the current field, even after publication.

    The approval gate skips a None jurisdiction for general questions. For field
    questions an empty value deliberately matches no valid approval.
    """
    if not field_id:
        return None
    pack = _extract_ai_context_pack(field_state)
    if (
        not tenant_id
        or not isinstance(pack, dict)
        or pack.get("field_id") != field_id
        or str(pack.get("tenant_id")) != str(tenant_id)
    ):
        return ""
    profile = pack.get("field_profile")
    if (
        not isinstance(profile, dict)
        or profile.get("field_id") != field_id
        or str(profile.get("tenant_id", tenant_id)) != str(tenant_id)
    ):
        return ""
    country = profile.get("country")
    return country.strip() if isinstance(country, str) else ""


def _generation_scope(
    req: Any, retrieval_crop: str | None, owner_region: str | None = None
) -> dict[str, str | None]:
    """The crop and region the reference-approval gate matches an excerpt against.

    Same trust rule as retrieval: a field question takes the crop from the owner's crop card
    (``retrieval_crop``) and the region from the owner's field record (``owner_region``, from
    ``_trusted_region_for_generation``). A client-sent ``req.region`` is ignored for a field
    question, so it cannot admit an excerpt for that field; a field whose record has no region
    keeps the region unknown. A general question has no owner record, so the client's crop and
    region are its only scope.
    """
    if req.field_id:
        return {"crop": retrieval_crop, "region": owner_region or None}
    region = req.region.strip() if isinstance(req.region, str) else ""
    return {"crop": retrieval_crop, "region": region or None}


def _report_digest_section(block: Any, *, detail_keys: tuple[str, ...]) -> dict[str, Any]:
    """Keep the owner's summary and provenance without duplicating its detailed rows."""
    if not isinstance(block, dict) or not block:
        return {"status": "missing"}
    digest = dict(block)
    for key in detail_keys:
        if isinstance(digest.get(key), list):
            digest[f"{key}_omitted_in_digest"] = len(digest.pop(key))
    return digest


def _build_agent_tool_fetcher(
    *,
    field_state: dict[str, Any] | None,
    ai_pack: dict[str, Any] | None,
    annotations: dict[str, Any],
) -> tool_loop.ToolFetcher:
    """جالب قراءة محليّ لحلقة الأدوات.

    هذه ليست طبقة قرارات ولا تستدعي خدمات خارجيّة جديدة؛ هي تجعل الأدوات القرائيّة
    تستند إلى الأدلّة الموجودة أصلاً في الطلب: CanonicalFieldState + AI Context Pack +
    RAG/KG. الأفعال المُعدِّلة لا تصل هنا أصلاً لأن ``tool_loop`` يؤجّلها للموافقة.
    """
    from . import tool_executor

    pack = ai_pack if isinstance(ai_pack, dict) else {}
    fs = field_state if isinstance(field_state, dict) else {}

    canonical_field_id = fs.get("field_id")
    pack_field_id = pack.get("field_id")
    bound_field_id = canonical_field_id or pack_field_id
    # The internal owner read carries the canonical product and a separate, much larger
    # context pack. Repeating the pack in a field read makes the tool budget drop both.
    owner_state = {key: value for key, value in fs.items() if key != "ai_context_pack"}
    profile = pack.get("field_profile")
    profile_keys = (
        "field_id",
        "name",
        "field_name",
        "region",
        "area_ha",
        "area_hectares",
        "lat",
        "lon",
        "elevation_m",
        "crop",
        "crop_type",
        "crop_name",
    )
    field_profile = (
        {key: profile[key] for key in profile_keys if key in profile}
        if isinstance(profile, dict)
        else {}
    )

    # Zones proposed in this answer. The model sees them cut to its budget and names them by id.
    proposed: list[dict[str, Any]] = []

    def fetcher(tool_name: str, params: dict[str, Any]) -> Any:
        # The fetcher serves one already-authorized field snapshot. The model chooses the
        # tool, but cannot redirect field A's evidence to field B by passing another
        # field_id. A refusal raises, so tool_executor records the call as failed
        # (``fetcher_error``) with no data, instead of an executed call.
        if canonical_field_id and pack_field_id and str(canonical_field_id) != str(pack_field_id):
            raise ValueError("field_context_identity_mismatch")
        requested = params.get("field_id")
        if requested is not None and (
            not isinstance(requested, str) or not bound_field_id or requested != str(bound_field_id)
        ):
            raise ValueError("field_context_identity_mismatch")
        field_id = bound_field_id
        if tool_name == "get_field_state":
            return {
                "field_id": field_id,
                "canonical_field_state": owner_state,
                "field_profile": field_profile,
                "crop_knowledge": pack.get("crop_knowledge") or {},
                "ai_context_readiness": pack.get("readiness") if pack else None,
            }
        if tool_name == "get_truecolor_scene":
            return tool_executor.truecolor_scene(
                pack, field_id, params.get("date"), pack.get("readiness") if pack else None
            )
        if tool_name == "get_index_timeline":
            return tool_executor.index_timeline(
                pack, field_id, params.get("index"), params.get("days")
            )
        if tool_name == "get_weather_history":
            return tool_executor.weather_history(pack, field_id, params.get("days"))
        if tool_name == "get_operation_windows":
            return tool_executor.operation_windows(pack, field_id)
        if tool_name == "get_alerts":
            return {"field_id": field_id, "alerts_context": pack.get("alerts_context") or {}}
        if tool_name == "get_drawings_and_zones":
            return {"field_id": field_id, "drawing_context": pack.get("drawing_context") or {}}
        if tool_name == "open_map_layer":
            return {
                "ui_action": "open_map_layer",
                "field_id": field_id,
                "layer": params.get("layer"),
                "date": params.get("date"),
                "note": "فعل واجهة منخفض الخطر؛ لا يغيّر بيانات الحقل.",
            }
        if tool_name == "detect_field_boundaries":
            # V62.2 — enrich with derived cloud_risk/ready so the degradation guard is real.
            return propose_boundaries(
                params,
                field_id=str(field_id) if field_id is not None else None,
                imagery_context=runtime_evidence.boundary_imagery_context(pack),
            )
        if tool_name == "generate_productivity_zones":
            # V62.2 — forward a real NDVI grid (if the raster pipeline supplied one).
            # V62.3-C — also attach the ndvi_grid_evidence contract (used by machine-
            # readiness downstream); None when no grid ⇒ unchanged behavior.
            zoning_ctx = runtime_evidence.zoning_evidence_context(pack)
            ndvi_ev = runtime_evidence.pack_ndvi_grid_evidence(pack)
            if ndvi_ev is not None:
                zoning_ctx["ndvi_grid_evidence"] = ndvi_ev
            elif runtime_evidence.has_observation_grid(pack):
                zoning_ctx.pop("ndvi_grid_evidence", None)
            zoning = propose_productivity_zones(
                params,
                field_id=str(field_id) if field_id is not None else None,
                evidence_context=zoning_ctx,
            )
            proposed.extend(copy.deepcopy(zoning["productivity_zones"]))
            return zoning
        if tool_name == "plan_soil_sampling":
            return plan_soil_sampling(
                with_proposed_outlines(params, proposed),
                field_id=str(field_id) if field_id is not None else None,
                evidence_context=pack,
            )
        if tool_name == "generate_vra_prescription":
            # V62.3-C — feed the VRA raster-quality gate a real ndvi_grid_evidence object
            # (from the pack's grid+quality). Additive: absent grid ⇒ gate stays None.
            vra_ctx = dict(pack)
            ndvi_ev = runtime_evidence.pack_ndvi_grid_evidence(pack)
            if ndvi_ev is not None:
                vra_ctx["ndvi_grid_evidence"] = ndvi_ev
            elif runtime_evidence.has_observation_grid(pack):
                vra_ctx.pop("ndvi_grid_evidence", None)
            return generate_vra_prescription(
                with_proposed_outlines(params, proposed),
                field_id=str(field_id) if field_id is not None else None,
                evidence_context=vra_ctx,
            )
        if tool_name == "get_water_productivity":
            # V67.1 — إشارات المياه المتوفّرة في السياق (لا جلب خارجيّ، لا اختلاق).
            # فارغ ⇒ available=False بصدق (لا رقم مُختلَق حتّى يوصَل WaPOR/الميزان المائيّ).
            water: dict[str, Any] = {}
            canonical = fs.get("canonical_field_state") if isinstance(fs, dict) else None
            # The real internal field endpoint returns {**canonical, "ai_context_pack": ...};
            # the nested form is also accepted for internal compatibility callers.
            if (
                not isinstance(canonical, dict)
                and fs.get("schema_version") == "canonical_field_state.v1"
            ):
                canonical = fs
            water_owner = canonical.get("water") if isinstance(canonical, dict) else None
            if isinstance(water_owner, dict):
                if field_id and water_owner.get("field_id") not in (None, field_id):
                    raise ValueError("canonical_water_field_identity_mismatch")
                # Read the actual owner product; do not calculate fictitious water productivity.
                for key in (
                    "depletion_mm",
                    "taw_mm",
                    "raw_mm",
                    "root_depth_m",
                    "quality_status",
                    "water_state_digest",
                    "season_id",
                    "water_productivity",
                    "water_use_efficiency",
                ):
                    if water_owner.get(key) is not None:
                        water[key] = water_owner[key]
            for key in (
                "water_balance",
                "water_deficit_mm",
                "water_deficit",
                "water_use_efficiency",
                "irrigation_mm",
                "et0_mm",
                "water_productivity",
            ):
                if key not in water:
                    for src in (fs, pack):
                        if isinstance(src, dict) and src.get(key) is not None:
                            water[key] = src[key]
                            break
            return {
                "field_id": field_id,
                "days": params.get("days"),
                "water_productivity": water,
                "available": bool(water),
                "productivity_measured": (
                    "water_productivity" in water or "water_use_efficiency" in water
                ),
                "canonical_water_owner_present": isinstance(water_owner, dict),
                "note_ar": None
                if water
                else "لا إشارة إنتاجيّة مياه في السياق بعد (يُغذّيها الميزان المائيّ/WaPOR لاحقاً).",
            }
        if tool_name == "generate_report":
            # V67.1 — تقرير قراءة موحّد: هضم منظَّم لأدلّة السياق القائمة (لا إرسال، لا اختلاق).
            imagery = pack.get("imagery_timeline") if isinstance(pack, dict) else None
            imagery = imagery if isinstance(imagery, dict) else {}
            return {
                "field_id": field_id,
                "period": params.get("period"),
                "report_type": "read_only_field_digest",
                "sections": {
                    "state": owner_state or {"status": "missing"},
                    "field_profile": field_profile,
                    "imagery": {"total_dates": imagery.get("total_dates")},
                    "weather": _report_digest_section(
                        pack.get("weather_history"), detail_keys=("days", "monthly")
                    ),
                    "alerts": _report_digest_section(
                        pack.get("alerts_context"), detail_keys=("items",)
                    ),
                    "readiness": pack.get("readiness") if isinstance(pack, dict) else None,
                },
                "evidence_sources": sorted(k for k in pack if pack.get(k))
                if isinstance(pack, dict)
                else [],
                "note_ar": "تقرير قراءة مُجمَّع من أدلّة السياق (لا إرسال، لا اختلاق).",
            }
        # يفترض ألا يصل المجهول إلى الجالب بسبب البوابة، لكن نبقيه fail-closed.
        raise ValueError(f"unsupported_read_tool:{tool_name}")

    return fetcher


def _extract_ai_context_pack(field_state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the two-year AI context pack whether it is embedded by the web UI or
    passed directly as the field state.

    The chat UI sends the pack under ``current_field_state.ai_context_pack``.
    Some server-to-server callers may send the pack itself. Both forms are
    accepted, but non-dict values are ignored rather than trusted.
    """
    if not isinstance(field_state, dict):
        return None
    embedded = field_state.get("ai_context_pack")
    if isinstance(embedded, dict):
        return embedded
    if any(
        k in field_state for k in ("imagery_timeline", "weather_history", "ai_context_summary_ar")
    ):
        return field_state
    return None


def _source_count(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _unique_scene_count(imagery: dict[str, Any]) -> int | None:
    count = imagery.get("unique_scene_dates")
    if type(count) is int and count >= 0:
        return count
    return None


def _harvest_measure(pack):
    """Only finite observed output with its date and evidence fingerprint, never prices or free text."""
    item = pack.get("last_verified_harvest")
    if (
        not isinstance(item, dict)
        or item.get("available") is not True
        or item.get("source") != "verified_harvest"
    ):
        return None
    measure = item.get("actual_yield_kg_ha")
    digest = item.get("harvest_digest")
    day = item.get("harvest_date")
    if (
        type(measure) not in (int, float)
        or not 0 < measure < 100000000
        or not isinstance(digest, str)
        or not re.fullmatch("[a-f0-9]{64}", digest)
        or not isinstance(day, str)
        or len(day) != 10
        or not _acquisition_day(day)
    ):
        return None
    return day, measure, digest[:16]


# This is a display allowlist for field_facts.v1, independent of the model's claim
# catalogue. The owner has already checked currency, units and review. Remote indices
# only come through canonical spectral provenance. No prices, farmer coordinates,
# cultivar strings, chemical intervals or raw source notes enter this channel.
_FACT_METRICS = {
    # Priority order also bounds the number of lines sent to a model.
    # (Arabic label, exact wire unit, minimum, maximum)
    "S1": ("رطوبة التربة الحجمية", "%VWC", 0, 100),
    "C1": ("حرارة الهواء الصغرى والعظمى", "°C", -20, 60),
    "C5": ("الأمطار اليومية", "mm", 0, 500),
    "I1": ("حجم مياه الري", "m3", 0, None),
    "S3": ("ملوحة التربة", "dS/m", 0, None),
    "S4": ("حموضة التربة pH", "-", 0, 14),
    "I3": ("ملوحة مصادر المياه", "dS/m", 0, None),
    "I4": ("حموضة مصادر المياه pH", "-", 0, 14),
    "P1": ("مرحلة النمو", "stage", None, None),
    "C7": ("التباين الحراري اليومي", "°C", 0, 80),
    "G1": ("غلة الموسم الحالي", "t/ha", 0, None),
    "C2": ("الرطوبة النسبية", "%", 0, 100),
    "C3": ("سرعة الرياح", "m/s", 0, 60),
    "C4": ("الإشعاع الشمسي اليومي", "MJ/m2", 0, 120.96),
    "C6": ("غطاء السحب", "%", 0, 100),
    "C8": ("رطوبة الأوراق", "%", 0, 100),
    "S2": ("حرارة التربة", "°C", -10, 70),
    "S5": ("نسبة امتزاز الصوديوم", "-", 0, None),
    "S6": ("النيتروجين والفوسفور والبوتاسيوم", "kg/ha", 0, None),
    "S7": ("المادة العضوية", "%", 0, 100),
    "S8": ("الرمل والغرين والطين", "%", 0, 100),
    "S9": ("العمق الفعّال للتربة", "cm", 0, None),
    "S10": ("نسبة الكربون إلى النيتروجين", "ratio", 0, None),
    "P2": ("نسبة الإصابة المرصودة", "%", 0, 100),
    "P3": ("الكلوروفيل", "SPAD", 0, None),
    "P4": ("مؤشر مساحة الأوراق", "m2/m2", 0, None),
    "P5": ("ارتفاع النبات وكثافته", "cm,n/m2", 0, None),
    "I2": ("ضغط شبكة الري", "bar", 0, None),
    "I5": ("عمق البئر", "m", 0, None),
    "I7": ("عمق المياه الجوفية", "m", 0, None),
    "I8": ("حرارة مياه الري", "°C", -10, 100),
    "O2": ("تاريخ الزراعة", "date", None, None),
    "O5": ("مساحة الحقل", "ha", 0, None),
    "G2": ("الوزن الرطب والجاف", "kg", 0, None),
    "G3": ("مساحة العيّنة", "m2", 0, None),
    "E1": ("إنتاج الألواح اليومي", "kWh", 0, None),
    "E2": ("القدرة المثبّتة", "kW", 0, None),
    "E3": ("فاقد الغبار", "%", 0, 100),
    "E4": ("كفاءة المضخة", "%", 0, 100),
    "E5": ("ساعات التشغيل", "h/day", 0, 24),
    "I6": ("مصدر الطاقة", "category", None, None),
    "O4": ("تاريخ التربة", "category", None, None),
    "L1": ("الوصول للحقل", "category", None, None),
    "L2": ("عدد العمّال والآلات", "count", 0, None),
}
_FACT_CHOICES = {
    "I6": {"solar": "شمسي", "grid": "الشبكة", "diesel": "ديزل", "hybrid": "هجين"},
    "L1": {"open": "متاح", "restricted": "مقيّد", "blocked": "متعذّر"},
    "O4": {
        "fallow_3yr": "بور لثلاث سنوات",
        "rotation": "دورة زراعية",
        "monoculture": "زراعة أحادية متكررة",
        "new": "استصلاح جديد",
    },
}
_FACT_KEYS = {
    "C1": ("min", "max"),
    "S3": ("ec_dsm",),
    "S4": ("ph",),
    "S6": ("n", "p", "k"),
    "S7": ("organic_matter_pct",),
    "S8": ("sand_pct", "silt_pct", "clay_pct"),
    "P1": ("stage",),
    "P5": ("height_cm", "density_m2"),
    "I3": ("sources",),
    "I4": ("sources",),
    "G2": ("wet_kg", "dry_kg", "moisture_pct"),
    "L2": ("workers", "machines"),
}
_FACT_OWNER = {"O2", "O5", "P1", "S3", "S4", "S7", "S8", "I3", "I4"}
_FACT_AUTO = {"C1", "C2", "C3", "C4", "C5", "C6", "S1", "S2"}
_FACT_SOURCES = {"owner": "سجل المنصة", "manual": "يدوي مراجع", "derived": "محسوب", "auto": "آلي"}
_FACT_HOLDS = {
    "O1": "الصنف",
    "O2": "تاريخ الزراعة",
    "S3": "ملوحة التربة",
    "S4": "حموضة التربة",
    "I3": "ملوحة مياه الري",
    "L3": "فترة أمان المبيد",
}


def _fact_date(value, now, *, day_only=False):
    if not isinstance(value, str) or len(value) > 40:
        return False
    try:
        if day_only:
            return (
                len(value) == 10
                and _acquisition_day(value) is not None
                and value <= now.date().isoformat()
            )
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.+Z-]+", value):
            return False
        at = datetime.fromisoformat(value)
        return at.utcoffset() is not None and at.astimezone(UTC) <= now
    except (ValueError, OverflowError):
        return False


def _usable_fact(code, row, now, accepted):
    """Reject a malformed measurement individually. Never quote raw provider labels."""
    if not isinstance(row, dict) or row.keys() != {"source", "observed_at", "unit", "values"}:
        return False
    _, unit, low, high = _FACT_METRICS[code]
    source, at, values = row["source"], row["observed_at"], row["values"]
    if (
        row["unit"] != unit
        or not isinstance(values, dict)
        or values.keys() != set(_FACT_KEYS.get(code, ("value",)))
    ):
        return False
    if code in _FACT_OWNER:
        if source != "owner":
            return False
    elif code == "C7":
        if source != "derived":
            return False
    elif source != "manual" and not (source == "auto" and code in _FACT_AUTO):
        return False
    if code in ("I3", "I4", "O2", "O5"):
        if at is not None:
            return False
    elif not _fact_date(at, now, day_only=code in ("S3", "S4", "S7", "S8")):
        return False
    if code in _FACT_CHOICES:
        return isinstance(values["value"], str) and values["value"] in _FACT_CHOICES[code]
    if code == "O2":
        return _fact_date(values["value"], now, day_only=True)
    if code == "P1":
        stage = values["stage"]
        return (
            isinstance(stage, str)
            and re.fullmatch(
                r"(?:bbch:[0-9]{1,2}|initial|development|mid|late|flowering|maturity)", stage
            )
            is not None
        )

    def number(v):
        return type(v) in (int, float) and low <= v < 2**53 and (high is None or v <= high)

    if code in ("I3", "I4"):
        samples = values["sources"]
        return (
            isinstance(samples, list)
            and 0 < len(samples) <= 16
            and all(
                isinstance(s, dict)
                and s.keys() == {"value", "sampled_at"}
                and number(s["value"])
                and _fact_date(s["sampled_at"], now)
                for s in samples
            )
        )
    if not all(number(v) for v in values.values()):
        return False
    if code == "C1":
        return values["min"] <= values["max"]
    if code == "C7":
        pair = accepted.get("C1")
        return bool(
            pair
            and pair["observed_at"] == at
            and math.isclose(
                values["value"], pair["values"]["max"] - pair["values"]["min"], abs_tol=1e-9
            )
        )
    if code == "S8":
        return abs(sum(values.values()) - 100) <= 1
    if code == "G2":
        wet, dry = values["wet_kg"], values["dry_kg"]
        return (
            wet > 0
            and wet >= dry
            and math.isclose(values["moisture_pct"], 100 * (1 - dry / wet), abs_tol=1e-9)
        )
    if code == "L2":
        return all(type(v) is int for v in values.values())
    return code not in ("S9", "S10", "I5", "O5", "G3", "E2") or values["value"] > 0


def _fact_snapshot(pack):
    """Only the projection bound to this field's active season can supply memory."""
    if not isinstance(pack, dict) or not isinstance(block := pack.get("field_facts"), dict):
        return None
    season = pack.get("active_season")
    field, tenant = pack.get("field_id"), pack.get("tenant_id")
    if not is_canonical_field_id(field) or not isinstance(tenant, str) or not tenant.strip():
        return None
    if season is not None and (
        not isinstance(season, dict)
        or not isinstance(season.get("season_id"), str)
        or not season["season_id"].strip()
        or season.get("tenant_id", tenant) != tenant
        or season.get("field_id", field) != field
        or season.get("status", "active") not in ("active", "current", "in_progress")
    ):
        return None
    sid = (season or {}).get("season_id")
    observed = block.get("observed")
    digest = block.get("facts_id")
    if (
        block.get("schema") != "field_facts.v1"
        or block.get("field_id") != field
        or block.get("tenant_id", tenant) != tenant
        or "season_id" not in block
        or block["season_id"] != sid
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
        or not isinstance(observed, dict)
        or len(observed) > 62
        or not isinstance(block.get("withheld", {}), dict)
        or len(block.get("withheld", {})) > 62
        or any(
            not isinstance(block.get(k, []), list) or len(block[k]) > 62
            for k in ("missing", "blocking")
            if k in block
        )
    ):
        return None
    missing = [k for k in _FACT_METRICS if k in block.get("missing", [])]
    blocking = [k for k in _FACT_HOLDS if k in block.get("blocking", [])]
    withheld = {
        k: v
        for k, v in block.get("withheld", {}).items()
        if k in _FACT_METRICS and v in ("unavailable", "stale", "invalid", "disabled")
    }
    accepted = {}
    now = datetime.now(UTC)
    for code in _FACT_METRICS:
        if (
            code not in observed
            or code in missing
            or code in blocking
            or code in block.get("withheld", {})
        ):
            continue
        if not _usable_fact(code, observed[code], now, accepted):
            continue
        if not sid and (observed[code]["source"] == "manual" or code in ("O2", "P1")):
            continue
        if (
            code == "G1"
            and _harvest_measure(pack)
            and pack["last_verified_harvest"].get("season_id") in (None, sid)
        ):
            continue
        accepted[code] = observed[code]
    if not accepted:
        return None
    return {
        "schema": "field_facts.v1",
        "field_id": field,
        "season_id": sid,
        "facts_id": digest,
        "observed": accepted,
        "missing": missing,
        "blocking": blocking,
        "withheld": withheld,
    }


def _fact_evidence_id(snapshot):
    return f"field-memory:{snapshot['field_id']}:facts:{snapshot['facts_id']}"


def _fact_memory_lines(snapshot, question=""):
    # Select by code, scientific name or common terms. Never interpolate the
    # question into a trusted measurement line. Explicit questions come before
    # the prompt and public-answer limits, including a withheld measurement.
    text = re.sub(r"[ـً-ٰٟ]", "", question.casefold())
    words = set(re.findall(r"\w+", text))
    aliases = {
        "C1": ("حرارة الهواء", "air temperature"),
        "C2": ("الرطوبة النسبية", "رطوبة الجو", "رطوبة الهواء", "humidity"),
        "C3": ("رياح", "wind speed"),
        "C5": ("مطر", "أمطار", "rainfall"),
        "S1": ("رطوبة التربة", "soil moisture", "vwc"),
        "S3": ("ملوحة التربة", "soil salinity"),
        "S4": ("حموضة التربة", "soil ph"),
        "I3": ("ملوحة المياه", "ملوحة مياه", "water salinity"),
        "G1": ("الغلة", "غلة الموسم", "yield"),
    }
    requested = [
        k
        for k, (label, *_) in _FACT_METRICS.items()
        if k.lower() in words
        or label.casefold() in text
        or any(term in text for term in aliases.get(k, ()))
    ]
    if not requested and "رطوبة" in text:
        requested = ["C2", "S1"]

    lines = ["  - قياسات الحقل للاستئناس فقط. تتطلب القرارات التنفيذية تقييماً مستقلاً."]
    if snapshot["blocking"]:
        lines.append(
            "  - ينقص التحقق من " + "، ".join(_FACT_HOLDS[k] for k in snapshot["blocking"]) + "."
        )
    ordered = dict.fromkeys([*requested, *snapshot["observed"]])
    for code in list(ordered)[:12]:
        name, unit, *_ = _FACT_METRICS[code]
        if code not in snapshot["observed"]:
            lines.append(f"  - لا تتوفر قراءة مؤهلة لمؤشر {name} ({code}).")
            continue
        row = snapshot["observed"][code]
        data = row["values"]
        stamp = row["observed_at"]
        if code in ("I3", "I4"):
            samples = data["sources"]
            numbers = [s["value"] for s in samples]
            reading = f"{min(numbers):g}–{max(numbers):g}"
            stamp = min(s["sampled_at"][:10] for s in samples)
            name += " (النطاق وأقدم عيّنة)"
        elif code in _FACT_CHOICES:
            reading = _FACT_CHOICES[code][data["value"]]
        elif code in ("O2", "P1"):
            reading = next(iter(data.values()))
        else:
            keys = _FACT_KEYS.get(code, ("value",))
            if code == "G2":
                keys = keys[:2]
            reading = "، ".join(f"{data[k]:g}" for k in keys)
        suffix = "" if unit in ("-", "stage", "date", "count", "category") else f" {unit}"
        if code == "G2":
            suffix += f"، الرطوبة {data['moisture_pct']:g}%"
        if stamp and len(stamp) > 10:
            stamp = datetime.fromisoformat(stamp).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
        at = f" في {stamp}" if stamp else ""
        lines.append(f"  - {code} {name} {reading}{suffix} ({_FACT_SOURCES[row['source']]}{at}).")
    return lines


def _ai_context_memory_lines(pack: dict[str, Any] | None, *, question: str = "") -> list[str]:
    """Compact, evidence-only summary of the 2-year field memory for prompt grounding."""
    if not pack:
        return ["• ذاكرة الحقل لسنتين: غير مرفقة في الطلب الحالي."]

    lines = ["• ذاكرة الحقل لسنتين (Field AI Context Pack):"]
    if snapshot := _fact_snapshot(pack):
        lines.extend(_fact_memory_lines(snapshot, question))
    crop_ref = pack.get("crop_knowledge") or {}
    if isinstance(crop_ref, dict) and crop_ref.get("status") == "reference_only":
        crop_label = str(crop_ref.get("crop_id"))[:80]
        digest = str(crop_ref.get("knowledge_digest"))[:24]
        lines.append(
            f"  - مرجع المحصول: {crop_label}؛ بصمة المعرفة: {digest} (مرجع عام، ليس قرارًا)."
        )
    if harvest := _harvest_measure(pack):
        day, measure, _ = harvest
        lines.append(f"  - في {day} بلغت غلة آخر حصاد موثّق {measure:g} كغ/هكتار. هذا قياس تاريخي.")
    summary = pack.get("ai_context_summary_ar")
    if summary:
        lines.append(f"  - الملخص: {str(summary)[:700]}")

    imagery = pack.get("imagery_timeline") or {}
    if isinstance(imagery, dict):
        # Older accepted packs have total_dates but not unique_scene_dates.
        # A missing unique count is unknown, not zero indicator acquisitions.
        unique = _unique_scene_count(imagery)
        unique_text = str(unique) if unique is not None else "غير معروف"
        unread = imagery.get("unread_indicators")
        unread = [i for i in unread if isinstance(i, str)] if isinstance(unread, list) else []
        if unread and imagery.get("total_dates") is None:
            lines.append(
                "  - المشاهد/المؤشرات التاريخية: تعذّرت قراءتها الآن من خدمة الصور. "
                "لا يعني ذلك أنّ الحقل بلا صور."
            )
        else:
            lines.append(
                "  - المشاهد/المؤشرات التاريخية: "
                f"{unique_text} تاريخ التقاط فريد "
                f"و{_source_count(imagery.get('total_dates'))} سجل مؤشر."
            )
            if unread:
                lines.append("  - مؤشرات تعذّرت قراءتها الآن: " + "، ".join(unread) + ".")
        per_indicator = imagery.get("per_indicator") or {}
        if isinstance(per_indicator, dict):
            indicator_bits = []
            for key, val in sorted(per_indicator.items()):
                if isinstance(val, dict) and key not in unread:
                    indicator_bits.append(f"{key}={_source_count(val.get('total'))}")
            if indicator_bits:
                lines.append("  - توزيع المؤشرات: " + "، ".join(indicator_bits[:8]))

    weather = pack.get("weather_history") or {}
    if isinstance(weather, dict) and weather.get("available"):
        ws = weather.get("summary") or {}
        if isinstance(ws, dict):
            # W1-22: مجموعٌ ناقص يصل `None` من الحزمة (يومٌ بلا قراءة لا يُحسَب جافّاً) — يُقال
            # «غير مكتمل» للنموذج لا «None مم».
            def _mm(value: Any) -> str:
                return f"{value} مم" if value is not None else "غير مكتمل"

            lines.append(
                "  - الطقس التاريخي: "
                f"{ws.get('days', '—')} يوم، مطر {_mm(ws.get('total_precipitation_mm'))}، "
                f"ET0 {_mm(ws.get('total_et0_mm'))}، متوسط حرارة {ws.get('avg_temp_c', '—')}°م."
            )
    else:
        lines.append("  - الطقس التاريخي: غير متاح أو غير مكتمل.")

    for label, key in (
        ("أحداث الحقل", "operations_timeline"),
        ("هندسات/محاور/مناطق", "drawing_context"),
        ("تنبيهات", "alerts_context"),
        ("توصيات محفوظة", "recommendations_context"),
    ):
        source = pack.get(key) or {}
        if isinstance(source, dict):
            lines.append(f"  - {label}: {_source_count(source.get('total'))}.")

    lines.append(_outcome_memory_line(pack.get("outcomes_context")))

    readiness = pack.get("readiness") or {}
    if isinstance(readiness, dict):
        warnings = readiness.get("warnings") or []
        if readiness.get("imagery_history_absent"):
            _win = readiness.get("imagery_observed_window_days")
            _win_ar = f" خلال {_win} يوماً" if isinstance(_win, int) else ""
            lines.append(
                f"  - جاهزية الصور: لا مشهد واحد{_win_ar}؛ شغّل backfill قبل أيّ تحليل بصريّ."
            )
        if warnings:
            lines.append("  - تحذيرات الجاهزية: " + "؛ ".join(str(w)[:180] for w in warnings[:4]))
    return lines


def _outcome_history(
    pack: dict[str, Any] | None, tenant_id: str, field_id: str | None, evidence_ids: list[str]
) -> dict[str, Any] | None:
    """Report only the owner's field-wide totals whose receipt survives the evidence cap."""
    if not field_id or not isinstance(pack, dict):
        return None
    block = pack.get("outcomes_context")
    if not isinstance(block, dict) or block.get("available") is not True:
        return None
    for name, value in (("field_id", field_id), ("tenant_id", tenant_id)):
        if pack.get(name) != value or block.get(name, value) != value:
            return None
    if block.get("source_authority") != "decision-service":
        return None
    digest = block.get("evidence_fingerprint")
    total = block.get("total")
    if type(total) is not int or total <= 0 or not isinstance(digest, str):
        return None
    evidence_id = f"field-memory:{field_id}:outcomes:{total}:{digest}"
    if not re.fullmatch(r"[a-f0-9]{16}", digest) or evidence_id not in evidence_ids:
        return None
    summary = block.get("summary")
    kinds = summary.get("by_kind") if isinstance(summary, dict) else None
    if not isinstance(kinds, dict):
        return None
    counts = {name: kinds.get(name) for name in ("success", "failure", "unknown")}
    if any(type(n) is not int or n < 0 for n in counts.values()):
        return None
    # Raw sample_count may exceed the owner's deduplicated totals.
    evaluated = counts["success"] + counts["failure"]
    resolved = evaluated + counts["unknown"]
    unique = summary.get("unique_decisions")
    if type(unique) is not int or not 0 <= unique <= resolved or not 0 < resolved <= total:
        return None
    # Match the owner's rounding contract for consistency. Never create a rate.
    rate = summary.get("success_rate")
    if "success_rate" not in summary:
        return None
    if evaluated:
        if type(rate) not in (int, float) or rate != round(counts["success"] / evaluated, 3):
            return None
    elif rate is not None:
        return None
    for name, expected in (
        ("sample_count", total),
        ("evaluated_count", evaluated),
        ("success_count", counts["success"]),
    ):
        if type(summary.get(name)) is not int or summary[name] != expected:
            return None
    return {
        "field_id": field_id,
        "scope": "field_history",
        "evidence_id": evidence_id,
        **counts,
        "evaluated": evaluated,
        "causal_claim_permitted": False,
        "learning_auto_adjust_permitted": False,
    }


def _no_outcomes_recorded(
    pack: dict[str, Any] | None, tenant_id: str, field_id: str | None
) -> bool:
    """The owner was read and holds nothing for this field: an answer, not a failure."""
    block = pack.get("outcomes_context") if isinstance(pack, dict) and field_id else None
    if (
        not isinstance(block, dict)
        or block.get("available") is not True
        or block.get("source_authority") != "decision-service"
        or pack.get("field_id") != field_id
        or pack.get("tenant_id") != tenant_id
        or block.get("field_id", field_id) != field_id
        or block.get("tenant_id", tenant_id) != tenant_id
    ):
        return False
    summary = block.get("summary")
    kinds = summary.get("by_kind") if isinstance(summary, dict) else None
    counts = [block.get("total")]
    if (
        not isinstance(kinds, dict)
        or "success_rate" not in summary
        or summary["success_rate"] is not None
    ):
        return False
    counts += [
        summary.get(k)
        for k in ("sample_count", "unique_decisions", "evaluated_count", "success_count")
    ] + [kinds.get(k) for k in ("success", "failure", "unknown")]
    return all(type(n) is int and n == 0 for n in counts)


def _outcome_memory_line(outcomes: Any) -> str:
    """CLOSED-LOOP (CL-02): what happened after this field's past recommendations.

    The numbers are decision-service's reconciled outcomes as received (the platform passes them
    through without recomputing). Decided outcomes are reported as decided; undecided ones stay
    undecided and never count as success or failure; no rate is shown without a decided outcome.
    It is history for the model to weigh, not a causal claim and not an instruction to change any
    rate or policy (causal_claim_permitted and learning_auto_adjust_permitted stay false).
    """
    if not isinstance(outcomes, dict) or not outcomes.get("available"):
        reason = outcomes.get("unavailable_reason") if isinstance(outcomes, dict) else None
        suffix = f" ({reason})" if reason else ""
        return f"  - نتائج التوصيات السابقة: غير متاحة{suffix}؛ لا يُستنتج منها نجاحٌ ولا فشل."
    summary = outcomes.get("summary") or {}
    by_kind = summary.get("by_kind") if isinstance(summary, dict) else None
    by_kind = {} if by_kind is None else by_kind
    if not isinstance(summary, dict) or not isinstance(by_kind, dict):
        # A malformed block is not evidence: say it as unavailable, never as success or failure.
        return (
            "  - نتائج التوصيات السابقة: غير متاحة (outcome_payload_malformed)؛ "
            "لا يُستنتج منها نجاحٌ ولا فشل."
        )
    success = _source_count(by_kind.get("success"))
    failure = _source_count(by_kind.get("failure"))
    unknown = _source_count(by_kind.get("unknown"))
    if success + failure == 0:
        decided = "لا نتيجة محسومة بعد، فلا معدّل نجاح"
    else:
        rate = summary.get("success_rate")
        finite = isinstance(rate, (int, float)) and math.isfinite(rate)
        rate_ar = f"{round(float(rate) * 100)}%" if finite else "غير محسوب"
        decided = f"محسومة {success + failure}: نجحت {success} وفشلت {failure} (معدّل {rate_ar})"
    return (
        f"  - نتائج التوصيات السابقة لهذا الحقل (من سجلّ القرار): {decided}؛ "
        f"غير محسومة {unknown}. هذا إجمالي الحقل، سجلٌّ تاريخيّ يُوزَن مع بقيّة الأدلة، لا إثباتٌ سببيّ "
        "ولا يثبت تشابه توصية سابقة مع الحالة الحالية ولا يغيّر معدّلاً أو سياسة تلقائياً."
    )


def _field_memory_evidence_ids(pack: dict[str, Any] | None) -> list[str]:
    if not pack:
        return []
    field_id = str(pack.get("field_id") or "field")
    ids: list[str] = []
    if snapshot := _fact_snapshot(pack):
        ids.append(_fact_evidence_id(snapshot))
    if harvest := _harvest_measure(pack):
        ids.append(f"field-memory:{field_id}:harvest:{harvest[2]}")
    imagery = pack.get("imagery_timeline") or {}
    if isinstance(imagery, dict) and _source_count(imagery.get("total_dates")) > 0:
        ids.append(f"field-memory:{field_id}:imagery:{_source_count(imagery.get('total_dates'))}")
    weather = pack.get("weather_history") or {}
    if isinstance(weather, dict) and weather.get("available"):
        summary = weather.get("summary") or {}
        days = summary.get("days") if isinstance(summary, dict) else None
        ids.append(f"field-memory:{field_id}:weather:{days or pack.get('days', 'range')}")
    for key, label in (
        ("operations_timeline", "events"),
        ("drawing_context", "drawings"),
        ("alerts_context", "alerts"),
        ("recommendations_context", "saved-advice"),
        ("outcomes_context", "outcomes"),
    ):
        source = pack.get(key) or {}
        if isinstance(source, dict) and _source_count(source.get("total")) > 0:
            ref = f"field-memory:{field_id}:{label}:{_source_count(source.get('total'))}"
            fingerprint = source.get("evidence_fingerprint")
            if isinstance(fingerprint, str) and fingerprint.isalnum():
                ref += f":{fingerprint[:16]}"  # CL-04: which outcome set, not only how many
            ids.append(ref)
    return ids[:20]


def _scene_indices_on_date(
    pack: dict[str, Any] | None, day: str, *, field_id: str | None, tenant_id: str
) -> set[str]:
    """Indicators with an owner-reported acquisition for this tenant, field and day."""
    if (
        not field_id
        or not pack
        or pack.get("field_id") != field_id
        or str(pack.get("tenant_id")) != tenant_id
    ):
        return set()
    imagery = pack.get("imagery_timeline")
    if not isinstance(imagery, dict) or imagery.get("available") is not True:
        return set()
    blocks = imagery.get("per_indicator")
    if not isinstance(blocks, dict):
        return set()
    return {
        index
        for index, block in blocks.items()
        if isinstance(block, dict)
        and block.get("available") is True
        and isinstance(block.get("dates"), list)
        and any(_acquisition_day(item) == day for item in block["dates"])
    }


def _dated_spectral_paths(state: dict[str, Any], day: str, indices: set[str]) -> set[str]:
    """A scene date alone does not date a numeric fact. Require its own acquisition date."""
    spectral = state.get("spectral")
    if not isinstance(spectral, dict):
        return set()
    return {f"/spectral/indices/{index}" for index in indices if index_day(spectral, index) == day}


def _evidence_sources(
    rag_payload: dict[str, Any],
    kg_payload: dict[str, Any],
    field_state: dict[str, Any] | None,
    *,
    rag_retrieval: dict[str, Any] | None = None,
    held_reference_count: int = 0,
    references_withheld: bool = False,
    knowledge_graph_available: bool | None = None,
    knowledge_graph_queried: bool | None = None,
) -> list[dict[str, Any]]:
    """Evidence cards distinguish search outcome from service availability.

    `available` retains its existing meaning: *usable evidence exists*. In
    particular, an empty/quarantined RAG corpus never becomes usable. The new
    `result_status` is presentation-only and carries no decision authority.
    """
    pack = _extract_ai_context_pack(field_state)
    rag_count = len(rag_payload.get("annotations", []) or [])
    kg_count = len(kg_payload.get("edges", []) or [])
    rag_result_status = "has_results" if rag_count > 0 else "unknown"
    if not rag_count and references_withheld:
        # Something was found and is not shown: «no results» would be untrue.
        rag_result_status = "unknown"
    elif not rag_count and held_reference_count:
        rag_result_status = "held_for_review"
    elif not rag_count and isinstance(rag_retrieval, dict):
        if (
            rag_retrieval.get("reason_code") == "TENANT_CORPUS_EMPTY"
            or rag_retrieval.get("available") is True
        ):
            rag_result_status = "no_results"
        elif rag_retrieval.get("available") is False:
            rag_result_status = "unavailable"
    if kg_count:
        kg_result_status = "has_results"
    elif knowledge_graph_queried is False:
        kg_result_status = "not_queried"
    elif knowledge_graph_available is True:
        kg_result_status = "no_results"
    elif knowledge_graph_available is False:
        kg_result_status = "unavailable"
    else:
        kg_result_status = "unknown"
    sources: list[dict[str, Any]] = [
        {
            "key": "rag",
            "label_ar": "RAG",
            "available": rag_count > 0,
            "count": rag_count,
            **({"held_count": held_reference_count} if held_reference_count else {}),
            "result_status": rag_result_status,
        },
        {
            "key": "knowledge_graph",
            "label_ar": "Knowledge Graph",
            "available": kg_count > 0,
            "count": kg_count,
            "result_status": kg_result_status,
        },
    ]
    if isinstance(field_state, dict):
        sources.append(
            {"key": "field_state", "label_ar": "حالة الحقل", "available": True, "count": 1}
        )
    if snapshot := _fact_snapshot(pack):
        sources.append(
            {
                "key": "field_facts",
                "label_ar": "قياسات الحقل",
                "available": True,
                "count": len(snapshot["observed"]),
                "evidence_id": _fact_evidence_id(snapshot),
            }
        )
    if pack:
        imagery = pack.get("imagery_timeline")
        imagery = imagery if isinstance(imagery, dict) else {}
        scene_count = _unique_scene_count(imagery)
        index_record_count = _source_count(imagery.get("total_dates"))
        weather = pack.get("weather_history") or {}
        operations = pack.get("operations_timeline") or {}
        drawings = pack.get("drawing_context") or {}
        sources.extend(
            [
                {
                    "key": "imagery_timeline",
                    "label_ar": "صور/مؤشرات سنتين",
                    "available": (scene_count if scene_count is not None else index_record_count)
                    > 0,
                    "count": scene_count,
                    "index_record_count": index_record_count,
                },
                {
                    "key": "weather_history",
                    "label_ar": "طقس تاريخي",
                    "available": bool(weather.get("available"))
                    if isinstance(weather, dict)
                    else False,
                    "count": _source_count((weather.get("summary") or {}).get("days"))
                    if isinstance(weather, dict) and isinstance(weather.get("summary"), dict)
                    else 0,
                },
                {
                    "key": "operations_timeline",
                    "label_ar": "Timeline العمليات",
                    "available": _source_count(operations.get("total")) > 0
                    if isinstance(operations, dict)
                    else False,
                    "count": _source_count(operations.get("total"))
                    if isinstance(operations, dict)
                    else 0,
                },
                {
                    "key": "drawing_context",
                    "label_ar": "المناطق والرسوم",
                    "available": _source_count(drawings.get("total")) > 0
                    if isinstance(drawings, dict)
                    else False,
                    "count": _source_count(drawings.get("total"))
                    if isinstance(drawings, dict)
                    else 0,
                },
            ]
        )
    return sources


def _generation_is_grounded(annotations: dict[str, Any]) -> bool:
    """Check retrieval presence only; this does not validate any generated claim.

    حوافُّ KG وحالةُ الحقل سياقٌ مفيد لكنّها ليست شاهداً نصّيّاً يُسنَد إليه ادّعاءٌ مولَّد؛
    نصٌّ مولَّد فوق صفر مقتطفات هو توليدٌ حرّ يحمل وسمَ التأريض زوراً (RAG-10).
    """
    rag = annotations.get("rag") if isinstance(annotations, dict) else None
    if not rag:
        return False
    # مقتطفٌ بلا نصّ (بيانات وصفيّة فقط) ليس شاهداً — `_grounding_context_text` لا يُخرِج إلّا
    # text/content/snippet، فالتأريضُ يشترط أحدَها غيرَ فارغ (Copilot على #1001).
    for item in rag:
        if not isinstance(item, dict):
            continue
        text = item.get("text") or item.get("content") or item.get("snippet")
        if isinstance(text, str) and text.strip():
            return True
    return False


def _public_receipt(event, scoped):
    """Only typed receipt metadata is public; owner payloads may contain free text."""
    public = {
        key: event[key]
        for key in ("ok", "persisted", "deduplicated")
        if type(event.get(key)) is bool
    }
    code = event.get("http_status")
    if type(code) is int and 100 <= code <= 599:
        public["http_status"] = code
    if event.get("status") in ("recorded", "not_persisted", "unconfirmed", "failed", "skipped"):
        public["status"] = event["status"]
    if event.get("reason") in (
        "invalid_owner_receipt",
        "owner_receipt_scope_mismatch",
        "SAHOOL_AGENT_TOKEN not configured",
        "PLATFORM_TENANT_ASSERTION_KEY not configured",
        "ReadTimeout",
        "WriteTimeout",
        "ReadError",
        "WriteError",
        "RemoteProtocolError",
        "TimeoutError",
        "ConnectError",
        "ConnectTimeout",
    ):
        public["reason"] = event["reason"]
    if scoped:
        for key in ("tenant_id", "entity_id", "event_type"):
            if isinstance(event.get(key), str):
                public[key] = event[key]
        if (receipt := owner_receipt_id(event)) is not None:
            public["receipt_id"] = str(receipt)
    return public


def _finalize_publication(
    audit_event,
    model_output,
    reading_receipt,
    tenant_id,
    field_id,
    answer_ar,
    mode,
    generation_status,
    selection,
):
    validation = audit_event.get("advisory_validation")
    if validation is not None or model_output is not None:
        scoped = all(
            audit_event.get(key, expected) == expected
            for key, expected in (
                ("tenant_id", tenant_id),
                ("entity_id", field_id),
                ("event_type", "ai.suggestion.generated"),
            )
        )
        audit_event = _public_receipt(audit_event, scoped)
    else:
        return answer_ar, mode, generation_status, audit_event
    accepted = False
    if isinstance(model_output, str) and isinstance(validation, dict):
        if (
            audit_event.get("persisted") is True
            and scoped
            and reading_receipt is True
            and validation.get("status") == "verified"
            and validation.get("schema_version") == ADVISORY_SCHEMA
            and validation.get("model_output_digest") == advisory_digest(model_output)
            and validation.get("tenant_id") == tenant_id
            and validation.get("field_id") == field_id
            and validation.get("executes_action") is False
            and validation.get("creates_decision") is False
            and validation.get("candidate_previews") == []
            and selection is not None
            and (confirmed := confirmed_fact_answer(model_output, selection, validation))
        ):
            answer_ar = confirmed
            mode = "validated_field_facts"
            generation_status = "validated_structured_facts"
            accepted = True
            audit_event["advisory_validation"] = validation
    if validation is not None and not accepted:
        # The receipt is public too: withheld claims must not leak through metadata.
        validation = {"status": "blocked", "reason": "advisory_receipt_not_accepted"}
        audit_event = {**audit_event, "advisory_validation": validation}

    return answer_ar, mode, generation_status, audit_event


def _guardrail_result(mode: str, generation_status: str) -> dict[str, Any]:
    """نتيجة حواجز صادقة: لا حاجزَ يُنفَّذ في هذا المسار على أيّ نصّ.

    الفرق المعلَن: جوابُ أدلّة بلا نصّ مولَّد (لا شيء ليُحجَز) مقابل نصٍّ مولَّد أُعيد
    للمستخدم **بلا** فحص حاجز — الثانية تُسمّى باسمها بدل عبارة «لا قرار» الثابتة.
    """
    if generation_status == "validated_structured_facts":
        return {
            "status": "validated_field_facts",
            "generated_text_checked": False,
            "claim_validation": "numeric_equality_to_current_owner_snapshot",
            "final_text_validation": "exact_owner_fact_rendering",
            "decision_validation": "not_requested",
            "generation_status": generation_status,
            "executes_action": False,
        }
    if generation_status == "suppressed_unvalidated_output":
        return {
            "status": "blocked",
            "reason": "unstructured_output_has_no_claim_or_action_validation",
            "generated_text_checked": False,
            "generation_status": generation_status,
            "decision_validation": "not_executed",
        }
    if mode == "generated_grounded":
        return {
            "status": "not_executed",
            "reason": "generated text returned without guardrail evaluation",
            "generated_text_checked": False,
            "generation_status": generation_status,
        }
    return {
        "status": "not_executed",
        "reason": "evidence-only endpoint; no decision emitted",
        "generated_text_checked": None,
        "generation_status": generation_status,
    }


def _redacted_spectral_value(name: str, value: int | float) -> str | None:
    """Keep typed index values short enough for the normal external redactor."""
    """Use short numeric tokens for canonical readings in the redacted prompt."""
    if name == "msi":
        if value < 0:
            return None
    elif not -1 <= value <= 1:
        return None

    magnitude = abs(value)
    try:
        if magnitude >= 100 or 0 < magnitude < 0.00001:
            return f"{value:.5e}"
        return f"{value:.5f}".rstrip("0").rstrip(".")
    except OverflowError:
        return None


def _redacted_spectral_date(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
        r"(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?",
        value,
    ):
        return "غير معروف"
    try:
        instant = datetime.fromisoformat(value)
        # Match the raster service's UTC-day convention, including naive input.
        parsed = instant.astimezone(UTC) if instant.tzinfo is not None else instant
    except (ValueError, OverflowError):
        return "غير معروف"
    return f"سنة {parsed.year:04d} شهر {parsed.month:02d} يوم {parsed.day:02d}"


def _grounding_context_text(
    annotations: dict[str, Any], *, for_external_redaction: bool = False, question: str = ""
) -> str:
    """يحوّل أدلّة RAG+KG+حالة الحقل+ذاكرة سنتين إلى نصّ سياق مقتضب للتأريض.

    لا تلفيق: يُلخّص الموجود فقط؛ غياب مصدر يُذكَر صراحةً كي يلتزم النموذج بالأدلّة.
    """
    lines: list[str] = []
    rag = annotations.get("rag") or []
    if rag:
        lines.append("• مقتطفات معرفيّة (RAG):")
        for item in rag[:6]:
            txt = (
                item.get("text") or item.get("content") or item.get("snippet")
                if isinstance(item, dict)
                else str(item)
            )
            if txt:
                lines.append(f"  - {str(txt)[:400]}")
    kg = annotations.get("knowledge_graph") or []
    if kg:
        lines.append("• روابط Knowledge Graph:")
        for edge in kg[:8]:
            if isinstance(edge, dict):
                s = edge.get("subject_id") or edge.get("subject")
                p = edge.get("predicate") or edge.get("relation")
                o = edge.get("object_id") or edge.get("object")
                lines.append(f"  - {s} —{p}→ {o}")
    fs = annotations.get("canonical_field_state")
    if isinstance(fs, dict) and fs:
        bits = []
        spectral = fs.get("spectral")
        if isinstance(spectral, dict) and isinstance(indices := spectral.get("indices"), dict):
            provenance = spectral.get("index_provenance")
            provenance = provenance if isinstance(provenance, dict) else {}
            for name in ("ndvi", "ndre", "ndmi", "msi"):
                value = indices.get(name)
                if type(value) not in (int, float) or (
                    type(value) is float and not math.isfinite(value)
                ):
                    continue
                metadata = provenance.get(name)
                if not isinstance(metadata, dict):
                    # The legacy top-level acquisition date belongs to NDVI.
                    metadata = spectral if name == "ndvi" else {}
                acquisition = metadata.get("acquisition_date") or "غير معروف"
                quality = metadata.get("quality_status") or "غير معروف"
                if for_external_redaction:
                    reading = _redacted_spectral_value(name, value)
                    if reading is None:
                        continue
                    acquisition = _redacted_spectral_date(acquisition)
                else:
                    reading = str(value)
                bits.append(
                    f"{name.upper()}={reading} (تاريخ الالتقاط: {acquisition}؛ الجودة: {quality})"
                )
        if fs.get("validity"):
            bits.append(f"صلاحية={fs.get('validity')}")
        if fs.get("farm_summary"):
            bits.append(str(fs.get("farm_summary"))[:300])
        if bits:
            lines.append("• حالة الحقل/المزرعة: " + "، ".join(bits))
        context_pack = _extract_ai_context_pack(fs)
        if (
            context_pack
            and "field_facts" in context_pack
            and (
                for_external_redaction
                or any(
                    fs.get(k, context_pack.get(k)) != context_pack.get(k)
                    for k in ("tenant_id", "field_id")
                )
                or not isinstance(context_pack["field_facts"], dict)
                or (
                    "season_id" in fs
                    and fs["season_id"] != context_pack["field_facts"].get("season_id")
                )
            )
        ):
            context_pack = {k: v for k, v in context_pack.items() if k != "field_facts"}
        lines.extend(_ai_context_memory_lines(context_pack, question=question))
    return "\n".join(lines) if lines else "لا تتوفّر أدلّة كافية من RAG/KG/حالة الحقل."


def validate_advisor_request_scope(
    req: Any, x_tenant_id: str | None, x_agent_token: str | None
) -> str:
    # SEC-3: the gateway-injected X-Tenant-Id is the ONLY tenant source of truth.
    # A body tenant_id may only echo it (never override); missing header or a body
    # mismatch fails closed with 403.
    try:
        tenant_id = resolve_trusted_tenant(x_tenant_id, req.tenant_id)
    except TrustedTenantError as exc:
        raise HTTPException(403, exc.code) from exc

    if getattr(req, "voice_read_only", False) is True and (
        not req.field_id or req.tool_calls or req.current_field_state is not None
    ):
        raise HTTPException(403, "voice_read_only_request_invalid")

    # S2 — يُرفَض المعرّف غير القانونيّ قبل أيّ نداءٍ تابع (الموديل يفرضه أيضاً).
    if req.field_id and not is_canonical_field_id(req.field_id):
        raise HTTPException(422, "invalid_field_id")

    # Public callers must use the owner's canonical field context. Only an internal
    # caller proving possession of the service token may supply a context pack.
    service_token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if req.current_field_state is not None and not service_token_ok(x_agent_token, service_token):
        raise HTTPException(403, "current_field_state_requires_service_token")
    if req.current_field_state is not None:
        # After authenticating the service, check the supplied field and
        # tenant in both parts of its context before either retrieval hop.
        for source in (req.current_field_state, _extract_ai_context_pack(req.current_field_state)):
            if isinstance(source, dict) and (
                source.get("tenant_id", tenant_id) != tenant_id
                or source.get("field_id", req.field_id) != req.field_id
            ):
                raise HTTPException(403, "current_field_state_scope_mismatch")
    return tenant_id


def _require_voice_policy(pack: dict[str, Any] | None, tenant_id: str) -> None:
    envelope, refusal = policy_envelope.enforce_request(pack)
    if (
        refusal is not None
        or envelope is None
        or envelope.get("tenant_id") != tenant_id
        or envelope.get("contract") != "sahool.ai_policy_envelope"
        or type(envelope.get("contract_version")) is not int
        or envelope["contract_version"] != 2
        or envelope.get("version") != "v52"
        or envelope.get("policy_mode") != "local_only"
        or envelope.get("external_llm_allowed") is not False
        or envelope.get("external_tts_allowed") is not False
    ):
        raise HTTPException(403, "voice_local_policy_required")


async def authorize_advisor_replay(
    *,
    tenant_id: str,
    field_id: str,
    voice_read_only: bool,
    actor_headers: dict[str, str] | None = None,
    reclamation_digest: str | None = None,
) -> None:
    """Check current field access without recomputing the owner's projection."""
    path = _FIELD_STATE_PATH.format(field_id=quote(field_id, safe=""))
    signed = _platform_tenant_headers(tenant_id, "GET", path)
    if not AGENT_TOKEN or signed is None:
        raise HTTPException(503, "advisor_replay_authorization_unavailable")
    try:
        async with asyncio.timeout(5.0), httpx.AsyncClient() as client:
            response = await client.get(
                PLATFORM_URL.rstrip("/") + path,
                params={
                    "tenant_id": tenant_id,
                    "replay_authorization": True,
                    **({"reclamation_replay": True} if reclamation_digest is not None else {}),
                    # Older owners ignore replay_authorization but honor this read-only branch.
                    "engine_proposals": True,
                    "ai_context": voice_read_only,
                },
                headers={"X-Agent-Token": AGENT_TOKEN, **signed, **(actor_headers or {})},
                timeout=5.0,
            )
            if response.status_code == 404:
                raise HTTPException(404, "field_not_found")
            if response.status_code in (401, 403):
                raise HTTPException(response.status_code, "advisor_field_access_not_authorized")
            if response.status_code == 409 and reclamation_digest is not None:
                raise HTTPException(409, "advisor_soil_snapshot_unavailable")
            response.raise_for_status()
            replay_scope = response.json()
    except (TimeoutError, httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "advisor_replay_authorization_unavailable") from exc
    if (
        not isinstance(replay_scope, dict)
        or replay_scope.get("status") != "authorized"
        or replay_scope.get("field_id") != field_id
        or (actor_headers and replay_scope.get("user_id") != actor_headers.get("X-User-Id"))
        or replay_scope.get("tenant_id") != tenant_id
    ):
        raise HTTPException(503, "advisor_replay_authorization_unavailable")
    if (
        reclamation_digest is not None
        and replay_scope.get("reclamation_digest") != reclamation_digest
    ):
        raise HTTPException(409, "advisor_soil_snapshot_unavailable")
    if voice_read_only:
        _require_voice_policy(replay_scope, tenant_id)


def _reclamation_line(block: dict) -> str:
    """Render only typed, server-projected facts. Source text stays out of prompts."""
    parts = []
    gypsum, land = block["gypsum"], block["land_capability"]
    if gypsum:
        rate = gypsum["gypsum_t_per_ha"]
        parts.append(f"تقدير الجبس {rate:g} طن/هكتار" if rate is not None else "تعذّر تقدير الجبس")
    if land:
        label = land["capability_class"]
        parts.append(f"صنف قدرة الأرض الإرشادي {label}" if label else "تصنيف الأرض غير مكتمل")
    basis = (
        "افتراضية"
        if any(v and v["input_basis"] == "synthetic" for v in (land, gypsum))
        else "مدخلة يدويًا"
    )
    return " " + "، ".join(parts) + f". بيانات {basis} غير متحققة للتخطيط فقط، ولا تجيز التنفيذ."


async def build_evidence_response(
    req: Any,
    *,
    endpoint_mode: str,
    x_tenant_id: str | None,
    x_agent_token: str | None = None,
    actor_headers: dict[str, str] | None = None,
    save_agent_tool_audit: Callable[[dict[str, Any]], None],
    save_pending_approval: Callable[[dict[str, Any]], None],
    before_owner_write: Callable[[], None] | None = None,
) -> dict[str, Any]:
    from .evidence_answer import EXPOSURE, may_tell_of_an_injury, safe_end, safety_response

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ADVISOR_REQUEST_TIMEOUT_SECONDS
    # Native tools can produce sampling plans, so preserve the owner's validation budget.
    work_deadline = deadline - _EXTENDED_AUDIT_TIMEOUT_SECONDS
    tenant_id = validate_advisor_request_scope(req, x_tenant_id, x_agent_token)
    voice_read_only = getattr(req, "voice_read_only", False) is True
    safety = safety_response(req.question)
    emergency = safety is not None and safety[1] == EXPOSURE
    # Establish the zero-tool voice budget before any evidence dependency runs.
    _envelope_tool_gate: set[str] = set()
    max_tool_rounds = 0 if voice_read_only else 3
    # ADR-0055: no approval is stored before the advice it came from has a persisted receipt.
    held_approvals = HeldApprovals(
        save_audit=save_agent_tool_audit, save_approval=save_pending_approval
    )

    async with httpx.AsyncClient() as client:
        field_state = req.current_field_state
        if emergency and not voice_read_only:
            # The emergency message is independent of field facts. Voice still needs its policy.
            field_state = None
        elif field_state is None:
            try:
                field_timeout = _remaining_seconds(work_deadline, 30.0)
                if field_timeout <= 0:
                    raise TimeoutError
                async with asyncio.timeout(field_timeout):
                    field_state = await _fetch_canonical_field_state(
                        client,
                        tenant_id=tenant_id,
                        field_id=req.field_id,
                        actor_headers=actor_headers,
                        **(
                            {"projection_read_only": True} if before_owner_write is not None else {}
                        ),
                    )
            except TimeoutError as exc:
                field_state = _upstream_unavailable(
                    "platform_request_failed", error_type=type(exc).__name__
                )
        if (
            req.field_id
            and isinstance(field_state, dict)
            and field_state.get("status") in {"unavailable", "not_found"}
        ):
            raise HTTPException(
                502,
                {
                    "dependency": "canonical-field-state",
                    "field_id": req.field_id,
                    "detail": field_state,
                    "policy": "field-specific advice fails closed when field context is unavailable",
                },
            )

        if req.field_id and req.current_field_state is None and isinstance(field_state, dict):
            from .field_answer import product_scope_matches, scoped_tree

            # Outcome history has its own optional-block redaction contract. Apply it
            # before checking the rest of the snapshot, including nested identities.
            pack = _extract_ai_context_pack(field_state)
            if pack and not scoped_tree(pack.get("outcomes_context"), req.field_id, tenant_id):
                redacted = {"available": False, "unavailable_reason": "outcome_unverified"}
                clean = {**pack, "outcomes_context": redacted}
                field_state = (
                    clean if pack is field_state else {**field_state, "ai_context_pack": clean}
                )

            if not product_scope_matches(field_state, req.field_id, tenant_id):
                # Discard the whole snapshot before annotations, prompts and tools.
                field_state = {"field_id": req.field_id, "status": "scope_conflict"}

        # What the platform read the field as, for the receipt of this advice: from its own answer
        # only, and no evidence, so no tool, prompt or annotation gets it.
        field_digest = None
        if isinstance(field_state, dict) and FIELD_DIGEST_KEY in field_state:
            field_state = dict(field_state)
            read = field_state.pop(FIELD_DIGEST_KEY)
            field_digest = read if req.current_field_state is None else None

        # A service-supplied context, historical scene or voice session cannot assert
        # current measurements. Rebuild this block before any tool, raw annotation or prompt.
        if isinstance(field_state, dict) and "field_facts" in field_state:
            field_state = {k: v for k, v in field_state.items() if k != "field_facts"}
        pack = _extract_ai_context_pack(field_state)
        if pack and "field_facts" in pack:
            clean = {k: v for k, v in pack.items() if k != "field_facts"}
            if (
                req.current_field_state is None
                and not voice_read_only
                and not req.selected_imagery_date
                and field_state.get("schema_version") == "canonical_field_state.v1"
                and field_state.get("field_id") == req.field_id
                and field_state.get("tenant_id", tenant_id) == tenant_id
                and pack.get("tenant_id") == tenant_id
                and pack.get("field_id") == req.field_id
                and (snapshot := _fact_snapshot(pack))
                and snapshot["season_id"] == field_state.get("season_id")
            ):
                clean["field_facts"] = snapshot
            field_state = {**field_state, "ai_context_pack": clean}

        # Only the owner's live response may supply P3 planning facts. Remove the
        # whole block before tool use, retrieval, generation and raw annotations.
        reclamation = None
        pack = _extract_ai_context_pack(field_state)
        if pack and "reclamation_evidence" in pack:
            stripped = dict(pack)
            block = stripped.pop("reclamation_evidence")
            field_state = (
                stripped if pack is field_state else {**field_state, "ai_context_pack": stripped}
            )
            if (
                req.current_field_state is None
                and not voice_read_only
                and not req.selected_imagery_date
                and pack.get("tenant_id") == tenant_id
                and pack.get("field_id") == req.field_id
                and verified_reclamation(block, tenant_id=tenant_id, field_id=req.field_id)
            ):
                reclamation = block

        # Check the current owner-fetched policy BEFORE KG/RAG or generation.
        # Voice's local-only boundary is independent of a tenant's tool grants.
        if voice_read_only:
            _require_voice_policy(_extract_ai_context_pack(field_state), tenant_id)

        if safety:
            reclamation = None
        # The tenant's active season, not the request body, selects the crop.
        retrieval_crop = _trusted_crop_for_retrieval(req.crop, field_state, req.field_id)
        # The same owner read gives a field question its region (never the client's).
        retrieval_region = _trusted_region_for_generation(field_state, req.field_id, tenant_id)
        kg_available = False
        kg_payload = {"edges": []}
        kg_failure = {}
        if retrieval_crop and not emergency:
            kg_timeout = _remaining_seconds(work_deadline, 5.0)
            try:
                async with _dependency_boundary("knowledge-graph", kg_timeout):
                    kg_resp = await client.get(
                        f"{KNOWLEDGE_GRAPH_URL.rstrip('/')}/v1/edges",
                        params={"subject_id": retrieval_crop},
                        # C2: sign the verified tenant for knowledge-graph's C5 read guard;
                        # the owner-canonical crop scopes reference retrieval, never the client crop.
                        headers=_hop_tenant_headers(
                            "KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY",
                            "knowledge-graph",
                            tenant_id,
                            "GET",
                            "/v1/edges",
                        ),
                        timeout=kg_timeout,
                    )
            except HTTPException as exc:
                # Only field-grounded advice can continue without the reference graph.
                if (
                    not req.field_id
                    or not field_state
                    or not isinstance(
                        exc.__cause__, (TimeoutError, httpx.NetworkError, httpx.TimeoutException)
                    )
                ):
                    raise
                correlation_id = uuid.uuid4().hex
                kg_failure = {
                    "reason_code": exc.detail["reason_code"],
                    "correlation_id": correlation_id,
                    "upstream_status": None,
                }
                logger.warning("KG transport unavailable correlation_id=%s", correlation_id)
            else:
                if kg_resp.status_code in (401, 403) or kg_resp.status_code >= 500:
                    raise _dependency_http_failure("knowledge-graph", kg_resp.status_code)
                kg_available = kg_resp.status_code < 400
                kg_payload = kg_resp.json() if kg_available else {"edges": []}
        retrieval_query, graph_terms = _graph_conditioned_retrieval_query(req.question, kg_payload)

        rag_resp: httpx.Response | None = None
        rag_retrieval: dict[str, Any] = {"available": True}
        if emergency:
            rag_retrieval = {"available": False, "reason_code": "human_exposure_not_searched"}
        else:
            rag_timeout = _remaining_seconds(work_deadline, 10.0)
            try:
                async with _dependency_boundary("rag-retrieval", rag_timeout):
                    rag_resp = await client.post(
                        f"{RAG_BASE_URL.rstrip('/')}/v1/search",
                        json={
                            "tenant_id": tenant_id,
                            "query": retrieval_query,
                            "crop": retrieval_crop,
                            "field_id": req.field_id,
                            # A field question sends no region filter: retrieval matches region
                            # exactly and drops tenant chunks without region metadata, so the
                            # owner region is applied only by the reference-approval gate. The
                            # client's region never narrows a field question.
                            "region": None if req.field_id else req.region,
                            "source_type": None,
                            "final_k": req.final_k,
                        },
                        # SEC-3: sign the trusted tenant so rag-retrieval enforces the same
                        # source-of-truth guard on this internal service-to-service call.
                        headers={
                            "X-Agent-Token": AGENT_TOKEN,
                            **_hop_tenant_headers(
                                "RAG_RETRIEVAL_TENANT_ASSERTION_KEY",
                                "rag-retrieval",
                                tenant_id,
                                "POST",
                                "/v1/search",
                            ),
                        },
                        timeout=rag_timeout,
                    )
            except HTTPException as exc:
                detail = exc.detail
                if (
                    not isinstance(exc.__cause__, (TimeoutError, httpx.TransportError))
                    or exc.status_code not in (502, 504)
                    or not isinstance(detail, dict)
                    or detail.get("dependency") != "rag-retrieval"
                    or detail.get("reason_code")
                    not in ("advisory_dependency_unavailable", "advisory_dependency_timeout")
                ):
                    raise
                # Transport errors have no HTTP response. An absent optional RAG host must
                # not prevent field-state advice. Never degrade an upstream HTTP 401/403:
                # those are processed below and remain fail-closed.
                correlation_id = uuid.uuid4().hex
                transport_reason = detail["reason_code"]
                logger.warning(
                    "advisory rag-retrieval degraded transport_reason=%s correlation_id=%s",
                    transport_reason,
                    correlation_id,
                )
                rag_retrieval = {
                    "available": False,
                    "reason_code": "rag_transport_unavailable",
                    "upstream_status": None,
                    "transport_reason": transport_reason,
                    "correlation_id": correlation_id,
                }
            if rag_resp is not None:
                if rag_resp.status_code in _RAG_DEGRADABLE_STATUSES:
                    rag_retrieval = _rag_unavailable(rag_resp)
                elif rag_resp.status_code >= 400:
                    raise _dependency_http_failure("rag-retrieval", rag_resp.status_code)

    from shared.ai.seed_claims import partition_generation_references

    rag_available = rag_retrieval["available"] is True
    rag_payload = rag_resp.json() if rag_available else {"annotations": []}
    # Never send reference text outside the approved scope or an active operator pilot.
    from shared.ai.rag_rollout import restrict

    applicability = {
        "jurisdiction": _owner_jurisdiction(field_state, req.field_id, tenant_id),
        **_generation_scope(req, retrieval_crop, retrieval_region),
    }
    usable, unreviewed = partition_generation_references(
        rag_payload.get("annotations") or [], **applicability
    )
    usable, unreviewed = restrict(
        usable,
        unreviewed,
        {"tenant_id": tenant_id, "field_id": req.field_id, **applicability},
        rag_payload.get("profile_sha256"),
        receipt=rag_retrieval,
    )
    # Do not publish even an approved application excerpt beside a refusal, nor beside a question
    # that may tell of somebody hurt.
    withheld = safety or (endpoint_mode == "chat" and may_tell_of_an_injury(req.question))
    rag_payload = {**rag_payload, "annotations": [] if withheld else usable}
    if safety:
        # Keep trace identifiers, not instructions or product names from graph metadata.
        kg_payload = {
            "edges": [
                {"subject_id": retrieval_crop, "edge_id": edge["edge_id"]}
                for edge in kg_payload.get("edges", [])
                if isinstance(edge, dict) and edge.get("edge_id")
            ]
        }
        graph_terms = []
    annotations = {
        "rag": rag_payload.get("annotations", []),
        "unverified_seed_references": unreviewed,
        "knowledge_graph": kg_payload.get("edges", []),
        # KG can change retrieval selection and reference IDs, but contributes
        # no measurement confidence and holds no decision authority.
        "graph_retrieval_expansion": {
            "mode": "reference_only",
            "terms": graph_terms,
            "decision_authority": "none",
            "evidence_authority": "indirect_unverified_evidence_influence",
            "evidence_influence_paths": [
                "expansion_terms_change_rag_query_selection",
                "kg_edges_enter_evidence_ids",
                "kg_edges_are_reference_only",
            ],
            "governed_relations_only": sorted(RETRIEVAL_CONTEXT_RELATIONS),
            # يفرّق «KG غاب» عن «KG لم يجد»: كلاهما `edges: []` ولا يُميَّزان بغيره.
            "knowledge_graph_available": kg_available,
            **kg_failure,
        },
        # W0-02: "RAG absent" is declared, never disguised as "RAG found nothing".
        "rag_retrieval": rag_retrieval,
        "canonical_field_state": field_state,
    }
    # Safety invariant: this runtime explains and gathers evidence only. It must not emit decision-shaped outputs.
    assert_no_decision_keys(
        {"rag": annotations["rag"], "knowledge_graph": annotations["knowledge_graph"]},
        layer="ai_agronomist_annotations",
    )

    ai_pack = _extract_ai_context_pack(field_state)
    # V52 — Tenant AI Policy Envelope: the platform is the policy authority; this consumer
    # enforces the envelope carried in the pack (it never opens the DB for policy). Absent/
    # invalid envelope ⇒ fail-closed refusal (no external LLM, envelope tool-gate closed).
    _envelope, _envelope_refusal = policy_envelope.enforce_request(ai_pack)
    # Missing/malformed tenant envelope must never become allowed_tools=None:
    # tool_loop treats None as a backwards-compatible unrestricted envelope gate.
    if not voice_read_only:
        _envelope_tool_gate = policy_envelope.enforced_allowed_tools(_envelope)
    policy_envelope_decision: dict[str, Any] = _envelope_refusal or {
        "decision": policy_envelope.DECISION_ALLOWED,
        "reason": "policy_envelope_valid",
        "policy_mode": (_envelope or {}).get("policy_mode"),
        "version": (_envelope or {}).get("version"),
    }
    evidence_ids = _extract_evidence_ids(rag_payload, kg_payload) + _field_memory_evidence_ids(
        ai_pack
    )
    day = req.selected_imagery_date
    scene_indices = (
        _scene_indices_on_date(ai_pack, day, field_id=req.field_id, tenant_id=tenant_id)
        if day
        else set()
    )
    if scene_indices:
        evidence_ids.append(f"field-memory:{req.field_id}:imagery-date:{day}")
    # The event owner accepts this same public evidence budget and persists the whole list.
    evidence_ids = list(dict.fromkeys(evidence_ids))[:MAX_ADVICE_EVIDENCE_IDS]
    if reclamation:
        receipt = f"soil-service:reclamation:{reclamation['evidence_digest']}"
        if len(evidence_ids) >= MAX_ADVICE_EVIDENCE_IDS:
            reclamation = None
        elif receipt not in evidence_ids:
            evidence_ids.append(receipt)
    history = _outcome_history(ai_pack, tenant_id, req.field_id, evidence_ids)
    none_recorded = _no_outcomes_recorded(ai_pack, tenant_id, req.field_id)
    # Keep one evidence boundary for output, inference, audit and public annotations.
    # Do not mutate the source pack, which the owner may reuse.
    outcomes = ai_pack.get("outcomes_context") if ai_pack else None
    # Preserve the owner's explicit unavailable reason when there is no data.
    unavailable = (
        isinstance(outcomes, dict)
        and outcomes.get("available") is False
        and outcomes.get("total") == 0
        and "summary" not in outcomes
    )
    if history is None and outcomes is not None and not (unavailable or none_recorded):
        prefix = f"field-memory:{ai_pack.get('field_id') or 'field'}:outcomes:"
        evidence_ids = [item for item in evidence_ids if not item.startswith(prefix)]
        embedded = ai_pack is not field_state
        ai_pack = {
            **ai_pack,
            "outcomes_context": {"available": False, "unavailable_reason": "outcome_unverified"},
        }
        field_state = {**field_state, "ai_context_pack": ai_pack} if embedded else ai_pack
        annotations["canonical_field_state"] = field_state
    evidence_sources = _evidence_sources(
        rag_payload,
        kg_payload,
        field_state,
        rag_retrieval=rag_retrieval,
        held_reference_count=len(unreviewed),
        references_withheld=bool(withheld and usable),
        knowledge_graph_available=kg_available,
        knowledge_graph_queried=bool(retrieval_crop),
    )
    if reclamation:
        evidence_sources.append(
            {
                "key": "reclamation",
                "label_ar": "تقييم استصلاح الأرض للتخطيط",
                "available": True,
                "count": 1,
                "evidence_id": receipt,
            }
        )
    confidence, confidence_unscored = _confidence_assessment(field_state)
    available_sources = [s["label_ar"] for s in evidence_sources if s.get("available")]
    answer_ar = (
        "المصادر المتاحة: " + "، ".join(available_sources) + "."
        if available_sources
        else "لم تتوفر أدلة كافية للإجابة عن السؤال."
    )
    answer_gap = None
    focused = None
    eligible_indices = scene_indices
    review_only = False
    planting = False
    if day:
        answer_ar = (
            f"تتضمن تواريخ الالتقاط المحمّلة مشهداً بتاريخ {day}."
            if scene_indices
            else f"تعذّر إثبات وجود مشهد بتاريخ {day} من تواريخ الالتقاط المحمّلة."
        )
    if not safety and endpoint_mode == "chat" and not voice_read_only:
        from .evidence_answer import (
            _PERSON_END,
            ASK_WHAT,
            REVIEW_ONLY,
            evidence_lead,
            permits_measurement_selection,
        )

        lead, answer_gap = evidence_lead(
            req.question,
            owner_state=field_state if req.current_field_state is None else None,
            field_id=req.field_id,
            tenant_id=tenant_id,
            dated=bool(day),
            gypsum_available=bool(
                reclamation
                and reclamation["gypsum"]
                and reclamation["gypsum"]["gypsum_t_per_ha"] is not None
            ),
            reference_status=next(
                (s.get("result_status") for s in evidence_sources if s.get("key") == "rag"), None
            ),
        )
        from .field_answer import dated_indices, field_answer, planting_answer, planting_question

        if day and scene_indices:
            eligible_indices = dated_indices(
                req.question, field_state, scene_indices, req.field_id, tenant_id
            )
        planting = (
            not day
            and not reclamation
            and answer_gap in {"question_needs_context", "surface_sample_verification_required"}
            and planting_question(req.question)
        )
        if req.current_field_state is None:
            focused = field_answer(
                req.question,
                answer_gap,
                state=field_state,
                field_id=req.field_id,
                tenant_id=tenant_id,
                day=day,
                scene_indices=eligible_indices,
                evidence_ids=evidence_ids,
                harvest=_harvest_measure(ai_pack) if ai_pack else None,
            )
        if planting:
            planned = planting_answer(
                req.question,
                owner=req.current_field_state is None,
                ordinary=focused,
                lead="" if lead.startswith(ASK_WHAT) else lead,
                state=field_state,
                field_id=req.field_id,
                tenant_id=tenant_id,
                day=None,
                scene_indices=(),
                evidence_ids=evidence_ids,
                harvest=None,
            )
            if _PERSON_END in lead and _PERSON_END not in planned.text:
                planned = replace(planned, text=planned.text + _PERSON_END)
            focused = planned
        review_only = (
            answer_gap in REVIEW_ONLY
            or answer_gap == "question_needs_context"
            or (not day and focused is not None)
            or not permits_measurement_selection(req.question, dated=bool(day))
        )
        if focused:
            lead, answer_gap = focused.text, focused.gap
            if focused.sources:
                # The answer digest also binds the rendered facts, including their times.
                # No volatile read-time or product hash in the idempotency key.
                if len(evidence_ids) + len(focused.sources) > MAX_ADVICE_EVIDENCE_IDS:
                    lead = "تعذّر إرفاق كل مصادر القياسات بالإيصال. ما القياس الأهم لك؟"
                    answer_gap = "measurement_missing"
                    focused = None
                    review_only = True
                else:
                    evidence_ids.extend(f"field-reading:{source}" for source in focused.sources)
        if lead:
            answer_ar = f"{lead} {answer_ar}"
    if safety or endpoint_mode != "chat" or day or voice_read_only:
        history = None
    else:
        if snapshot := _fact_snapshot(ai_pack):
            answer_ar += " " + " ".join(
                line.removeprefix("  - ") for line in _fact_memory_lines(snapshot, req.question)[:4]
            )
        if history:
            decided = (
                f"عدد النتائج المحسومة {history['evaluated']}. نجحت {history['success']} وفشلت {history['failure']}."
                if history["evaluated"]
                else "لا توجد نتائج محسومة بعد."
            )
            answer_ar += (
                f" بحسب سجلّ توصيات الحقل، {decided} عدد النتائج غير المحسومة {history['unknown']}."
                " هذا السجل إجمالي الحقل ولا يثبت أن التوصية سببت النتيجة أو أنها تشبه الحالة الحالية."
            )
        elif none_recorded:
            answer_ar += " لا توجد نتائج مسجّلة لتوصيات سابقة لهذا الحقل."
        elif isinstance(field_state, dict) and field_state.get("status") == "scope_conflict":
            answer_ar += " تعذّر التحقّق من تطابق سجل الحقل مع نطاق الطلب."
        elif ai_pack and "outcomes_context" in ai_pack:
            answer_ar += " تعذّر التحقّق من نتائج التوصيات السابقة لهذا الحقل."
    if reclamation and endpoint_mode == "chat":
        answer_ar += _reclamation_line(reclamation)
    answer_ar += " أي توصية تنفيذية تحتاج تقييماً من منسّق ذكاء الحقل والحواجز."

    if safety:
        answer_ar, answer_gap = safety
        annotations.pop("canonical_field_state", None)
        review_only = True

    if endpoint_mode == "chat" and not safety and not voice_read_only:
        # Bind the boundary to the answer sent for audit, including dated and focused answers.
        answer_ar += safe_end(req.question)

    # توليد اختياريّ مؤرَّض فوق الأدلّة (مسار OpenRouter/سحابيّ) — خلف راية عامّة +
    # سياسة المستأجِر، بمفتاح من البيئة، مع سقوط آمن إلى جواب الأدلّة أعلاه عند أيّ
    # غياب/فشل. RAG+KG تبقى طبقة التأصيل الأساسيّة (تُمرَّر كأدلّة للنموذج).
    mode = "evidence_only"
    # P1-8: يميّز «evidence-only لأنّ التوليد لم يُحاوَل» عن «حُوصِر بالسياسة» عن «حُوول وفشل» —
    # حتّى لا يبدو الجواب المُدهوَر (فشل مزوّد) كأنّه evidence-only بالتصميم. شفافيّة، لا تغيير سلوك.
    generation_status = "not_attempted"
    # AI-GENERATION-ATTRIBUTED-TO-SUPPRESSED-OUTPUT-01: ما **حُووِل** (قياس) منفصلٌ عمّا **عُرِض**
    # (نسبة). النموذجُ الذي أُخمِد خرجُه لا يُنسَب إليه الجوابُ الظاهر — الواجهةُ ترسم
    # «المزوّد · النموذج» على كلّ جوابٍ يحمل ``generation_provider``.
    generation_attempted_model: str | None = None
    generation_attempted_provider: str | None = None
    provider_tool_calls: list[dict[str, Any]] = []
    provider_pending_approvals: list[dict[str, Any]] = []
    provider_tool_truncated = False
    provider_tool_rounds = 0
    model_output = None
    # F8 — stored owner-engine proposals, shown for specialist review only (flag OFF by
    # default). Read from the platform; never computed here, never given to the model below
    # (its candidate list stays empty), never approved, executed or written.
    from .engine_proposal_client import fetch_engine_proposals

    if safety:
        from shared.ai.engine_proposal_review import review_envelope

        engine_proposals = review_envelope(
            tenant_id=tenant_id, field_id=req.field_id, enabled=False, reason_codes=[answer_gap]
        )
    else:
        engine_proposals = await fetch_engine_proposals(
            tenant_id=tenant_id,
            field_id=req.field_id,
            endpoint_mode=endpoint_mode,
            platform_url=PLATFORM_URL,
            agent_token=AGENT_TOKEN,
            sign=_platform_tenant_headers,
            actor_headers=actor_headers,
            voice_read_only=voice_read_only,
            deadline=work_deadline,
        )
    generate_chat = endpoint_mode == "chat" and not planting and _generation_allowed(tenant_id)
    selection = None
    dated_measured = False
    if (
        not safety
        and req.field_id
        and isinstance(field_state, dict)
        and (generate_chat or scene_indices)
    ):
        try:
            selection = model_selection_context(
                tenant_id=tenant_id, field_id=req.field_id, state=field_state, candidates=[]
            )
            if day:
                dated_paths = _dated_spectral_paths(field_state, day, eligible_indices)
                # Wider than the selection: the typed answer tells an index that generation may not.
                dated_measured = bool(
                    dated_paths & fact_catalog(field_state, field_id=req.field_id).keys()
                )
                selection["available_claims"] = [
                    claim for claim in selection["available_claims"] if claim["path"] in dated_paths
                ]
            if not selection["available_claims"]:
                selection = None
        except AdvisoryRejected:
            selection = None
    if generate_chat:
        _policy_for_generation = normalize_policy(TENANT_POLICY.get_policy(tenant_id))
        # Resolve the provider up-front so the envelope gates generation fail-closed:
        # a missing/invalid envelope blocks local and external providers; a valid
        # local_only envelope permits local generation while blocking external calls.
        _cfg = ai_generation.resolve_generation(req.model)
        _external = _cfg is not None and ai_generation.config_is_external(_cfg)
        _gen_gate = policy_envelope.gate_generation(
            _envelope,
            external=_external,
            provider=_cfg.provider if _cfg is not None else None,
            model=_cfg.model if _cfg is not None else None,
        )
        policy_envelope_decision = _gen_gate
        if voice_read_only and _external:
            raise HTTPException(403, "voice_external_generation_forbidden")
        if safety:
            gen = None
        elif _gen_gate["decision"] == policy_envelope.DECISION_BLOCKED:
            # Fail-closed: do not call a generation provider; stay on the evidence-only answer.
            gen = None
            generation_status = "blocked_by_policy"
        elif day and selection is None:
            gen = None
            if not dated_measured:
                generation_status = "insufficient_dated_evidence"
            elif focused:
                # The owners' own reading, told with its day: the model was not asked, not switched off.
                generation_status = "answered_by_measurement"
        elif loop.time() >= work_deadline:
            gen = None
            generation_status = "request_deadline_exceeded"
        else:
            # Envelope is authoritative for data sharing: drive the existing redaction path
            # from the envelope's policy_mode (compose, don't duplicate).
            if _external and _gen_gate.get("policy_mode"):
                _policy_for_generation = dict(_policy_for_generation)
                _policy_for_generation["data_sharing_level"] = _gen_gate["policy_mode"]
            # For a selected scene, the context and tool budget exclude undated and current
            # measurements from other days. The owner still revalidates the original digest.
            context_text = (
                f"تاريخ التقاط المشهد المطلوب: {day}."
                if day
                else _grounding_context_text(
                    annotations,
                    for_external_redaction=_gen_gate.get("requires_redaction") is True,
                    question=req.question,
                )
            )
            if selection is not None:
                context_text += "\n\n" + json.dumps(selection, ensure_ascii=False)
            gen = await ai_generation.generate(
                req.question,
                context_text,
                req.model,
                policy=_policy_for_generation,
                allowed_capabilities=_policy_for_generation.get("allowed_capabilities"),
                tool_fetcher=_build_agent_tool_fetcher(
                    field_state=field_state, ai_pack=ai_pack, annotations=annotations
                ),
                tenant_id=tenant_id,
                actor="ai_agronomist",
                timestamp=_utc_timestamp(),
                max_tool_rounds=0 if day else max_tool_rounds,
                audit_saver=held_approvals.audit,
                approval_saver=held_approvals.approval,
                allowed_tools=_envelope_tool_gate,
                request_deadline=work_deadline,
            )
            generation_status = "attempted_failed"
            if _cfg is not None:
                # المحاولةُ تُقاس ولو فشلت (مراجعةٌ مستقلّة): المُهيَّأ هنا، وما أجاب فعلاً يَغلِبه أدناه.
                generation_attempted_provider = _cfg.provider
                generation_attempted_model = _cfg.model
        if gen is not None:
            # Guardrails accepts typed proposals from the decision owner. A
            # retrieved paragraph does not prove that arbitrary model prose is
            # entailed or safe. Keep tool receipts, but never publish unchecked
            # free text as a grounded recommendation.
            if gen.text:
                generation_status = (
                    "suppressed_unvalidated_output"
                    if _generation_is_grounded(annotations)
                    else "suppressed_ungrounded"
                )
            generation_attempted_model = gen.model
            if selection is not None and gen.text and not review_only:
                try:
                    parsed = parse_model_output(gen.text)
                    if (
                        parsed["field_id"] == req.field_id
                        and parsed["evidence_fingerprint"] == selection["evidence_fingerprint"]
                        and not parsed["candidate_ids"]
                        and all(
                            claim in selection["available_claims"] for claim in parsed["claims"]
                        )
                    ):
                        model_output = gen.text
                except AdvisoryRejected:
                    pass  # Unstructured or malformed output stays suppressed.
            generation_attempted_provider = gen.provider
            provider_tool_calls = list(gen.tool_calls or [])
            provider_pending_approvals = list(gen.pending_approvals or [])
            provider_tool_truncated = bool(gen.tool_calls_truncated)
            provider_tool_rounds = int(gen.tool_rounds or 0)

    # V57 — وصل حلقة الأدوات بالمسار الحيّ: النموذج/الواجهة قد يطلبان أدوات؛ الـHarness
    # يحكمها بالقدرات والمخاطر. القراءة تُنفّذ من سياق الحقل المتاح؛ الأفعال المؤثّرة
    # تُعاد كطلبات موافقة ولا تُنفَّذ داخل chat.
    # Read tools may run CPU-bound work (k-means zoning, sampling plans), so the loop runs
    # in a worker thread and never blocks the event loop serving other requests.
    _policy_raw = TENANT_POLICY.get_policy(tenant_id)
    _policy = normalize_policy(_policy_raw if isinstance(_policy_raw, dict) else {})
    tool_result = {}
    if not safety:
        tool_result = await tool_loop.run_tool_calls_in_thread(
            req.tool_calls,
            deadline=work_deadline,
            allowed_capabilities=_policy.get("allowed_capabilities"),
            fetcher=_build_agent_tool_fetcher(
                field_state=field_state, ai_pack=ai_pack, annotations=annotations
            ),
            tenant_id=tenant_id,
            actor="ai_agronomist",
            timestamp=_utc_timestamp(),
            audit_saver=held_approvals.audit,
            approval_saver=held_approvals.approval,
            allowed_tools=_envelope_tool_gate,
        )
    # The planner's plans travel with the advice event; the platform hands them to soil-service,
    # which stores the copy before the client can name one of their points on a lab sample.
    sampling_plans = plan_copies_for_platform(
        list(provider_tool_calls) + list(tool_result.get("tool_calls") or []), req.field_id
    )
    # A private summary for the reader, kept out of prompts, tools and ``evidence_ids``. Its
    # digests move with the age of a water product, and an id in that list enters the advice
    # fingerprint: the same question would then write a second receipt (ADR-0055).
    field_view = None
    if (
        not safety
        and os.getenv("ADVISOR_FIELD_EVIDENCE_ENABLED", "false").strip().lower() == "true"
        and endpoint_mode == "chat"
        and req.field_id
        and req.current_field_state is None
        and not day
        and not voice_read_only
    ):
        from .field_evidence_view import build_field_view

        field_view = build_field_view(
            field_state,
            tenant_id=tenant_id,
            field_id=req.field_id,
            evidence_ids=evidence_ids,
            history=history,
        )
    audit_event = await _record_ai_advice_event(
        tenant_id=tenant_id,
        field_id=req.field_id,
        question=req.question,
        evidence_ids=evidence_ids,
        confidence=confidence,
        selected_imagery_date=req.selected_imagery_date,
        endpoint_mode=endpoint_mode,
        deadline=deadline,
        actor_headers=actor_headers,
        # The evidence answer composed here; a validated answer is in the event's validation.
        answer_digest=hashlib.sha256(answer_ar.encode()).hexdigest(),
        **({"before_owner_write": before_owner_write} if before_owner_write is not None else {}),
        **({"model_output": model_output} if model_output is not None else {}),
        **({"soil_sampling_plans": sampling_plans} if sampling_plans else {}),
        **({"field_digest": field_digest} if field_digest else {}),
    )
    if (
        audit_event.get("entity_id", req.field_id or tenant_id) != (req.field_id or tenant_id)
        or audit_event.get("tenant_id", tenant_id) != tenant_id
    ):
        audit_event = {
            "status": "unconfirmed",
            "persisted": False,
            "reason": "owner_receipt_scope_mismatch",
            "advisory_validation": {"status": "blocked"},
        }
    reading_receipt = audit_event.get("persisted") is True and not _receipt_refusal(
        audit_event, req.field_id
    )
    if focused and focused.sources:
        if reading_receipt:
            annotations["reading_sources"] = [
                {
                    "source": key,
                    "product_digest": field_state["evidence_digests"].get(key)
                    or advisory_digest(ai_pack[key]),
                }
                for key in focused.sources
            ]
        else:
            annotations.pop("canonical_field_state", None)
            if generation_status == "answered_by_measurement":
                generation_status = "measurement_receipt_unconfirmed"
            answer_ar = (
                "تعذّر تأكيد حفظ إيصال المشورة، فحجبت قراءات الحقل. أعد المحاولة بعد عودة الخدمة."
            )
            answer_gap = "measurement_value_unverified"
        if not reading_receipt and endpoint_mode == "chat":
            answer_ar += safe_end(req.question)
    # Withhold schedules until the owner confirms the scoped receipt.
    if engine_proposals.get("proposals"):
        from shared.ai.engine_proposal_review import review_envelope

        if not (
            owner_receipt_id(audit_event) is not None
            and audit_event.get("persisted") is True
            and audit_event.get("status") == "recorded"
            and audit_event.get("entity_id") == req.field_id
            and audit_event.get("event_type") == "ai.suggestion.generated"
        ):
            engine_proposals = review_envelope(
                tenant_id=tenant_id,
                field_id=req.field_id,
                enabled=True,
                reason_codes=["advice_receipt_unconfirmed"],
            )
    if field_view and audit_event.get("persisted") is True:
        annotations["field_evidence"] = field_view
    answer_ar, mode, generation_status, audit_event = _finalize_publication(
        audit_event,
        model_output,
        reading_receipt,
        tenant_id,
        req.field_id,
        answer_ar,
        mode,
        generation_status,
        selection,
    )
    validation = audit_event.get("advisory_validation")

    # شفافيّة الـHarness (V55 المرحلة ٥): لقطة رصد صادقة يراها المستخدم — ماذا يرى
    # الوكيل، قدراته، ومستوى مشاركة البيانات. استدعاءات الأدوات فارغة هنا (حلقة
    # الأدوات المُوجَّهة بالنموذج تُوصَل لاحقاً)، لكنّ البنية والرصد حقيقيّان.
    _pack = ai_pack if isinstance(ai_pack, dict) else {}
    _readiness = _pack.get("readiness") or {}
    if day and not scene_indices:
        _raster_state = observation_context.RASTER_UNKNOWN
    elif _readiness.get("imagery_history_absent"):
        _raster_state = observation_context.RASTER_NOT_RENDERED
    elif _readiness.get("complete"):
        _raster_state = observation_context.RASTER_READY
    else:
        _raster_state = observation_context.RASTER_UNKNOWN
    _weather = _pack.get("weather_history") or {}
    observation = observation_context.build_observation(
        field_id=req.field_id,
        selected_date=req.selected_imagery_date,
        raster_state=_raster_state,
        # مصدرُ الطقس كما أعلنته الحزمة (weather-service منذ W1-22) لا اسمُ مزوّدٍ ثابت.
        weather_source=(
            (_weather.get("source") or "weather-service") if _weather.get("available") else None
        ),
        last_api_errors=_readiness.get("warnings"),
        policy=_policy,
    )

    all_tool_calls = list(provider_tool_calls) + list(tool_result.get("tool_calls") or [])
    all_tool_calls = tool_governance.within_answer_budget(all_tool_calls)
    all_pending_approvals = list(provider_pending_approvals) + list(
        tool_result.get("pending_approvals") or []
    )
    all_tool_calls, all_pending_approvals, withheld = await asyncio.to_thread(
        held_approvals.settle,
        all_tool_calls,
        all_pending_approvals,
        audit_event,
        field_id=req.field_id,
    )
    harness = harness_transparency.build_transparency(
        observation=observation,
        tool_calls=all_tool_calls,
        pending_approvals=all_pending_approvals,
    )

    generation_surfaced = generation_status == "validated_structured_facts"
    response = {
        "status": "ok",
        "mode": mode,
        # P1-8: تمييز صريح لسبب evidence-only (لم يُحاوَل/حُوصِر بالسياسة/حُوول وفشل/نجح).
        "generation_status": generation_status,
        "endpoint_mode": endpoint_mode,
        "answer_ar": answer_ar,
        "message": answer_ar,
        "tenant_id": tenant_id,
        "field_id": req.field_id,
        "retrieval_crop": retrieval_crop,
        "selected_imagery_date": day,
        "selected_imagery_scene_verified": bool(scene_indices) if day else None,
        "selected_imagery_measurements_available": dated_measured if day else None,
        "selected_model": req.model,
        **({"field_outcome_history": history} if history and not generation_surfaced else {}),
        **({"reclamation_evidence": reclamation} if reclamation else {}),
        # النسبةُ للجواب الظاهر فقط؛ المحاولةُ تبقى مقيسةً في ``generation_attempted_*``.
        "generation_surfaced": generation_surfaced,
        "generation_model": generation_attempted_model if generation_surfaced else None,
        "generation_provider": generation_attempted_provider if generation_surfaced else None,
        "generation_attempted_model": generation_attempted_model,
        "generation_attempted_provider": generation_attempted_provider,
        "language": req.language,
        "annotations": annotations,
        "evidence_ids": evidence_ids,
        "evidence_sources": evidence_sources,
        "rag_available": rag_available,
        "rag_unavailable_reason": None if rag_available else rag_retrieval["reason_code"],
        "ai_context_pack_readiness": ai_pack.get("readiness")
        if isinstance(ai_pack, dict)
        else None,
        # V52 — surface the tenant AI policy envelope decision for transparency/audit.
        "policy_envelope_decision": policy_envelope_decision,
        "policy_envelope_present": _envelope is not None,
        "harness": harness,
        "tool_calls": all_tool_calls,
        "tool_audit_unconfirmed": any(
            call.get(tool_loop.TOOL_AUDIT_UNCONFIRMED) is True for call in all_tool_calls
        ),
        "pending_approvals": all_pending_approvals,
        **withheld,
        "tool_calls_truncated": bool(tool_result.get("truncated")) or provider_tool_truncated,
        "provider_tool_rounds": provider_tool_rounds,
        "confidence": confidence,
        "confidence_basis": "owner_reported_evidence_quality",
        "confidence_calibrated": False,
        # Why each canonical product did not count; with ``confidence`` None nothing counted.
        "confidence_unscored": confidence_unscored,
        # The publication boundary is separate from typed decision validation.
        "guardrail_result": _guardrail_result(mode, generation_status),
        "advisory_validation": validation,
        "audit_event": audit_event,
        "decision_authority": "field_intelligence_coordinator",
        "engine_proposals": engine_proposals,
    }
    # A context receipt must never turn an ungrounded answer into an
    # authorization. Preserve owner holds and the independent decision review.
    if snapshot := _fact_snapshot(ai_pack):
        gaps = [f"missing_measurement_{code}" for code in snapshot["blocking"]]
        if not _generation_is_grounded(annotations):
            gaps.append("field_measurements_without_reference")
        if any(row["source"] == "manual" for row in snapshot["observed"].values()):
            gaps.append("manual_measurements_require_decision_review")
        if gaps:
            response["knowledge_gaps"] = gaps
    # M2 — مظروف استشاريّ مُهيكَل مُتحقَّق (مُشتقّ؛ القرار advisory_only — لا يخترعه النموذج).
    # A validated answer supersedes the fallback and its question-specific limitation.
    if answer_gap and not generation_surfaced:
        response["knowledge_gaps"] = list(
            dict.fromkeys([*response.get("knowledge_gaps", []), answer_gap])
        )
    response["advisory"] = advisory_contract.build_advisory_envelope(response)
    response.pop("knowledge_gaps", None)
    return response
