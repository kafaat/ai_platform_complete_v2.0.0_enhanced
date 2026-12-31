#!/usr/bin/env python3
"""
SAHOOL Supervisor Agent — Hybrid Skills + Hierarchical Routing
"""

import logging
import math
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal, Optional

from answer_provenance import TEXT_SOURCES, answer_provenance, provenance_note_ar
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPBearer
from mcp_client import MCPClient, MCPProtocolError
from pydantic import BaseModel, Field, model_validator
from router import MAX_ROUTED_QUERY_CHARS, HierarchicalRouter
from server_facts import (
    FieldOwnerError,
    bind_server_facts,
    facts_needed,
    fetch_field_owner_state,
    request_facts_provenance,
    resolve_server_facts,
)
from skills.advisory_skill import AdvisorySkill
from skills.crop_model_skill import CropModelSkill, plan_economics
from skills.market_skill import MarketSkill
from skills.remote_sensing_skill import RemoteSensingSkill
from tool_contracts import (
    ExecutionJournal,
    SideEffectClass,
    ToolContract,
    ToolRegistry,
    bootstrap_default_tools,
)

from shared.security.access_tokens import decode_access_token
from shared.security.tenant_assertion_headers import (
    TenantAssertionError,
    tenant_assertion_headers,
)

# تسجيل منظّم موحّد (JSON) — طبقة التنسيق الحرجة تستحقّ رؤية كاملة.
try:
    from shared.logging_config import setup_logging

    logger = setup_logging("supervisor-agent")
except ImportError:
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger("supervisor-agent")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # بدء التشغيل
    logger.info("بدء supervisor-agent")
    yield
    # الإيقاف: أغلق عملاء httpx لتجنّب تسرّب الاتّصالات (async resource leak)
    try:
        await mcp_client.close()
        logger.info("أُغلقت عملاء MCP بنظافة")
    except Exception as e:  # noqa: BLE001
        logger.warning("تعذّر إغلاق عملاء MCP: %s", type(e).__name__)


app = FastAPI(title="SAHOOL Supervisor Agent", version="2026.1", lifespan=lifespan)
security = HTTPBearer(auto_error=False)
# المُصدِرون الداخليّون المسموح بهم — يُفرَض بعد فكّ التوكن (تدقيق B: iss لم يُفحَص).
_ALLOWED_ISS = {"sahool-auth", "sahool-platform"}

# تحصين الإنتاج (fail-closed، تماثُل مع auth/المنصّة): RS256 إلزاميّ — HS256 سرّ متماثل
# مشترَك لا يُنهي shared trust domain (أيّ خدمة تحمله تُزوّر توكناً). في الإنتاج بلا
# JWT_PUBLIC_KEY نرفض الإقلاع ما لم يُعطَّل صراحةً (مهرب ترحيل SAHOOL_ALLOW_HS256_IN_PROD=1).
if (
    not os.getenv("JWT_PUBLIC_KEY", "").strip()
    and os.getenv("SAHOOL_ENV", "development").strip().lower() == "production"
    and os.getenv("SAHOOL_ALLOW_HS256_IN_PROD", "").strip().lower()
    not in {"1", "true", "yes", "on"}
):
    raise RuntimeError(
        "RS256 مطلوب في الإنتاج: اضبط JWT_PUBLIC_KEY (HS256 لا يُنهي shared trust domain). "
        "للترحيل المؤقّت فقط: SAHOOL_ALLOW_HS256_IN_PROD=1."
    )

mcp_client = MCPClient(
    servers={
        "sentinel-hub": os.getenv("MCP_SENTINEL_HUB_URL", "http://sahool-sentinel-hub-mcp:8000"),
        "weather": os.getenv("MCP_WEATHER_URL", "http://sahool-weather-mcp:8000"),
        "wofost": os.getenv("MCP_WOFOST_URL", "http://sahool-wofost-mcp:8000"),
        "market": os.getenv("MCP_MARKET_URL", "http://sahool-market-mcp:8000"),
    },
)

# بوّابة القرار المركزيّة — التوصيات تمرّ عبرها (حَوكمة موحّدة)
GUARDRAILS_URL = os.getenv("GUARDRAILS_URL", "http://sahool-guardrails-engine:8000")
# المنصّة — لجلب الحالة القانونيّة للحقل (Canonical Field State) وإرفاقها بسياق
# الحَوكمة، فتمرّ قرارات guardrails عبر مصدر الحقيقة الواحد. نعتمد PLATFORM_SERVICE_URL
# (نفس اسم field_intelligence_adapters) مع PLATFORM_URL توافقاً خلفيّاً.
PLATFORM_URL = os.getenv(
    "PLATFORM_SERVICE_URL", os.getenv("PLATFORM_URL", "http://sahool-platform:8000")
)


def _platform_tenant_headers(
    tenant_id, path: str, *, bearer: str | None = None
) -> dict[str, str] | None:
    """W0-05: signed tenant headers for the platform's internal state route, or None.

    ``tenant_id`` is always the tenant of the verified bearer (callers pass the token's
    tenant, never the body's), so the assertion speaks only for a tenant this agent proved.
    The owner verifies the original bearer to resolve the user's current farm grants.
    """
    key = os.getenv("PLATFORM_TENANT_ASSERTION_KEY", "")
    if not key:
        return None
    try:
        headers = tenant_assertion_headers(
            key=key,
            key_id=os.getenv("PLATFORM_TENANT_ASSERTION_KEY_ID", "current"),
            service="supervisor-agent",
            tenant_id=str(tenant_id),
            method="GET",
            path=path,
        )
    except TenantAssertionError:
        return None
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    return headers


async def _fetch_field_state(client, field_id, tenant_id, *, bearer: str | None = None):
    """Read field state with the user's current scope or legacy service-only access."""
    if not field_id or not tenant_id:
        return None
    return await fetch_field_owner_state(
        client,
        field_id=field_id,
        tenant_id=tenant_id,
        platform_url=PLATFORM_URL,
        signed_headers=partial(_platform_tenant_headers, bearer=bearer),
        require_scope=bool(bearer),
    )


def bind_field_context(context, field_state):
    """Bind fetched canonical evidence; strip body-supplied trust and credential fields.

    Ordinary user context is preserved, but cannot impersonate server evidence.
    """
    out = {k: v for k, v in (context or {}).items() if not k.startswith("_") and k != "field_state"}
    if not field_state:
        return out
    out["field_state"] = field_state
    rs = field_state.get("remote_sensing") or {}
    if rs.get("available") and rs.get("ndvi_mean") is not None:
        out.setdefault("ndvi_mean", rs.get("ndvi_mean"))
    inputs = field_state.get("inputs") or {}
    if inputs.get("weather_age_hours") is not None:
        out.setdefault("weather_age_hours", inputs.get("weather_age_hours"))
    return out


skill_libraries = {
    "remote_sensing": RemoteSensingSkill(mcp_client),
    "crop_model": CropModelSkill(mcp_client),
    "market": MarketSkill(mcp_client),
    "advisory": AdvisorySkill(mcp_client),
}

router = HierarchicalRouter(skill_libraries)


class AgentQuery(BaseModel):
    query: str = Field(
        ...,
        min_length=1,
        max_length=MAX_ROUTED_QUERY_CHARS,
        description="استعلام المزارع/المهندس بالعربية أو الإنجليزية",
    )
    field_id: str | None = None
    user_id: str
    tenant_id: str
    context: dict[str, Any] | None = Field(default_factory=dict)
    preferred_objectives: list[str] = Field(default=["balanced"])


class AgentResponse(BaseModel):
    response_ar: str
    response_en: str | None = None
    structured_data: dict[str, Any] | None = None
    actions_triggered: list[str] = Field(default_factory=list)
    governance: dict[str, Any] | None = None  # قرار البوّابة لو الإجراء قابل للتنفيذ
    # Confidence in the answer. Nothing on this route calibrates one, so it is 0.0; the
    # intent classifier's score is `intent_confidence` and says only which skill was called.
    confidence: float = Field(0.0, ge=0, le=1)
    intent_confidence: float | None = Field(None, ge=0, le=1)
    confidence_calibrated: Literal[False] = False
    requires_human_review: Literal[True] = True
    # Where response_ar came from: template | validated_facts | evidence_only |
    # system_notice | undeclared (see answer_provenance.py).
    text_source: str = "undeclared"
    generation_status: str = "not_reported"
    provenance_note_ar: str = ""
    # True when response_ar is unvalidated model output (local LLM + RAG), not a
    # governed recommendation or a curated template.
    ai_generated: bool = False
    sources: list[str] = Field(default_factory=list)
    # W2-17: where crop/cultivar/seeding/weather came from (server owners on the trusted path)
    # and which body keys were ignored.
    facts_provenance: dict[str, Any] | None = None
    processing_time_ms: int
    invocation_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _always_state_origin(self) -> "AgentResponse":
        if self.text_source not in TEXT_SOURCES:
            self.text_source = "undeclared"
        if not self.provenance_note_ar:
            self.provenance_note_ar = provenance_note_ar(self.text_source, self.generation_status)
        return self


async def _get_current_user(credentials: Optional = Depends(security)):
    if not credentials:
        raise HTTPException(401, "Authentication required")
    secret = os.getenv("JWT_SECRET", "")
    _pub = os.getenv("JWT_PUBLIC_KEY", "").strip()
    # فشل-مغلق: لا نقبل توكنات بمفتاح فارغ (كان يقبل أيّ توكن مزوّر)
    if not _pub and len(secret) < 32:
        raise HTTPException(503, "JWT_SECRET غير مضبوط — الخدمة معطّلة بأمان")
    try:
        # RS256 (public key) لو مضبوط، وإلّا HS256 fallback
        _vkey = _pub if _pub else secret
        _valg = "RS256" if _pub else "HS256"
        # FIX (اتّساق audience): auth/platform يُصدران aud="sahool" وmcp يتطلّبه.
        # الفكّ بلا audience يرمي InvalidAudienceError ويرفض توكنات auth الصالحة.
        payload = decode_access_token(
            credentials.credentials,
            _vkey,
            algorithm=_valg,
            backend="pyjwt",
            site="supervisor-agent:_get_current_user",
        )
        # تدقيق B: افرض المُصدِر بعد فكّ ناجح — مُصدِر مجهول ⇒ 401 كتوكن غير صالح.
        if payload.get("iss") not in _ALLOWED_ISS:
            raise ValueError("Invalid token issuer")
        payload["_mcp_bearer"] = credentials.credentials
        return payload
    except Exception as e:
        # عدم كشف المعلومات: نُرجِع رسالة عامّة للعميل (لا تفاصيل PyJWT الداخليّة
        # كأيّ فحص فشل) حتى لا نُسرّب أيّ مؤشّر يُسهّل التزوير. السبب الحقيقيّ
        # يُسجَّل خادميّاً للمراقبة فقط، مع الحفاظ على سلسلة الاستثناء (from e).
        logger.warning("JWT verification failed: %s", e)
        raise HTTPException(401, "Invalid token") from e


def _degraded_response(
    start_time: datetime,
    domain: str,
    reason: str = "circuit_open",
    facts_provenance: dict[str, Any] | None = None,
    *,
    intent_confidence: float | None = None,
    invocation_ids: list[str] | None = None,
) -> AgentResponse:
    """تدهور لطيف: خدمة MCP خلفيّة متعطّلة (القاطع مفتوح). نُرجِع 200 برسالة
    عربيّة واضحة + وسم `degraded` بدل 500 قاسٍ — المنصّة تبقى مستجيبة والقاطع
    يتعافى تلقائيّاً. الوسم في structured_data يتيح للعميل كشف الحالة وإعادة
    المحاولة. confidence=0 يمنع البناء على بيانات غائبة."""
    elapsed = int((datetime.now(UTC) - start_time).total_seconds() * 1000)
    messages = {
        "authentication_error": "تعذّر التحقق من هويتك لدى مصدر البيانات. أعد تسجيل الدخول.",
        "access_denied": "لا تسمح صلاحيات حسابك بقراءة البيانات المطلوبة.",
        "observation_unavailable": "لم تتوفر بيانات موثقة للطلب. لم تصدر توصية.",
        "rate_limited": "بلغت الطلبات الحد المسموح به. حاول مرة أخرى لاحقاً.",
        "market_price_unavailable": "لا يتوفر سعر موثّق بالريال اليمني لكل كيلوغرام لهذا المحصول. لا يمكن حساب الربح.",
        "economics_inputs_insufficient": "تنقص بيانات تكلفة الخطة الزراعية. تعذرت مقارنة العائد بين الخيارات.",
        "economics_inconsistent": "تعذّر التحقق من تطابق السعر والتكاليف مع بيانات الخطة. لم يصدر ترشيح.",
    }
    return AgentResponse(
        response_ar=messages.get(
            reason,
            "خدمة البيانات اللازمة لهذا الطلب متعطّلة مؤقّتاً ونحاول التعافي تلقائيّاً — يرجى المحاولة بعد قليل.",
        ),
        sources=[],
        structured_data={"status": "degraded", "reason": reason, "domain": domain},
        **answer_provenance({"type": "degraded"}, intent_confidence),
        invocation_ids=invocation_ids or [],
        facts_provenance=facts_provenance,
        processing_time_ms=elapsed,
    )


async def _validate_actions_via_guardrails(
    result: dict, query, user_id: str, tenant_id: str, *, bearer: str | None = None
) -> dict:
    """يمرّر إجراءات المهارة عبر Guardrails /validate — حَوكمة كلّ المسارات.

    يرسل نوع الإجراء الصريح وبياناته إلى البوابة. عند غياب العقد أو تعذر
    التحقق يحجب مسار الاستعلام تفاصيل التوصية الكمية وأي إجراء معلن.
    """
    import httpx

    # An actionable result without a typed contract must not become informational.
    action_type = result.get("action_type")
    structured = result.get("structured")
    if (
        action_type
        not in {
            "irrigation",
            "fertilization",
            "pesticide",
            "harvest",
            "contract",
            "investment",
            "loan",
        }
        or not isinstance(structured, dict)
        or not structured
        or not user_id
        or not tenant_id
    ):
        return {
            "allowed": False,
            "overall_risk": "UNKNOWN",
            "status": "invalid_action_contract",
            "source": "supervisor-agent",
        }
    payload = {
        "action_type": action_type,
        "action_data": structured,
        "farm_context": {
            **(result.get("farm_context") or {}),
            "field_id": getattr(query, "field_id", None),
        },
        "user_id": user_id,
        "tenant_id": tenant_id or "",
        "request_source": "agent",
        "auto_approve_low_risk": True,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Recheck the field through its owner before requesting a governance decision.
            _fs = await _fetch_field_state(
                client, getattr(query, "field_id", None), tenant_id, bearer=bearer
            )
            if _fs is not None:
                payload["farm_context"]["field_state"] = _fs
            resp = await client.post(
                f"{GUARDRAILS_URL}/v1/validate",
                json=payload,
                headers={"X-Agent-Token": os.getenv("SAHOOL_AGENT_TOKEN", "")},
            )
            if resp.status_code == 422:
                return {
                    "allowed": False,
                    "overall_risk": "UNKNOWN",
                    "status": "context_incomplete",
                    "source": "guardrails-engine",
                    "error": "action_context_incomplete",
                    "note": "بيانات التحقق غير مكتملة؛ يلزم استكمال الأدلة المالية والمائية المطلوبة.",
                }
            resp.raise_for_status()
            r = resp.json()
        return {
            "allowed": r.get("allowed") is True,
            "overall_risk": r.get("overall_risk"),
            "requires_human_approval": r.get("requires_human_approval"),
            "approval_workflow_id": r.get("approval_workflow_id"),
            "status": "validated",
            "violations": r.get("violations", []),
            "source": "guardrails-engine",
        }
    except FieldOwnerError:
        raise
    except Exception:  # noqa: BLE001 — تعذّر التحقق يحجب التوصية
        return {
            "allowed": None,
            "overall_risk": "UNKNOWN",
            "status": "advisory_pending_validation",
            "source": "guardrails-unavailable",
            "error": "guardrails_unavailable",
            "note": "تفاصيل التوصية محجوبة بانتظار التحقّق، لا تُنفَّذ تلقائيّاً",
        }


async def _validate_via_guardrails(
    recommended: dict,
    rs: dict,
    cm: dict,
    query,
    x_user_id: str = None,
    trusted_tenant_id: str = "",
    *,
    bearer: str | None = None,
) -> dict:
    """يمرّر التوصية عبر Guardrails /v1/validate — البوّابة حاكمة للمسار.

    بدل الاعتماد على رقم الخطر المحلّي في _generate_scenarios، نمرّر التوصية
    للبوّابة المركزيّة (3 طبقات + HITL) لتكون مرجع الحقيقة الوحيد للقرار.
    صدق: tenant من توكن المستخدم المُتحقَّق (لا من جسم الطلب — منع انتحال).
    عند تعذّر الوصول للبوّابة، نُبلّغ بوضوح (لا نتظاهر بموافقة).
    """
    import httpx

    payload = {
        "action_type": "irrigation",  # التوصية أساسها الريّ + التسميد
        "action_data": {
            "irrigation_mult": recommended.get("irrigation_mult"),
            "fertilizer_mult": recommended.get("fertilizer_mult"),
            "water_mm": recommended.get("water_mm"),
            "expected_yield_kg_ha": recommended.get("yield_kg_ha"),
        },
        "farm_context": {
            "field_id": getattr(query, "field_id", None),
            "ndvi": rs.get("ndvi_mean") if isinstance(rs, dict) else None,
            "crop": cm.get("crop") if isinstance(cm, dict) else None,
        },
        "user_id": x_user_id or "agent",
        "tenant_id": trusted_tenant_id or "",  # من التوكن المُتحقَّق لا الجسم
        "request_source": "agent",
        "auto_approve_low_risk": True,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Recheck the field through its owner before requesting a governance decision.
            _fs = await _fetch_field_state(
                client, getattr(query, "field_id", None), trusted_tenant_id, bearer=bearer
            )
            if _fs is not None:
                payload["farm_context"]["field_state"] = _fs
            resp = await client.post(
                f"{GUARDRAILS_URL}/v1/validate",
                json=payload,
                headers={"X-Agent-Token": os.getenv("SAHOOL_AGENT_TOKEN", "")},
            )
            resp.raise_for_status()
            r = resp.json()
        return {
            "allowed": r.get("allowed"),
            "overall_risk": r.get("overall_risk"),
            "requires_human_approval": r.get("requires_human_approval"),
            "approval_workflow_id": r.get("approval_workflow_id"),
            "source": "guardrails-engine",
        }
    except FieldOwnerError:
        raise
    except Exception:  # noqa: BLE001 — صدق: لا نتظاهر بموافقة عند الفشل
        return {
            "allowed": None,
            "overall_risk": "UNKNOWN",
            "source": "guardrails-unavailable",
            "error": "guardrails_unavailable",
            "note": "تعذّر الوصول لبوّابة القرار — لا تُنفَّذ التوصية تلقائيّاً",
        }


def _format_arabic_response(result: dict) -> str:
    if result.get("type") == "ndvi_report":
        return f"""
📊 **تقرير الغطاء النباتي**

تاريخ المشاهدة: {result.get("acquisition_date") or "غير متاح"}

مؤشر NDVI: {result.get("ndvi_mean", "N/A")}
الحالة: {result.get("health_status", "غير معروفة")}

{result.get("observation_note") or result.get("recommendation") or ""}
""".strip()
    elif result.get("type") == "irrigation_advice":
        return f"""
💧 **توصية الري**

{result.get("advice", "")}

الكمية المقترحة: {result.get("amount_mm", "N/A")} مم
التوقيت: {result.get("timing", "غير محدد")}
""".strip()
    elif result.get("type") == "pest_alert":
        return f"""
🐛 **تنبيه آفات**

{result.get("alert", "")}

الإجراء المقترح: {result.get("action", "")}
""".strip()
    else:
        return result.get("response", "تمت المعالجة بنجاح.")


async def _resolve_server_facts(
    client, field_id, tenant_id, *, needs=None, bearer: str | None = None
):
    """W2-17: season (platform service route) and weather (weather-service) for the field."""
    return await resolve_server_facts(
        client,
        field_id=str(field_id),
        tenant_id=str(tenant_id),
        platform_url=PLATFORM_URL,
        signed_headers=partial(_platform_tenant_headers, bearer=bearer),
        needs=facts_needed(None) if needs is None else needs,
        require_scope=bool(bearer),
    )


async def _bound_context(
    query, user: dict, tenant_id: str, domain: str | None = None
) -> dict[str, Any]:
    """The skill context for a request.

    With a ``field_id`` (the trusted path) the canonical field state, the active season's crop,
    cultivar and seeding, and weather-service's season weather are bound from their owners, and
    the same keys in the body are dropped (W2-17: airuntime-4, crop-9, weather-8). Without a
    field the body's agronomic values are a hypothetical and are labelled ``request_body``.
    Body-supplied trust/credential keys are stripped by bind_field_context in both cases.
    ``domain`` limits the reads to the facts that skill uses (a remote-sensing question does
    not wait on the season and weather reads); the body keys are dropped either way."""
    import httpx

    bearer = user.get("_mcp_bearer", "")
    if query.field_id:
        async with httpx.AsyncClient(timeout=20.0) as client:
            field_state = await _fetch_field_state(client, query.field_id, tenant_id, bearer=bearer)
            facts, provenance = await _resolve_server_facts(
                client, query.field_id, tenant_id, needs=facts_needed(domain), bearer=bearer
            )
        context = bind_server_facts(
            bind_field_context(query.context, field_state),
            facts,
            provenance,
            field_state,
            request_context=query.context,
        )
    else:
        context = bind_field_context(query.context, None)
        context["_facts_provenance"] = request_facts_provenance(context)
    context["_platform_bearer"] = bearer
    return context


async def _bound_skill_kwargs(
    query, user: dict, tenant_id: str, domain: str | None = None
) -> dict[str, Any]:
    """Skill arguments bound as /v1/agent/query binds them: verified identity, the bound
    context of ``_bound_context`` and the caller's verified bearer."""
    context = await _bound_context(query, user, tenant_id, domain)
    return {
        "query": query.query,
        "field_id": query.field_id,
        "user_id": user.get("sub"),
        "tenant_id": tenant_id,
        "context": context,
        "objectives": query.preferred_objectives,
    }


def _optimization_inputs_gap(cm: dict, mk: dict) -> str | None:
    """Why optimization cannot run (no crop simulation, no observed price), or None."""
    if cm.get("type") != "crop_simulation":
        return (cm.get("structured") or {}).get("reason") or "crop_model_unavailable"
    # The scenario grid used to fill a missing yield/water with 2000 kg/ha and 400 mm.
    if _positive(cm.get("yield_kg_ha")) is None or _positive(cm.get("total_water_mm")) is None:
        return "crop_model_yield_or_water_unavailable"
    if _observed_price_yer_kg(mk) is None:
        return "market_price_unavailable"
    return None


def _positive(value) -> float | None:
    numeric = _finite_number(value)
    return numeric if numeric is not None and numeric > 0 else None


async def _plan_economics(context: dict, price_yer_kg: float) -> dict:
    """agriai ``/v1/plan`` for the season crop at the observed price (airuntime-6)."""
    return await plan_economics(context, price_yer_kg)


def _quote_window_allows(record: dict, now: datetime) -> bool:
    """Respect explicit supplier validity. Never infer a time zone or extend an expiry."""
    if record.get("stale", False) is not False or record.get("expired", False) is not False:
        return False
    for key in ("observed_at", "valid_from", "valid_until", "expires_at"):
        if key not in record:
            continue
        try:
            instant = datetime.fromisoformat(record[key])
        except (ValueError, TypeError, OverflowError):
            return False
        if instant.tzinfo is None:
            return False
        if key in ("observed_at", "valid_from"):
            if instant > now:
                return False
        elif instant <= now:
            return False
    return True


def _observed_price_yer_kg(mk: dict) -> float | None:
    """The market's observed YER/kg price, or None; a missing price is never assumed."""
    if not isinstance(mk, dict) or mk.get("type") in ("error", "unavailable"):
        return None
    price = _positive(mk.get("price_yer_kg"))
    if price is None:
        return None
    # Reject contradictory owner metadata. A USD quote or a missing unit in an
    # observation cannot be converted by merely adding a field named price_yer_kg.
    now = datetime.now(UTC)
    for record in (mk, mk.get("structured", {})):
        if (
            not isinstance(record, dict)
            or ("currency" in record and record["currency"] != "YER")
            or ("unit" in record and record["unit"] != "kg")
            or str(record.get("status", "")).strip().lower()
            in ("error", "unavailable", "degraded", "stale", "expired")
            or not _quote_window_allows(record, now)
            or any(key in record for key in ("price_usd", "current_price_usd"))
            or ("price_yer_kg" in record and _positive(record["price_yer_kg"]) != price)
        ):
            return None
    return price


def _generate_scenarios(rs: dict, cm: dict, mk: dict, economics: dict | None = None) -> list[dict]:
    """Management scenarios priced only with agriai's plan (airuntime-6).

    Price and total cost are agriai ``/v1/plan``'s for the season crop (observed market price,
    server-side cost lines). The supervisor holds no unit costs: the cost was
    ``water_mm * 0.5 + yield * fert_mult * 0.1`` with invented rates. Without a costed plan
    there are no scenarios. The plan's cost does not vary with the multipliers (no per-unit
    water or fertilizer cost is known server-side), and the response says so.
    """
    price_yer_kg = _observed_price_yer_kg(mk)
    best = (economics or {}).get("best") if (economics or {}).get("status") == "costed" else None
    if price_yer_kg is None or not isinstance(best, dict):
        # Profit scenarios need an observed price and agriai's costs; none is substituted.
        return []
    total_cost = _finite_number(best.get("total_cost"))
    plan_price = _positive(best.get("price_per_kg"))
    base_yield = _positive(cm.get("yield_kg_ha"))
    base_water = _positive(cm.get("total_water_mm"))
    if (
        total_cost is None
        or total_cost < 0
        or plan_price != price_yer_kg
        or base_yield is None
        or base_water is None
    ):
        return []
    scenarios = []
    for irr_mult in [0.8, 0.9, 1.0, 1.1, 1.2]:
        for fert_mult in [0.8, 0.9, 1.0, 1.1, 1.2]:
            yield_est = base_yield * (0.7 + 0.3 * irr_mult) * (0.8 + 0.2 * fert_mult)
            water_use = base_water * irr_mult
            profit = yield_est * plan_price - total_cost
            carbon = water_use * 0.1
            if not all(math.isfinite(v) for v in (yield_est, water_use, profit, carbon)):
                return []
            scenarios.append(
                {
                    "irrigation_mult": irr_mult,
                    "fertilizer_mult": fert_mult,
                    "yield_kg_ha": round(yield_est, 2),
                    "profit_yer_ha": round(profit, 2),
                    "water_mm": round(water_use, 2),
                    "carbon_kg": round(carbon, 2),
                    "risk": round(abs(1 - irr_mult) * 10 + abs(1 - fert_mult) * 5, 2),
                    "economics_source": economics.get("source"),
                }
            )
    return scenarios


def _finite_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


# Objective name -> (scenario field, sense). The scenario keys carry their units; the old
# filter stripped max_/min_ and looked up "yield"/"water", absent keys read as 0, and every
# scenario was dominated (R3 AS-01). "balanced" means the criteria _select_balanced scores.
_OBJECTIVE_FIELDS = {
    "max_yield": ("yield_kg_ha", "max"),
    "max_profit": ("profit_yer_ha", "max"),
    "min_water": ("water_mm", "min"),
    "min_carbon": ("carbon_kg", "min"),
}
_BALANCED_OBJECTIVES = ("max_yield", "max_profit", "min_water")


def _objective_criteria(objectives: list[str]) -> list[tuple[str, str]]:
    """Scenario (field, sense) pairs for the requested objectives; unknown names add none,
    and no known name (or "balanced") means the balanced criteria."""
    names: list[str] = []
    for obj in objectives or []:
        expanded = _BALANCED_OBJECTIVES if obj == "balanced" else (obj,)
        names.extend(n for n in expanded if n in _OBJECTIVE_FIELDS and n not in names)
    return [_OBJECTIVE_FIELDS[n] for n in (names or _BALANCED_OBJECTIVES)]


def _dominates(a: dict, b: dict, criteria: list[tuple[str, str]]) -> bool:
    """a dominates b: no worse on every criterion and strictly better on at least one."""
    strictly_better = False
    for field, sense in criteria:
        av, bv = a[field], b[field]
        if (av < bv) if sense == "max" else (av > bv):
            return False
        if av != bv:
            strictly_better = True
    return strictly_better


def _pareto_optimal(scenarios: list[dict], objectives: list[str]) -> list[dict]:
    criteria = _objective_criteria(objectives)
    pareto = [
        s
        for s in scenarios
        if not any(other is not s and _dominates(other, s, criteria) for other in scenarios)
    ]
    return sorted(pareto, key=lambda x: x["profit_yer_ha"], reverse=True)[:10]


def _select_balanced(pareto: list[dict], objectives: list[str]) -> dict:
    if not pareto:
        return {}
    primary = next(
        (item for item in objectives or [] if item in _OBJECTIVE_FIELDS or item == "balanced"),
        "balanced",
    )
    if primary == "balanced":
        # A zero maximum used to raise, and a negative maximum rewarded larger losses: divide
        # by the largest size instead. Yield and profit keep their share of the best option;
        # stretching each to its own 0–1 range made the wettest option win every time, because
        # all three rise with irrigation.
        top_yield = max(p["yield_kg_ha"] for p in pareto) or 1
        profit_size = max(abs(p["profit_yer_ha"]) for p in pareto) or 1
        low_water = min(p["water_mm"] for p in pareto)
        water_range = max(p["water_mm"] for p in pareto) - low_water + 1

        def score(option):
            return (
                0.3 * option["yield_kg_ha"] / top_yield
                + 0.4 * option["profit_yer_ha"] / profit_size
                + 0.3 * (1 - (option["water_mm"] - low_water) / water_range)
            )

        return max(pareto, key=score)
    if primary == "max_yield":
        return max(pareto, key=lambda x: x["yield_kg_ha"])
    elif primary == "max_profit":
        return max(pareto, key=lambda x: x["profit_yer_ha"])
    elif primary == "min_water":
        return min(pareto, key=lambda x: x["water_mm"])
    elif primary == "min_carbon":
        return min(pareto, key=lambda x: x["carbon_kg"])
    return pareto[0]


def _generate_tradeoff_arabic(recommended: dict, pareto: list[dict], objectives: list[str]) -> str:
    if not recommended:
        return "لا توجد بيانات كافية لتحليل المفاضلات."
    better_yield = [p for p in pareto if p["yield_kg_ha"] > recommended["yield_kg_ha"]]
    better_profit = [p for p in pareto if p["profit_yer_ha"] > recommended["profit_yer_ha"]]
    better_water = [p for p in pareto if p["water_mm"] < recommended["water_mm"]]
    explanation = f"""
**الخيار المحسوب ضمن السيناريوهات**

الإنتاجية المقدرة  {recommended["yield_kg_ha"]:,} كجم/هكتار
الربح المقدر  {recommended["profit_yer_ha"]:,} ر.ي/هكتار
استهلاك المياه المقدر  {recommended["water_mm"]:,} مم
تقدير الكربون بافتراض معامل ثابت  {recommended["carbon_kg"]:,} كجم CO₂

**المفاضلات**
"""
    if better_yield:
        max_y = max(better_yield, key=lambda x: x["yield_kg_ha"])
        explanation += f"\n• أعلى إنتاجية {max_y['yield_kg_ha']:,} كجم/هكتار مع {max_y['water_mm']:,} مم من المياه."
    if better_profit:
        max_p = max(better_profit, key=lambda x: x["profit_yer_ha"])
        explanation += f"\n• أعلى صافي عائد {max_p['profit_yer_ha']:,} ر.ي/هكتار."
    if better_water:
        min_w = min(better_water, key=lambda x: x["water_mm"])
        explanation += f"\n• أقل استهلاك للمياه {min_w['water_mm']:,} مم مع إنتاجية {min_w['yield_kg_ha']:,} كجم/هكتار."
    explanation += (
        "\nتكلفة الخطة ثابتة بين السيناريوهات. لا تشمل المقارنة أثر تغيّر تكلفة الماء والسماد."
    )
    return explanation.strip()


# ─── Tool Contracts + Execution Journal (Operational Semantics) ──
#
# المرجع: AI Orchestration review — "Execution Contract Engine"
# الميزة: كل tool invocation يمرّ بـcapability check + input validation +
#         timeout enforcement + journal recording.

_tool_registry = ToolRegistry()
_execution_journal = ExecutionJournal()
bootstrap_default_tools(_tool_registry)


def _register_skill(domain: str) -> None:
    async def execute(**inputs):
        # Use the active library, including its MCP circuit breaker and request-local identity.
        return await skill_libraries[domain].execute(**inputs)

    _tool_registry.register(
        ToolContract(
            tool_id=f"skill.{domain}",
            version="1.0.0",
            description=f"Supervisor skill: {domain}",
            input_schema={
                "type": "object",
                "required": ["intent", "query", "context", "user_id", "tenant_id", "objectives"],
                "properties": {
                    "intent": {"type": "string", "minLength": 1},
                    "user_id": {"type": "string", "minLength": 1},
                    "tenant_id": {"type": "string", "minLength": 1},
                    "query": {"type": "string"},
                    "context": {"type": "object"},
                    "objectives": {"type": "array"},
                },
            },
            output_schema={"type": "object"},
            side_effects=SideEffectClass.EXTERNAL_API,
            timeout_ms=60000,
            deterministic=False,
            required_capabilities=["agent.authenticated"],
            max_retries=0,
        ),
        execute,
    )


for _domain in skill_libraries:
    _register_skill(_domain)


async def _invoke_skill(domain: str, intent: str, user: dict, trace: list[str], **inputs) -> dict:
    """Bind the verified identity; downstream services still enforce their own scopes."""
    actor = user.get("sub") or user.get("user_id")
    tenant = user.get("tenant_id")
    authenticated = bool(actor and tenant and user.get("_mcp_bearer"))
    result = await _tool_registry.invoke(
        f"skill.{domain}",
        {**inputs, "intent": intent, "tenant_id": tenant, "user_id": actor},
        {"agent.authenticated"} if authenticated else set(),
        tenant_id=tenant,
        journal=_execution_journal,
        trace=trace,
        propagate_errors=True,
    )
    if not result.success:
        raise MCPProtocolError("skill execution refused")
    return result.output


# تسجيل تلقائيّ لراوترات routers/ في **نهاية** الملف بعد app وكلّ التبعيّات
# المشتركة — يحلّ الاستيراد الدائريّ (وحدات routers تستورد رموزاً من main).
from router_registry import register_routers  # noqa: E402

register_routers(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8096)
