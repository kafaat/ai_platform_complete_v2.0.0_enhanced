"""توليد نصّ مُؤرَّض اختياريّ للمستشار (مسار سحابيّ عبر OpenRouter/Anthropic أو محلّيّ
Ollama) فوق طبقة RAG+KG الأساسيّة — لا يحلّ محلّها بل يُركّب جواباً تفسيريّاً منها.

قيود الأمان (مطلوبة، fail-closed):
  • خلف راية عامّة ``AI_GENERATION_ENABLED`` (افتراضيّ off) + سياسة المستأجِر (تستطيع
    المنع). أيّ منهما يمنع ⇒ لا توليد.
  • المفتاح من البيئة فقط (``OPENROUTER_API_KEY`` / ``ANTHROPIC_API_KEY``) — لا يصل
    الكود ولا الواجهة.
  • النموذج يُتحقَّق مقابل كتالوج ``AI_MODELS`` (قائمة سماح)؛ طلب خارجها ⇒ الافتراضيّ.
  • fail-safe: غياب راية/مفتاح/نموذج أو فشل مزوّد ⇒ جواب الأدلّة (RAG+KG)، مع الاحتفاظ
    بإيصالات الأدوات المكتملة عند فشل التركيب. لا تُرفَع استثناءات المزوّد للمستدعي.
  • النصّ المُولَّد تفسيريّ/استشاريّ مؤرَّض فقط — القرار التنفيذيّ يبقى للمنسّق والحواجز.

أسماء المتغيّرات مطابقة لـ``sahool-platform/api/ai_provider_config`` كي يبقى ``.env``
مصدراً واحداً للتهيئة عبر الخدمات (الكود معزول لكلّ خدمة، التهيئة مشتركة).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import perf_counter_ns
from typing import Any
from urllib.parse import urlsplit

import httpx

from shared.ai import tool_schema as agent_tool_schema
from shared.ai.tool_audit import mask_emails

try:  # package import in service runtime / pytest normal path
    from . import tool_governance, tool_loop
except ImportError:  # direct spec import used by legacy unit guards
    from services.ai_agronomist import tool_governance, tool_loop  # type: ignore

logger = logging.getLogger("ai_agronomist.generation")

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_OLLAMA_BASE_URL = "http://sahool-ollama:11434"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_VLLM_BASE_URL = "http://sahool-vllm-jais:8000/v1"
DEFAULT_VLLM_MODEL = "jais-natural-farmer"

# المزوّدات الخارجيّة (سحابيّة) — تخضع لسياسة مشاركة البيانات/التنقيح.
# (مرآة ``shared/ai/provider_contract.EXTERNAL_PROVIDERS`` — يفرض التطابقَ الحارس.)
_EXTERNAL_PROVIDERS = ("anthropic", "openrouter")

# كتالوج النماذج الافتراضيّ — مرآة ``shared/ai/provider_contract.DEFAULT_CATALOG``
# و``ai_provider_config._DEFAULT_CATALOG`` (يفرض التطابقَ حارس عقد المزوّد).
_DEFAULT_CATALOG: dict[str, list[tuple[str, str]]] = {
    "openrouter": [
        ("deepseek/deepseek-chat", "DeepSeek"),
        ("anthropic/claude-sonnet-4.6", "Claude Sonnet"),
        ("google/gemini-3-pro", "Gemini 3 Pro"),
    ],
    "local": [("llama3.2:3b", "Llama 3.2 3B (محلّيّ / Ollama)")],
    "vllm": [("jais-natural-farmer", "Jais Natural Farmer (Solshine / vLLM)")],
}

# تفضيلات توجيه OpenRouter للخصوصيّة ولاحقة النماذج المرفوضة — مرآة
# ``shared/ai/provider_contract.OPENROUTER_PROVIDER_PREFERENCES`` و
# ``OPENROUTER_REFUSED_MODEL_SUFFIX`` (يفرض التطابقَ الحارس؛ المصدر الأوّليّ مذكور هناك).
_OPENROUTER_PROVIDER_PREFERENCES: dict[str, Any] = {"data_collection": "deny", "zdr": True}
_OPENROUTER_REFUSED_MODEL_SUFFIX = ":free"

# نظام تأريض صارم: يُجيب من الأدلّة المُمرَّرة فقط، لا قرارات تنفيذيّة، لا تلفيق.
_GROUNDED_SYSTEM_AR = (
    "أنت مستشار زراعيّ لمنصّة «سهول». أجب حصراً اعتماداً على «الأدلّة» المُعطاة "
    "(سياق RAG + روابط Knowledge Graph + حالة الحقل). لا تخترع أرقاماً أو مصادر، وإن "
    "نقصت الأدلّة فقل ذلك بصدق. هذا تفسير استشاريّ فقط؛ القرار التنفيذيّ النهائيّ يعود "
    "لمنسّق ذكاء الحقل والحواجز. أجب بالعربيّة الفصحى بإيجاز (٣–٥ جمل) وبدقّة في الوحدات."
    " إذا أُرفق عقد sahool.structured_advisory.v1 فاتبع تعليماته وأعد JSON مطابقاً فقط."
)


def _truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on", "enabled"}


def generation_enabled() -> bool:
    """الراية العامّة — افتراضيّاً مُعطَّلة (الإبقاء على نمط الأدلّة فقط)."""
    return _truthy(os.getenv("AI_GENERATION_ENABLED"))


def tenant_allows_generation(policy: dict | None) -> bool:
    """سياسة المستأجِر: تمنع التوليد إن نصّت صراحةً على ذلك. الافتراضيّ سماح (حين
    تكون الراية العامّة مُفعَّلة) — فالمنع الصريح للمستأجِر يُحترَم دائماً."""
    p = policy or {}
    if p.get("ai_generation") == "deny":
        return False
    if p.get("ai_generation_allowed") is False:
        return False
    return True


def _normalize_provider(raw: str | None) -> str:
    p = (raw or "").strip().lower()
    if p in {"anthropic", "claude", "cloud"}:
        return "anthropic"
    if p in {"openrouter", "router", "or"}:
        return "openrouter"
    if p in {"vllm", "jais", "jais-natural-farmer"}:
        return "vllm"
    return "local"


# ──────────────────────────────────────────────────────────────────────────
# إنفاذ سياسة مشاركة البيانات (V52) — قبل إرسال أيّ سياق حقل لمزوّد خارجيّ.
# ──────────────────────────────────────────────────────────────────────────
def _policy_mode(policy: dict[str, Any] | None) -> str:
    """مستوى مشاركة البيانات من سياسة المستأجِر (المفتاح القانونيّ ``data_sharing_level``
    مع توافق رجعيّ لـ``data_sharing``). الافتراضيّ المتحفّظ ``local_only``."""
    p = policy or {}
    raw = p.get("data_sharing_level") or p.get("data_sharing") or "local_only"
    mode = str(raw).strip().lower()
    return mode if mode in {"local_only", "redacted_external", "full_external"} else "local_only"


def provider_is_external(provider: str | None) -> bool:
    return (provider or "").strip().lower() in _EXTERNAL_PROVIDERS


_INTERNAL_SUFFIXES = (".internal", ".local", ".localhost", ".svc")


def _host_is_internal(url: str) -> bool:
    """True for a private/loopback address or a name only an internal resolver answers."""
    try:
        host = (urlsplit(url).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private and not ip.is_unspecified
    except ValueError:
        pass
    if "." not in host:  # a container name; a leading digit is an address in disguise
        return bool(host) and ":" not in host and not host[0].isdigit()
    return host.endswith(_INTERNAL_SUFFIXES)


def config_is_external(cfg: GenConfig) -> bool:
    """``vllm``/``local`` يصيران خارجيَّين متى أشار عنوانُهما إلى مضيفٍ خارج الشبكة الداخليّة:
    الذي يغادر الحدَّ هو الطلبُ إلى المضيف، لا اسمُ المزوّد."""
    return provider_is_external(cfg.provider) or not _host_is_internal(cfg.endpoint)


def redact_context_for_external(context_text: str) -> str:
    """يُقلّل معرّفات المستأجِر/الحقل قبل إرسال الأدلّة لنموذج سحابيّ.

    طبقة أمان إضافيّة (لا بديل عن السياسة) للمستأجرين الذين يسمحون صراحةً بالتوليد
    الخارجيّ المُنقَّح: يُخفي البريد/المعرّفات الكونيّة/الأرقام الطويلة/الإحداثيّات،
    ويحدّ طول الإرسال."""
    return _redact_text(context_text or "")[:6000]


def _redact_text(text: str) -> str:
    """Regex redaction shared by the evidence context and every tool-result string."""
    text = mask_emails(text)
    text = re.sub(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
        "[redacted-id]",
        text,
    )
    text = re.sub(r"(?<!\d)(?:\+?\d[\d .()/-]{7,}\d)(?!\d)", "[redacted-number]", text)
    text = re.sub(
        r"(?<!\d)([-+]?\d{1,2}\.\d{4,})\s*,\s*([-+]?\d{1,3}\.\d{4,})(?!\d)",
        "[redacted-coordinates]",
        text,
    )
    return text


# Keys whose value is a location (scalar, pair, ring or GeoJSON) — redacted whole.
_COORDINATE_KEYS = frozenset(
    {
        "lat",
        "lon",
        "lng",
        "long",
        "latitude",
        "longitude",
        "coordinates",
        "coords",
        "coord",
        "bbox",
        "geometry",
        "geojson",
        "centroid",
        "boundary",
        "polygon",
        "wkt",
    }
)
_COORDINATE_KEY_SUFFIXES = ("_lat", "_lon", "_lng", "_latitude", "_longitude", "_bbox", "_geometry")
_COORDINATE_KEY_PREFIXES = ("lat_", "lon_", "lng_", "latitude_", "longitude_")


def _is_coordinate_key(key: Any) -> bool:
    k = str(key).strip().lower()
    return (
        k in _COORDINATE_KEYS
        or k.endswith(_COORDINATE_KEY_SUFFIXES)
        or k.startswith(_COORDINATE_KEY_PREFIXES)
    )


def _is_precise_float(v: Any) -> bool:
    if isinstance(v, bool) or not isinstance(v, float) or abs(v) > 180:
        return False
    _, _, frac = repr(v).partition(".")
    return len(frac.rstrip("0")) >= 4


def redact_structured_for_external(value: Any, _depth: int = 0) -> Any:
    """Structured counterpart of :func:`redact_context_for_external` for tool results.

    Walks dicts/lists before serialisation: values under coordinate keys (lat/lon/lng/
    latitude/longitude/bbox/geometry/coordinates …) and bare ``[lon, lat]`` pairs of
    precise floats become ``[redacted-coordinates]``; every string (keys included) goes
    through the same e-mail/UUID/number/coordinate regexes; long integers (phone-like)
    become ``[redacted-number]``. Agronomic numbers (NDVI, mm, ha …) pass unchanged."""
    if _depth > 32:
        return "[redacted-depth]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = _redact_text(str(k))
            out[key] = (
                "[redacted-coordinates]"
                if _is_coordinate_key(k) and v is not None
                else redact_structured_for_external(v, _depth + 1)
            )
        return out
    if isinstance(value, (list, tuple)):
        if 2 <= len(value) <= 3 and all(_is_precise_float(x) for x in value[:2]):
            return "[redacted-coordinates]"
        return [redact_structured_for_external(v, _depth + 1) for v in value]
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return "[redacted-number]" if abs(value) >= 10**8 else value
    if isinstance(value, float):
        return value
    return _redact_text(str(value))


def prepare_context_for_provider(
    cfg: GenConfig, context_text: str, policy: dict[str, Any] | None
) -> str | None:
    """يُنفِّذ سياسة مشاركة البيانات على السياق قبل إرساله للمزوّد.

    - مزوّد محلّيّ ⇒ يمرّ السياق كما هو (لا يغادر الحدّ).
    - مزوّد خارجيّ + ``local_only`` ⇒ ``None`` (يُحجَب التوليد الخارجيّ ⇒ سقوط آمن).
    - ``redacted_external`` ⇒ سياق مُنقَّح. ``full_external`` ⇒ سياق كامل."""
    if not config_is_external(cfg):
        return context_text
    mode = _policy_mode(policy)
    if mode == "redacted_external":
        return redact_context_for_external(context_text)
    if mode == "full_external":
        return context_text
    return None  # local_only (أو مجهول) ⇒ لا تُرسَل بيانات الحقل خارجيّاً


def public_model_catalog(provider: str | None = None) -> list[dict[str, str]]:
    """قائمة النماذج المتاحة (للقطة المزوّد/الواجهة) — بلا أسرار."""
    prov = _normalize_provider(provider or os.getenv("AI_PROVIDER"))
    raw = (os.getenv("AI_MODELS") or "").strip()
    items: list[dict[str, str]] = []
    if raw:
        for entry in raw.split(","):
            mid, _, label = entry.partition("|")
            mid = mid.strip()
            if mid:
                items.append({"id": mid, "label": label.strip() or mid})
    if not items:
        items = [{"id": mid, "label": label} for mid, label in _DEFAULT_CATALOG.get(prov, [])]
    return items


def public_provider_snapshot(requested_model: str | None = None) -> dict[str, Any]:
    """إسقاط رصديّ آمن (بلا أسرار) لحالة المزوّد — لنقطة اللقطة/الإدارة. يُغلِق توصية
    تدقيق V51 (لقطة مزوّد واحدة يستهلكها الـruntime/الواجهة)."""
    provider = _normalize_provider(os.getenv("AI_PROVIDER"))
    cfg = resolve_generation(requested_model)
    explicit = (os.getenv("AI_MODEL") or "").strip() or (os.getenv("LOCAL_LLM_MODEL") or "").strip()
    return {
        "configuration_issue": (
            "local_model_outside_catalog"
            if provider == "local" and explicit and explicit not in _catalog_ids("local")
            else "vllm_model_outside_catalog"
            if provider == "vllm" and cfg is None
            else None
        ),
        "generation_enabled": generation_enabled(),
        "provider": provider,
        "provider_class": "external"
        if provider_is_external(provider) or (cfg is not None and config_is_external(cfg))
        else "local",
        "available": cfg is not None,
        "model": cfg.model if cfg else None,
        "wire_format": cfg.wire_format
        if cfg
        else ("messages" if provider == "anthropic" else "openai_chat"),
        "models": public_model_catalog(provider),
        "data_sharing_modes": ["local_only", "redacted_external", "full_external"],
    }


def _catalog_ids(provider: str) -> set[str]:
    """معرّفات النماذج المسموحة للمزوّد — من ``AI_MODELS`` **أو الكتالوج الافتراضيّ**.

    fail-closed: لا تعود فارغةً لمزوّد معروف حين يغيب ``AI_MODELS`` — فيبقى النموذج المطلوب
    محكوماً بقائمة سماح فعليّة (يسدّ تجاوز allowlist H-AI-1).
    """
    return {m["id"] for m in public_model_catalog(provider)}


def _resolve_model(provider: str, shared_model: str, requested: str | None) -> str:
    """يحلّ النموذج **fail-closed**: النموذج المطلوب (من الواجهة/المستخدم) يُقبَل **فقط** إن
    كان ضمن كتالوج المزوّد الفعليّ (``AI_MODELS`` أو الافتراضيّ) — **لا تجاوز لقائمة السماح
    حتّى حين غياب ``AI_MODELS``**. خلافه ⇒ ``shared_model`` المضبوط بيئيّاً (الافتراضيّ الموثوق)."""
    allowed = _catalog_ids(provider)
    req = (requested or "").strip()
    if req and req in allowed:
        return req
    if shared_model and (not allowed or shared_model in allowed):
        return shared_model
    catalog = public_model_catalog(provider)
    return catalog[0]["id"] if catalog else ""


def openrouter_config_error() -> str:
    """سبب رفض تهيئة OpenRouter، أو ``""`` إن كانت مقبولة.

    معرّف ينتهي بـ``:free`` في ``AI_MODEL`` أو كتالوج ``AI_MODELS`` يُرفَض **قبل** أيّ
    طلب، فيُعطَّل المزوّد كلّه (fail-closed) بدل الاختيار الصامت لنموذج آخر — فيرى
    المشغّل المعرّف المرفوض بالاسم ويُصلِح ``.env``. يخصّ OpenRouter وحده: وسم Ollama
    محلّيّ بالاسم نفسه لا يغادر حدّ المستأجِر."""
    if _normalize_provider(os.getenv("AI_PROVIDER")) != "openrouter":
        return ""
    configured = [(os.getenv("AI_MODEL") or "").strip()]
    configured += [m["id"] for m in public_model_catalog("openrouter")]
    refused = sorted(
        {mid for mid in configured if mid.lower().endswith(_OPENROUTER_REFUSED_MODEL_SUFFIX)}
    )
    if not refused:
        return ""
    return (
        f"نماذج OpenRouter المنتهية بـ'{_OPENROUTER_REFUSED_MODEL_SUFFIX}' مرفوضة: "
        f"{', '.join(refused)}. أزِلها من AI_MODEL/AI_MODELS؛ مطالبات المزارعين لا تُرسَل "
        "إلى المسارات المجّانيّة."
    )


def _provider_request_fields(cfg: GenConfig) -> dict[str, Any]:
    """حقول جسم الطلب الخاصّة بالمزوّد. OpenRouter: ``provider`` بتفضيلات الخصوصيّة
    (``data_collection=deny`` و``zdr=true``) — نسخة جديدة في كلّ حمولة."""
    if cfg.provider == "openrouter":
        return {"provider": dict(_OPENROUTER_PROVIDER_PREFERENCES)}
    return {}


@dataclass(frozen=True)
class GenConfig:
    provider: str
    endpoint: str
    headers: dict[str, str]
    model: str
    wire_format: str  # 'openai_chat' | 'messages'


@dataclass(frozen=True)
class GenResult:
    text: str
    model: str
    provider: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)
    tool_calls_truncated: bool = False
    tool_rounds: int = 0
    stop_reason: str | None = None
    incomplete: bool = False
    # Native batches only: queue + execution wall time, never provider latency.
    # Handled slots include denials/skips. A bound is not a provider invoice.
    tool_calls_handled: int = 0
    tool_elapsed_ns: int = 0
    tool_cost_bound_microusd: int | None = None


def resolve_generation(requested_model: str | None = None) -> GenConfig | None:
    """يحلّ مزوّد التوليد من البيئة. يعيد ``None`` إن لم يكن مزوّد سحابيّ جاهزاً
    (مفتاح/نموذج) — إشارةً للمستدعي بالسقوط إلى الأدلّة. المحلّيّ (Ollama) متاح بلا
    مفتاح لكن قد يفشل وقت الاستدعاء (يُعالَج بالسقوط الآمن)."""
    provider = _normalize_provider(os.getenv("AI_PROVIDER"))
    shared_model = (os.getenv("AI_MODEL") or "").strip()

    if provider == "vllm":
        server_model = (os.getenv("VLLM_MODEL") or "").strip()
        allowed = _catalog_ids("vllm")
        if (server_model or shared_model) and (server_model or shared_model) not in allowed:
            return None
        # A stale global name must not displace the server default with catalog[0].
        default = shared_model if shared_model in allowed else server_model
        model = _resolve_model("vllm", default or DEFAULT_VLLM_MODEL, requested_model)
        if not model:
            return None
        base = (os.getenv("VLLM_BASE_URL") or DEFAULT_VLLM_BASE_URL).strip()
        # لا بديلَ مُصلَّب: قيمةٌ في الشيفرة **سرٌّ منشور** مهما نُظِّفت `.env.example`
        # وcompose — وهذا بعينه ما كان يُبقي `sahool-vllm-local` حيّاً بعد إزالته
        # منهما. و`if token:` أدناه قائمٌ سلفاً، فالفارغ يُسقِط الترويسة بلا عطل:
        # مَن لا يضبط المفتاح لا يُرسِل مصادقة، ومَن يضبطه يُرسِلها.
        token = (os.getenv("VLLM_API_KEY") or "").strip()
        headers = {"content-type": "application/json"}
        if token:
            headers["authorization"] = f"Bearer {token}"
        return GenConfig(
            "vllm", f"{base.rstrip('/')}/chat/completions", headers, model, "openai_chat"
        )

    if provider == "openrouter":
        api_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
        model = _resolve_model("openrouter", shared_model, requested_model)
        if not api_key or not model:
            return None
        refusal = openrouter_config_error()
        if refusal:
            logger.warning("تهيئة OpenRouter مرفوضة: %s", refusal)
            return None
        base = (os.getenv("OPENROUTER_BASE_URL") or DEFAULT_OPENROUTER_BASE_URL).strip()
        headers = {"content-type": "application/json", "authorization": f"Bearer {api_key}"}
        title = (os.getenv("OPENROUTER_APP_TITLE") or "SAHOOL").strip()
        if title:
            headers["x-title"] = title
        return GenConfig(
            "openrouter", f"{base.rstrip('/')}/chat/completions", headers, model, "openai_chat"
        )

    if provider == "anthropic":
        api_key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
        model = _resolve_model(
            "anthropic",
            shared_model or (os.getenv("ANTHROPIC_MODEL") or "").strip(),
            requested_model,
        )
        if not api_key or not model:
            return None
        base = (os.getenv("ANTHROPIC_BASE_URL") or DEFAULT_ANTHROPIC_BASE_URL).strip()
        headers = {
            "content-type": "application/json",
            "anthropic-version": ANTHROPIC_VERSION,
            "x-api-key": api_key,
        }
        return GenConfig("anthropic", f"{base.rstrip('/')}/v1/messages", headers, model, "messages")

    # المحلّيّ (Ollama) عبر OpenAI-compatible Chat Completions.
    # Do not silently substitute another model for an explicit local operator choice.
    explicit = shared_model or (os.getenv("LOCAL_LLM_MODEL") or "").strip()
    if explicit and explicit not in _catalog_ids("local"):
        return None
    model = _resolve_model(
        "local",
        shared_model or (os.getenv("LOCAL_LLM_MODEL") or "llama3.2:3b").strip(),
        requested_model,
    )
    if not model:
        return None
    base = (os.getenv("OLLAMA_BASE_URL") or DEFAULT_OLLAMA_BASE_URL).strip()
    base = base.rstrip("/").removesuffix("/v1")
    if not base:
        return None
    token = (os.getenv("OLLAMA_API_KEY") or "ollama").strip()
    headers = {"content-type": "application/json", "authorization": f"Bearer {token}"}
    return GenConfig(
        "local", f"{base.rstrip('/')}/v1/chat/completions", headers, model, "openai_chat"
    )


#: جدولُ إعادة فحص التوليد بعد فشل الإقلاع (ثوانٍ).
DEFAULT_PRELOAD_RETRY_DELAYS: tuple[float, ...] = (15.0, 60.0, 300.0)


def parse_preload_retry_delays(raw: str | None) -> tuple[float, ...]:
    """يقرأ جدولَ الإعادة من نصّ البيئة — **ويرفض ما يُعيد العطلَ نفسَه**.

    ``inf`` كان يُقبَل: بعد أوّل فشلٍ ينام ``asyncio.sleep(inf)`` إلى الأبد فيعود الإيصالُ
    العالقُ الذي وُجِد هذا الإصلاحُ لإزالته. وقيمةٌ غيرُ رقميّةٍ كانت تُسقِط استيرادَ
    الوحدة كلَّها (رصدهما مراجعُ #1093).

    فالقاعدةُ: كلُّ عنصرٍ يجب أن يكون رقماً **منتهياً غيرَ سالب**. وأيُّ عنصرٍ مخالفٍ
    يُبطِل الجدولَ **كلَّه** فيُعاد الافتراض — حتميّاً، بلا تخمينٍ لنيّةِ من كتبه. والنصُّ
    الفارغُ أو الغائبُ يعني الافتراضَ أيضاً.
    """
    if raw is None or not raw.strip():
        return DEFAULT_PRELOAD_RETRY_DELAYS
    parsed: list[float] = []
    for part in raw.split(","):
        text = part.strip()
        if not text:
            continue
        try:
            value = float(text)
        except ValueError:
            logger.warning("AI_GENERATION_PRELOAD_RETRY_DELAYS غيرُ رقميّ؛ يُستعمَل الافتراض")
            return DEFAULT_PRELOAD_RETRY_DELAYS
        if value != value or value in (float("inf"), float("-inf")) or value < 0:
            logger.warning("AI_GENERATION_PRELOAD_RETRY_DELAYS غيرُ منتهٍ أو سالب؛ يُستعمَل الافتراض")
            return DEFAULT_PRELOAD_RETRY_DELAYS
        parsed.append(value)
    return tuple(parsed) if parsed else DEFAULT_PRELOAD_RETRY_DELAYS


async def preload_with_retry(
    probe: Callable[[], Any],
    *,
    delays: tuple[float, ...],
    sleep: Callable[[float], Any],
    on_receipt: Callable[[dict[str, str]], None],
) -> dict[str, str]:
    """حلقةُ فحص الإقلاع مع الإعادة — **الحلقةُ التي تُشغّلها الخدمةُ نفسُها**.

    مُستخرَجةٌ من ``lifespan`` ومحقونةُ التبعيّات (الفحص · النوم · الكتابة) كي تُختبَر
    **هي** لا نسخةٌ منها. الصيغةُ الأولى كانت تختبر نسخةً محلّيّةً في ملفّ الاختبار،
    فيبقى الاختبارُ أخضرَ ولو كفّت الخدمةُ عن الإعادة أو عن الكتابة في ``app.state``
    (رصده مراجعُ #1093) — الصنفُ نفسُه الذي أُغلِق في #1092.

    كلُّ إيصالٍ يُكتَب فور وصوله، والإعادةُ تتوقّف عند أوّل حالةٍ غيرِ ``failed``.
    """
    receipt = await probe()
    on_receipt(receipt)
    for delay in delays:
        if receipt.get("status") != "failed":
            return receipt
        await sleep(delay)
        receipt = await probe()
        on_receipt(receipt)
    return receipt


#: مهلةُ فحص vLLM عند الإقلاع. ``GET /models`` لا يُركّب نصّاً، فعشرُ ثوانٍ تكفي خادماً حيّاً.
VLLM_PROBE_TIMEOUT_SECONDS = 10.0

#: التلميحُ المُسمّى في الإيصال: الحاوي ``sahool-vllm-jais`` خلف ``profiles: [vllm]``.
VLLM_PROFILE_HINT_AR = (
    "AI_PROVIDER=vllm يتطلّب خادم vLLM حيّاً: الحاوي sahool-vllm-jais لا يعمل إلّا بالملفّ "
    "الشخصيّ (docker compose --profile vllm)، أو اضبط VLLM_BASE_URL على خادمٍ قائم."
)


def _vllm_failure(reason: str, model: str, **extra: str) -> dict[str, str]:
    receipt = {"status": "failed", "provider": "vllm", "reason": reason, "model": model}
    receipt.update(extra)
    return receipt


def _ollama_digest(value: Any) -> str | None:
    if isinstance(value, str):
        digest = value.strip().lower().removeprefix("sha256:")
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            return f"sha256:{digest}"
    return None


async def observe_provider_inventory() -> dict[str, Any]:
    """Read the configured local provider inventory with a short deadline and freshness window."""
    if not generation_enabled():
        return {"status": "disabled"}
    cfg = resolve_generation()
    if cfg is None:
        return {"status": "configuration_unavailable"}
    if cfg.provider not in {"local", "vllm"}:
        return {"status": "not_probed"}

    ollama = cfg.provider == "local"
    observed_at = datetime.now(UTC)
    receipt = {
        "probe": "model_inventory",
        "provider": cfg.provider,
        "model": cfg.model,
        "observed_at": observed_at.isoformat(),
        "expires_at": (observed_at + timedelta(seconds=30)).isoformat(),
    }
    if ollama:
        url = cfg.endpoint.removesuffix("/v1/chat/completions") + "/api/tags"
        pin = (os.getenv("OLLAMA_REQUIRED_GENERATION_DIGEST") or "").strip()
    else:
        url = cfg.endpoint.removesuffix("/chat/completions") + "/models"
        pin = ""
    expected_digest = _ollama_digest(pin)
    if pin and expected_digest is None:
        return {**receipt, "status": "invalid_digest_configuration"}
    try:
        async with asyncio.timeout(3.0), httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(url, headers=cfg.headers)
            response.raise_for_status()
            payload = response.json()
        models = payload.get("models" if ollama else "data") if isinstance(payload, dict) else None
        if not isinstance(models, list) or not all(isinstance(item, dict) for item in models):
            return {**receipt, "status": "invalid_response"}
    except httpx.HTTPStatusError as exc:
        return {**receipt, "status": "unavailable", "http_status": exc.response.status_code}
    except (httpx.TimeoutException, TimeoutError):
        return {**receipt, "status": "unavailable", "reason": "timeout"}
    except (httpx.HTTPError, httpx.InvalidURL):
        return {**receipt, "status": "unavailable", "reason": "transport_error"}
    except ValueError:
        return {**receipt, "status": "invalid_response"}

    if not ollama:
        found = any(item.get("id") == cfg.model for item in models)
        return {**receipt, "status": "model_observed" if found else "model_missing"}
    model = cfg.model if ":" in cfg.model.rsplit("/", 1)[-1] else cfg.model + ":latest"
    digests = {
        _ollama_digest(item.get("digest"))
        for item in models
        if item.get("name") in (model, cfg.model) or item.get("model") in (model, cfg.model)
    }
    if not digests:
        return {**receipt, "status": "model_missing"}
    if len(digests) != 1 or None in digests:
        return {**receipt, "status": "invalid_response"}
    digest = digests.pop()
    status = (
        "digest_mismatch" if expected_digest and digest != expected_digest else "model_observed"
    )
    return {
        **receipt,
        "status": status,
        "digest": digest,
        "digest_pin_configured": bool(expected_digest),
    }


async def _ollama_pin_failure(cfg: GenConfig) -> str | None:
    if (
        cfg.provider != "local"
        or not (os.getenv("OLLAMA_REQUIRED_GENERATION_DIGEST") or "").strip()
    ):
        return None
    default = resolve_generation()
    if default != cfg:
        return "generation_model_not_pinned"
    observed = await observe_provider_inventory()
    status = observed["status"]
    if status != "model_observed":
        return status
    return None if observed["digest_pin_configured"] else "generation_model_not_pinned"


async def probe_vllm_generation(cfg: GenConfig) -> dict[str, str]:
    """فحصُ إقلاعٍ لـvLLM: الخادمُ يُجيب **ويخدم النموذجَ المُهيَّأ** — بلا بياناتِ مستخدم.

    **العطلُ الذي وُجِد هذا لأجله** (مراجعة v25، مشتقٌّ من M7): ``AI_PROVIDER=vllm``
    يوجّه التوليدَ إلى ``sahool-vllm-jais``، والحاوي لا يعمل إلّا تحت ``profiles: [vllm]``.
    فاختيارُ vllm بلا الملفّ الشخصيّ كان يُعيد ``not_requested`` هنا — ``/readyz`` يقول
    «لم يُطلَب توليد» — ثمّ يسقط كلُّ نداءٍ حيٍّ بـ``ConnectError`` إلى جواب الأدلّة
    صامتاً. الاختيارُ المُعلَن يُخفى، والعطلُ يظهر متأخّراً وغامضاً.

    الآن الإيصالُ يُسمّي السبب: ``vllm_unreachable`` (مع التلميح) · ``vllm_timeout`` ·
    ``vllm_http_error`` · ``vllm_invalid_response`` · ``vllm_model_not_served``.

    **لماذا إيصالٌ لا 503:** التوليدُ في هذه الخدمة **اختياريٌّ بعقد** (fail-safe إلى
    RAG+KG — رأسُ هذه الوحدة). وجعلُ غيابه 503 يُخرج الخدمةَ كلّها من التوجيه بينما
    جوابُ الأدلّة يعمل — فيصير عطلُ ميزةٍ اختياريّةٍ انقطاعاً كاملاً. فيُعلَن كما يُعلَن
    فشلُ Ollama: في ``generation_startup`` داخل ``/readyz``، ويُعاد فحصُه بالجدول نفسِه.
    """
    base = cfg.endpoint.removesuffix("/chat/completions")
    headers = {k: v for k, v in cfg.headers.items() if k.lower() != "content-type"}
    try:
        async with httpx.AsyncClient(timeout=VLLM_PROBE_TIMEOUT_SECONDS) as client:
            response = await client.get(base + "/models", headers=headers)
    except httpx.TimeoutException as exc:
        logger.error(
            "vLLM startup probe timed out (%s): %s", type(exc).__name__, VLLM_PROFILE_HINT_AR
        )
        return _vllm_failure(
            "vllm_timeout", cfg.model, error=type(exc).__name__, hint_ar=VLLM_PROFILE_HINT_AR
        )
    except httpx.HTTPError as exc:
        logger.error("vLLM unreachable (%s): %s", type(exc).__name__, VLLM_PROFILE_HINT_AR)
        return _vllm_failure(
            "vllm_unreachable", cfg.model, error=type(exc).__name__, hint_ar=VLLM_PROFILE_HINT_AR
        )
    if response.status_code != 200:
        logger.error("vLLM startup probe HTTP %s", response.status_code)
        return _vllm_failure("vllm_http_error", cfg.model, http_status=str(response.status_code))
    try:
        payload = response.json()
        served = sorted(
            str(item["id"]) for item in payload["data"] if isinstance(item, dict) and item.get("id")
        )
    except (ValueError, KeyError, TypeError):
        return _vllm_failure("vllm_invalid_response", cfg.model)
    if cfg.model not in served:
        logger.error("vLLM does not serve the configured model %s (served: %s)", cfg.model, served)
        return _vllm_failure(
            "vllm_model_not_served", cfg.model, served_models=",".join(served)[:200]
        )
    return {"status": "completed", "provider": "vllm", "model": cfg.model}


async def preload_local_generation() -> dict[str, str]:
    """Load the configured local model without user data or model downloads.

    Startup has its own bounded budget. Interactive generation keeps its shorter
    deadline, and the native request inherits the Ollama server's context/residency.
    This receipt describes startup only, not a guarantee of indefinite residency.

    ``vllm`` (داخليٌّ لا خارجيّ — ``provider_is_external`` لا يعدّه سحابيّاً) لا يُحمَّل
    هنا بل **يُفحَص** عبر ``probe_vllm_generation``: لا نموذجَ يُحمَّل عند الطلب في vLLM،
    والسؤالُ الذي يستحقّ الإيصالَ هو «هل الخادمُ حيٌّ ويخدم النموذج».
    """
    cfg = resolve_generation() if generation_enabled() else None
    if (
        cfg is None
        and generation_enabled()
        and _normalize_provider(os.getenv("AI_PROVIDER")) == "vllm"
    ):
        return _vllm_failure("vllm_model_unresolved", "")
    if cfg is not None and cfg.provider == "vllm":
        return await probe_vllm_generation(cfg)
    if cfg is None or cfg.provider != "local":
        return {"status": "not_requested"}
    base = cfg.endpoint.removesuffix("/v1/chat/completions")
    try:
        async with asyncio.timeout(180):
            pin_failure = await _ollama_pin_failure(cfg)
            if pin_failure is not None:
                return {"status": "failed", "reason": pin_failure, "model": cfg.model}
            async with httpx.AsyncClient(timeout=180.0) as client:
                response = await client.post(
                    base + "/api/generate",
                    headers=cfg.headers,
                    json={"model": cfg.model, "prompt": "", "stream": False},
                )
                response.raise_for_status()
                payload = response.json()
                if (
                    not isinstance(payload, dict)
                    or payload.get("done") is not True
                    or payload.get("error")
                ):
                    raise ValueError("local_model_preload_incomplete")
        return {"status": "completed", "model": cfg.model}
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        logger.warning("Local model startup preload failed (%s)", type(exc).__name__)
        return {"status": "failed", "reason": type(exc).__name__, "model": cfg.model}


def _provider_tools(
    cfg: GenConfig,
    allowed_capabilities: list[str] | None,
    allowed_tools: set[str] | None = None,
) -> list[dict[str, Any]]:
    # Jais Natural Farmer is a grounded-generation provider. Tool calls stay opt-in
    # until model-specific tool-call conformance is proven; no direct actions by default.
    if cfg.provider == "vllm" and (
        os.getenv("VLLM_ENABLE_TOOLS") or "false"
    ).strip().lower() not in {"1", "true", "yes", "on"}:
        return []
    """Provider-native tool schema, filtered by tenant capabilities before the model sees it."""
    defs = agent_tool_schema.tool_definitions(allowed_capabilities)
    # Do not advertise tools the authoritative tenant envelope cannot execute.
    # The tool-loop still enforces the same gate against fabricated model calls.
    if allowed_tools is not None:
        defs = [d for d in defs if d["name"] in allowed_tools]
    if cfg.wire_format == "openai_chat":
        return [
            {
                "type": "function",
                "function": {
                    "name": d["name"],
                    "description": d["description"],
                    "parameters": d["parameters"],
                },
            }
            for d in defs
        ]
    return [
        {
            "name": d["name"],
            "description": d["description"],
            "input_schema": d["parameters"],
        }
        for d in defs
    ]


def _compact_tool_result(item: dict[str, Any]) -> dict[str, Any]:
    """نتيجة أداة مختصرة تصلح لإرجاعها للمزوّد كتغذية tool_result."""
    return {
        "tool": item.get("tool"),
        "outcome": item.get("outcome"),
        "risk": item.get("risk"),
        "reason": item.get("reason"),
        "requires_approval": item.get("requires_approval"),
        "approval_id": item.get("approval_id"),
        "data": item.get("data"),
    }


def _outbound_tool_result(item: dict[str, Any], redact: bool) -> dict[str, Any]:
    """The compact tool result as it may leave for the provider (redacted when required)."""
    compact = _compact_tool_result(tool_governance.for_model(item))
    return redact_structured_for_external(compact) if redact else compact


def _tool_result_text(results: list[dict[str, Any]] | None, redact: bool = False) -> str:
    compact = [_outbound_tool_result(r, redact) for r in (results or [])[:8] if isinstance(r, dict)]
    return json.dumps(compact, ensure_ascii=False, sort_keys=True, default=str)


def _base_user_text(question: str, context_text: str) -> str:
    return f"الأدلّة:\n{context_text}\n\nالسؤال: {question}"


def _build_payload(
    cfg: GenConfig,
    question: str,
    context_text: str,
    max_tokens: int,
    *,
    tools: list[dict[str, Any]] | None = None,
    tool_results: list[dict[str, Any]] | None = None,
    redact_tool_results: bool = False,
) -> dict:
    """يبني الحمولة الأولى أو حمولة fallback نصيّة لنتائج الأدوات.

    الإرجاع native tool_result يتم عبر ``_build_native_tool_result_payload``؛ هذه الدالة
    باقية للحراس القديمة وللسقوط الآمن إن لم تقبل صيغة مزوّد ما."""
    tool_tail = ""
    if tool_results:
        tool_tail = (
            f"\n\nنتائج أدوات الـHarness:\n{_tool_result_text(tool_results, redact_tool_results)}"
        )
    user = f"الأدلّة:\n{context_text}{tool_tail}\n\nالسؤال: {question}"
    if cfg.wire_format == "openai_chat":
        payload = {
            "model": cfg.model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": _GROUNDED_SYSTEM_AR},
                {"role": "user", "content": user},
            ],
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        payload.update(_provider_request_fields(cfg))
        return payload
    payload = {
        "model": cfg.model,
        "max_tokens": max_tokens,
        "system": _GROUNDED_SYSTEM_AR,
        "messages": [{"role": "user", "content": user}],
    }
    if tools:
        payload["tools"] = tools
    payload.update(_provider_request_fields(cfg))
    return payload


def _arguments_for_tool_call(call: dict[str, Any]) -> str:
    return json.dumps(
        call.get("params") if isinstance(call.get("params"), dict) else {},
        ensure_ascii=False,
        sort_keys=True,
    )


def _build_native_tool_result_payload(
    cfg: GenConfig,
    question: str,
    context_text: str,
    max_tokens: int,
    *,
    provider_calls: list[dict[str, Any]],
    tool_results: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    redact_tool_results: bool = False,
) -> dict[str, Any]:
    """يرجع نتائج الأدوات للمزوّد بصيغته الأصلية: OpenAI tool messages أو Anthropic tool_result."""
    if cfg.wire_format == "openai_chat":
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _GROUNDED_SYSTEM_AR},
            {
                "role": "user",
                "content": _base_user_text(question, context_text)
                + "\n\nنتائج أدوات الـHarness: تُرفَق كرسائل tool_result أصلية أدناه.",
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": str(c.get("id") or c.get("tool_call_id") or f"call-{i}"),
                        "type": "function",
                        "function": {
                            "name": c.get("tool"),
                            "arguments": _arguments_for_tool_call(c),
                        },
                    }
                    for i, c in enumerate(provider_calls)
                ],
            },
        ]
        for i, result in enumerate(tool_results):
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(
                        result.get("tool_call_id") or result.get("id") or f"call-{i}"
                    ),
                    "name": str(result.get("tool") or "tool"),
                    "content": json.dumps(
                        _outbound_tool_result(result, redact_tool_results),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ),
                }
            )
        payload: dict[str, Any] = {
            "model": cfg.model,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        payload.update(_provider_request_fields(cfg))
        return payload

    assistant_content = [
        {
            "type": "tool_use",
            "id": str(c.get("id") or c.get("tool_call_id") or f"toolu-{i}"),
            "name": str(c.get("tool") or ""),
            "input": c.get("params") if isinstance(c.get("params"), dict) else {},
        }
        for i, c in enumerate(provider_calls)
    ]
    result_blocks = [
        {
            "type": "tool_result",
            "tool_use_id": str(r.get("tool_call_id") or r.get("id") or f"toolu-{i}"),
            "content": json.dumps(
                _outbound_tool_result(r, redact_tool_results),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
            "is_error": r.get("outcome") not in {"executed", "pending_approval"},
        }
        for i, r in enumerate(tool_results)
    ]
    payload = {
        "model": cfg.model,
        "max_tokens": max_tokens,
        "system": _GROUNDED_SYSTEM_AR,
        "messages": [
            {"role": "user", "content": _base_user_text(question, context_text)},
            {"role": "assistant", "content": assistant_content},
            {"role": "user", "content": result_blocks},
        ],
    }
    if tools:
        payload["tools"] = tools
    payload.update(_provider_request_fields(cfg))
    return payload


def _not_json(constant: str) -> None:
    raise ValueError(f"{constant} is not JSON")


class DuplicateProviderKey(ValueError):
    """Ambiguous provider JSON must not authorize any tool call."""


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise DuplicateProviderKey("a key is given twice")
    return value


def _parse_provider_arguments(
    arguments: Any, *, tool: str, complete: bool
) -> dict[str, Any] | None:
    """The provider's tool arguments as one JSON object, or ``None`` when they are not one.

    Invalid JSON, an array, a string or a number is ``None``: the call is then refused by the
    governed loop (SAFE-01), never run on a substituted ``{}``. So is text with ``NaN`` or
    ``Infinity`` (not JSON, although Python's parser takes them), with a key given twice (Python
    would keep the last one), or nested so deeply that the parser gives up (``RecursionError``).
    No arguments at all (absent, ``null`` or blank) is ``{}`` only when ``tool`` requires none and
    the provider's answer is ``complete``; a cut-off answer may have lost them.
    """
    if isinstance(arguments, str) and arguments.strip():
        try:
            arguments = json.loads(
                arguments,
                parse_constant=_not_json,
                object_pairs_hook=_object_without_duplicates,
            )
        except (ValueError, RecursionError):
            return None
    elif isinstance(arguments, str):
        arguments = None
    if arguments is None and complete and tool_governance.accepts_no_arguments(tool):
        return {}
    return arguments if isinstance(arguments, dict) else None


def _provider_call(
    call_id: Any, name: str, params: dict[str, Any] | None, *, complete: bool
) -> dict[str, Any]:
    # Decoded arguments (including Anthropic input) can still contain non-JSON numbers.
    # Do not echo those parameters into the next provider request: the transport would
    # reject them even after the governed loop correctly refused the tool.
    if params is not None and tool_governance.malformed_arguments_reason({"params": params}):
        params = None
    call: dict[str, Any] = {"id": call_id, "tool": name, "params": params or {}}
    if params is None:
        call[tool_governance.ARGUMENTS_MALFORMED_MARKER] = True
    if not complete:
        call[tool_governance.RESPONSE_INCOMPLETE_MARKER] = True
    return call


# The finish reasons with which each wire format ends an answer that may carry tool calls. Every
# other one (a cut-off, a filter, an unknown word, null, none at all) leaves the calls unproven.
_COMPLETE_FINISH_REASONS = frozenset({"tool_calls", "stop"})  # openai_chat
_COMPLETE_STOP_REASONS = frozenset({"tool_use", "end_turn"})  # messages


def _answer_is_complete(cfg: GenConfig, data: dict[str, Any]) -> bool:
    if cfg.wire_format != "openai_chat":
        reason, known = data.get("stop_reason"), _COMPLETE_STOP_REASONS
    else:
        try:
            reason, known = data["choices"][0].get("finish_reason"), _COMPLETE_FINISH_REASONS
        except (AttributeError, IndexError, KeyError, TypeError):
            return False
    return isinstance(reason, str) and reason.strip().lower() in known


def _extract_provider_tool_calls(cfg: GenConfig, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse provider-native tool calls into SAHOOL's internal {tool, params, id} shape."""
    calls: list[dict[str, Any]] = []
    complete = _answer_is_complete(cfg, data)
    try:
        if cfg.wire_format == "openai_chat":
            raw_calls = data["choices"][0].get("message", {}).get("tool_calls") or []
            for raw in raw_calls:
                fn = (raw or {}).get("function") or {}
                name = str(fn.get("name") or "")
                if not name:
                    continue
                params = _parse_provider_arguments(
                    fn.get("arguments"), tool=name, complete=complete
                )
                calls.append(_provider_call(raw.get("id"), name, params, complete=complete))
            return calls
        for block in data.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = str(block.get("name") or "")
                value = block.get("input")
                if isinstance(value, str) and value.strip():
                    params = None  # this format sends an object, never JSON text
                else:
                    params = _parse_provider_arguments(value, tool=name, complete=complete)
                calls.append(_provider_call(block.get("id"), name, params, complete=complete))
    except Exception as exc:  # noqa: BLE001 — an unreadable list of calls runs none of them
        logger.warning("tool calls of %s were unreadable: %s", cfg.provider, type(exc).__name__)
        return []
    return [c for c in calls if c.get("tool")]


def _extract_text(cfg: GenConfig, data: dict) -> str:
    """يستخرج النصّ حسب صيغة السلك؛ بنية غير متوقّعة ⇒ نصّ فارغ (يسقط المستدعي)."""
    try:
        if cfg.wire_format == "openai_chat":
            return (data["choices"][0]["message"]["content"] or "").strip()
        # Anthropic messages: content = [{type:text, text:...}, ...]
        parts = data.get("content") or []
        return "".join(b.get("text", "") for b in parts if b.get("type") == "text").strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


def _extract_stop_reason(cfg: GenConfig, data: dict[str, Any]) -> str | None:
    """Normalize provider finish/stop reason for audit-safe control flow."""
    try:
        if cfg.wire_format == "openai_chat":
            choice = (data.get("choices") or [{}])[0]
            return choice.get("finish_reason") or choice.get("stop_reason")
        return data.get("stop_reason")
    except Exception:  # noqa: BLE001 — قراءة سبب التوقّف اختياريّة؛ أيّ شكل رد غير متوقّع ⇒ None بأمان
        return None


def _stop_reason_is_incomplete(reason: str | None) -> bool:
    return str(reason or "").strip().lower() in {
        "length",
        "max_tokens",
        "model_context_window_exceeded",
        "content_filter",
        "refusal",
        "deadline_exceeded",
    }


def _native_tool_budget() -> tuple[int, int | None]:
    """Optional per-generation bound using an operator's upper estimate per tool.

    Snapshot the admitted count and unit micro-USD together, not token billing.
    Never increase the existing run limit.
    Incomplete or malformed configuration disables native tool execution.
    """
    limit = os.getenv("AI_TOOL_RUN_LIMIT_MICROUSD")
    unit = os.getenv("AI_TOOL_CALL_MAX_MICROUSD")
    if limit is None and unit is None:
        return tool_loop.DEFAULT_RUN_TOOL_BUDGET, None
    if not all(re.fullmatch(r"[0-9]{1,18}", v or "") for v in (limit, unit)) or not int(unit or 0):
        logger.warning("invalid_native_tool_cost_settings")
        return 0, None
    price = int(unit or 0)
    return min(tool_loop.DEFAULT_RUN_TOOL_BUDGET, int(limit or 0) // price), price


async def generate(
    question: str,
    context_text: str,
    requested_model: str | None = None,
    *,
    policy: dict[str, Any] | None = None,
    allowed_capabilities: list[str] | None = None,
    tool_fetcher: Callable[[str, dict[str, Any]], Any] | None = None,
    tenant_id: str | None = None,
    actor: str = "ai_agronomist",
    timestamp: str | None = None,
    max_tool_rounds: int = 1,
    max_tokens: int = 600,
    audit_saver: tool_loop.AuditSaver | None = None,
    approval_saver: tool_loop.ApprovalSaver | None = None,
    allowed_tools: set[str] | None = None,
    timeout: float | None = None,
    request_deadline: float | None = None,
) -> GenResult | None:
    """Generate a reply or fall back to evidence, preserving tool receipts on provider failure.

    يُنفِّذ سياسة مشاركة بيانات المستأجِر (``policy``) قبل الإرسال: مزوّد خارجيّ مع
    ``local_only`` يُحجَب (⇒ ``None``)، ``redacted_external`` يُرسَل سياقاً مُنقَّحاً."""
    if not generation_enabled():
        return None
    cfg = resolve_generation(requested_model)
    if cfg is None:
        return None
    if timeout is None:
        default_timeout = 20.0 if provider_is_external(cfg.provider) else 60.0
        try:
            timeout = float(os.getenv("AI_GENERATION_TIMEOUT_SECONDS", str(default_timeout)))
            if not 1 <= timeout <= 90:
                timeout = default_timeout
        except ValueError:
            timeout = default_timeout
    # NaN defeats both deadline comparisons and min(deadline, request_deadline).
    for bound in (timeout, request_deadline):
        if bound is not None and (
            type(bound) not in (int, float) or not 0 < bound <= sys.float_info.max
        ):
            return None
    prepared = prepare_context_for_provider(cfg, context_text, policy)
    if prepared is None:
        logger.info(
            "حُجِب التوليد الخارجيّ (%s) بسياسة مشاركة بيانات المستأجِر — سقوط إلى الأدلّة.",
            cfg.provider,
        )
        return None
    context_text = prepared
    # Tool results leave for the same provider as the context, so they get the same
    # redaction; otherwise redacted_external would only cover the first message.
    redact_tools = config_is_external(cfg) and _policy_mode(policy) != "full_external"
    # S11 — سؤال المستخدم يغادر للمزوّد نفسه، فيُنقَّح كالسياق؛ كان يُرسَل خاماً
    # (هاتف/بريد/إحداثيّات) في redacted_external. The question gets the context's redaction.
    if redact_tools:
        question = _redact_text(question or "")
    tool_results: list[dict[str, Any]] = []
    pending_approvals: list[dict[str, Any]] = []
    truncated = False
    rounds = 0
    # V58.2c — run-level abuse protection shared across every tool round of this generation.
    dedupe_seen: set[str] = set()
    run_spent = 0
    run_budget, unit_price = _native_tool_budget()
    tool_elapsed_ns = 0
    max_rounds = max(0, min(int(max_tool_rounds or 0), 5)) if run_budget else 0
    tools = _provider_tools(cfg, allowed_capabilities, allowed_tools) if max_rounds > 0 else []
    payload = _build_payload(cfg, question, context_text, max_tokens, tools=tools)
    text = ""
    stop_reason: str | None = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    if request_deadline is not None:
        deadline = min(deadline, request_deadline)
    if deadline <= loop.time():
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:

            async def send(body: dict[str, Any]) -> httpx.Response:
                if loop.time() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    pin_failure = await _ollama_pin_failure(cfg)
                    if pin_failure is not None:
                        logger.warning("حُجب التوليد عبر %s: %s", cfg.provider, pin_failure)
                        raise ValueError(pin_failure)
                    if loop.time() >= deadline:
                        raise TimeoutError
                    return await client.post(cfg.endpoint, headers=cfg.headers, json=body)

            async def post(body: dict[str, Any]) -> httpx.Response:
                response = await send(body)
                # A transport can complete during cancellation or without yielding.
                if loop.time() >= deadline:
                    raise TimeoutError
                return response

            resp = await post(payload)
            if resp.status_code >= 400:
                logger.warning("توليد %s فشل: HTTP %s", cfg.provider, resp.status_code)
                return None
            data = resp.json(object_pairs_hook=_object_without_duplicates)
            stop_reason = _extract_stop_reason(cfg, data)

            while True:
                provider_calls = _extract_provider_tool_calls(cfg, data)
                # Older text-only responses can omit the model. A tool request
                # must identify its model on every round before reaching the tool loop.
                if cfg.provider in {"local", "vllm"} and (provider_calls or "model" in data):
                    served = data.get("model")
                    implicit_latest = (
                        cfg.provider == "local"
                        and ":" not in cfg.model
                        and served == cfg.model + ":latest"
                    )
                    if served != cfg.model and not implicit_latest:
                        raise ValueError("provider_model_mismatch")
                # Pending approval and text-only retries withdraw the tool schemas.
                # A provider cannot resume execution by returning another call.
                if provider_calls and not payload.get("tools"):
                    stop_reason = "provider_error"
                    break
                if (
                    not provider_calls
                    or tool_fetcher is None
                    or not tenant_id
                    or run_spent >= run_budget
                    or rounds >= max_rounds
                ):
                    text = _extract_text(cfg, data)
                    break

                # Assign absent IDs once, before execution. The ledger and both wire
                # formats must refer to the same call, including a truncated batch.
                # Reserve explicit IDs first, including those later in this batch.
                reserved = {str(c["id"]) for c in provider_calls if c.get("id")}
                call_ids = {r["tool_call_id"] for r in tool_results}
                ordinal = len(tool_results)
                for call in provider_calls:
                    if call.get("id"):
                        call_id = str(call["id"])
                    else:
                        while f"req-{ordinal}" in reserved or f"req-{ordinal}" in call_ids:
                            ordinal += 1
                        call_id = f"req-{ordinal}"
                    if call_id in call_ids:
                        raise DuplicateProviderKey("duplicate tool call id")
                    call["id"] = call_id
                    call_ids.add(call_id)

                # Off the event loop: read tools can be CPU-bound (zoning k-means).
                if loop.time() >= deadline:
                    raise TimeoutError
                started = perf_counter_ns()
                loop_out = await tool_loop.run_tool_calls_in_thread(
                    provider_calls,
                    deadline=deadline,
                    allowed_capabilities=allowed_capabilities,
                    fetcher=tool_fetcher,
                    tenant_id=tenant_id,
                    actor=actor,
                    timestamp=timestamp or "provider-native",
                    provider=cfg.provider,
                    model=cfg.model,
                    audit_saver=audit_saver,
                    approval_saver=approval_saver,
                    run_budget=run_budget,
                    run_spent=run_spent,
                    dedupe_seen=dedupe_seen,
                    stop_on_pending=True,
                    allowed_tools=allowed_tools,
                )
                tool_elapsed_ns += perf_counter_ns() - started
                batch_results = list(loop_out.get("tool_calls") or [])
                tool_results.extend(batch_results)
                pending_approvals.extend(list(loop_out.get("pending_approvals") or []))
                truncated = truncated or bool(loop_out.get("truncated"))
                run_spent += int(loop_out.get("handled_count") or 0)
                rounds += 1

                # إن وصلت أدوات تحتاج موافقة، نعيدها للمزوّد كـ tool_result ثم نمنع أدوات إضافية
                # كي يُكمل جواباً يشرح أن التنفيذ بانتظار الإنسان. V58.2c — كذلك نمنع أدوات إضافية
                # عند نفاد ميزانية الأدوات لهذا الـrun (يُكمل النموذج نصّاً على النتائج المتاحة).
                budget_left = run_spent < run_budget
                next_tools = (
                    tools if rounds < max_rounds and not pending_approvals and budget_left else None
                )
                payload = _build_native_tool_result_payload(
                    cfg,
                    question,
                    context_text,
                    max_tokens,
                    # The governed loop handles a prefix. Both wire formats require
                    # a matching result for every call replayed to the provider.
                    provider_calls=provider_calls[: len(batch_results)],
                    tool_results=batch_results,
                    tools=next_tools,
                    redact_tool_results=redact_tools,
                )
                resp = await post(payload)
                if resp.status_code >= 400:
                    logger.warning(
                        "توليد %s بعد الأدوات فشل: HTTP %s", cfg.provider, resp.status_code
                    )
                    # سقوط نصي متوافق مع الحراس القديمة/المزوّدات غير المكتملة.
                    payload = _build_payload(
                        cfg,
                        question,
                        context_text,
                        max_tokens,
                        tools=None,
                        tool_results=tool_results,
                        redact_tool_results=redact_tools,
                    )
                    resp = await post(payload)
                    if resp.status_code >= 400:
                        stop_reason = "provider_error"
                        break
                data = resp.json(object_pairs_hook=_object_without_duplicates)
                stop_reason = _extract_stop_reason(cfg, data)
    except (TimeoutError, httpx.TimeoutException):
        logger.warning("انتهت مهلة التوليد عبر %s", cfg.provider)
        text = ""
        stop_reason = "deadline_exceeded"
    except Exception as e:  # noqa: BLE001 — أيّ فشل ⇒ سقوط آمن إلى الأدلّة
        logger.warning("تعذّر التوليد عبر %s: %s", cfg.provider, type(e).__name__)
        if isinstance(e, RecursionError | DuplicateProviderKey) and tools and tenant_id:
            # Nested deeper than the parser goes, or a key given twice: no call in it can be named.
            tool_loop.audit_unreadable_answer(
                audit_saver,
                tenant_id=tenant_id,
                actor=actor,
                timestamp=timestamp or "provider-native",
                provider=cfg.provider,
                model=cfg.model,
            )
        text = ""
        stop_reason = "provider_error"
    if not text and not tool_results and not pending_approvals:
        return None
    incomplete = not text or _stop_reason_is_incomplete(stop_reason)
    if incomplete and text:
        text = (
            text
            + "\n\nتنبيه: أوقف المزوّد الاستجابة قبل اكتمالها؛ راجع الأدلة أو أعد الطلب بنطاق أضيق."
        )
    return GenResult(
        text=text,
        model=cfg.model,
        provider=cfg.provider,
        tool_calls=tool_results,
        pending_approvals=pending_approvals,
        tool_calls_truncated=truncated,
        tool_rounds=rounds,
        tool_calls_handled=run_spent,
        tool_elapsed_ns=tool_elapsed_ns,
        tool_cost_bound_microusd=run_spent * unit_price if unit_price is not None else None,
        stop_reason=stop_reason,
        incomplete=incomplete,
    )
