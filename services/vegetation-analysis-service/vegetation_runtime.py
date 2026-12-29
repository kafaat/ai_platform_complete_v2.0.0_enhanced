"""Runtime implementation for vegetation analysis.

Extracted from ``main.py`` as a behavior-preserving P1 decomposition step. The
FastAPI entrypoint re-exports these names so existing routers and tests that
refer to ``main.X`` keep working while computation/provider logic lives here.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import uuid
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from fastapi import HTTPException
from fastapi.security import HTTPBearer
from prometheus_client import (
    CONTENT_TYPE_LATEST,  # noqa: F401 — إعادة تصدير للواجهة/الحُرّاس (نمط main.X)
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,  # noqa: F401 — إعادة تصدير للواجهة/الحُرّاس (نمط main.X)
)
from vegetation_contracts import (
    build_snapshot,
    canonical_hash,
    derive_lai_from_ndvi,
    quality_gate,
)

from shared.contracts.remote_sensing import CanonicalObservationV1
from shared.security.access_tokens import decode_access_token
from shared.security.cors_policy import parse_cors_origins
from shared.security.service_tenant_assertion import create_tenant_assertion

try:
    from shared.logging_config import setup_logging

    logger = setup_logging("vegetation-analysis-service")
except ImportError:
    logging.basicConfig(
        level=logging.INFO, format='{"time":"%(asctime)s","svc":"vegetation","msg":"%(message)s"}'
    )
    logger = logging.getLogger("vegetation-analysis-service")

# ── Config ─────────────────────────────────────────────────────
NATS_URL = os.getenv("NATS_URL", "nats://sahool-nats:4222")
CORS_ORIGINS = parse_cors_origins(os.getenv("CORS_ORIGINS"), allow_credentials=True)

# تفضيل NDVI الحقيقيّ من raster-service (بكسليّ، Sentinel-2) على التقدير التركيبيّ.
# مُفعَّل افتراضيّاً؛ يبقى مفتاح إيقاف (=0) لأغراض التشغيل. fail-safe بالكامل:
# أيّ تعذّر/مهلة/غياب طبقة ⇒ ارتداد للتقدير المُعلَّم الحاليّ (السلوك لا يسوء أبداً).
RASTER_SERVICE_URL = os.getenv("RASTER_SERVICE_URL", "http://sahool-raster-service:8001").rstrip(
    "/"
)
VEGETATION_PREFER_RASTER = os.getenv("VEGETATION_PREFER_RASTER", "1") not in (
    "0",
    "false",
    "False",
    "",
)
VEGETATION_REAL_ONLY = os.getenv(
    "VEGETATION_REAL_ONLY",
    "1" if os.getenv("SAHOOL_ENV", "development").lower() == "production" else "0",
) not in ("0", "false", "False", "")
VEGETATION_MIN_QUALITY = float(os.getenv("VEGETATION_MIN_QUALITY", "0.55"))

# خريطة مؤشّر vegetation → اسم المؤشّر الحقيقيّ في raster band_math (يُحسب per-pixel
# من Sentinel-2 الحقيقيّ عبر STAC العامّ المجّانيّ — بلا اعتمادات). ما ليس هنا يبقى
# تقديريّاً بصدق: lai (يحتاج نموذجاً)، cwsi (يحتاج نطاقاً حراريّاً LST)، ndwi/gndvi/
# recl (نطاقات/صيَغ خارج band_math). «savi» يحمل MSAVI2 ويُعلَن ذلك (_PUBLISHED_AS).
_RASTER_REAL_INDEX = {"evi": "evi", "savi": "msavi", "ndmi": "moisture"}
# قرار المالك 2026-12-05 (#1755، R1 AG-03): المفتاح العامّ «savi» يحمل قيمة MSAVI2 من
# raster (الإدخال الافتراضيّ يُنتج msavi لا savi). يبقى المفتاح للتوافق، ويُعلَن المؤشّر
# الفعليّ وصيغته في كلّ ردّ بدل الإيحاء بأنّه SAVI (L=0.5).
_PUBLISHED_AS = {
    "savi": {
        "actual_indicator": "msavi",
        "formula_ref": "raster_quality.INDICATOR_FORMULAS.msavi",
    },
}

RASTER_SERVICE_TOKEN = os.getenv("SAHOOL_AGENT_TOKEN", "")
VEGETATION_NDVI_BATCH_READ = os.getenv("VEGETATION_NDVI_BATCH_READ", "0") == "1"
FIELD_SERVICE_TENANT_ASSERTION_KEY = os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", "")
FIELD_SERVICE_TENANT_ASSERTION_KEY_ID = os.getenv(
    "FIELD_SERVICE_TENANT_ASSERTION_KEY_ID", "current"
)
FIELD_SERVICE_CALLER = "vegetation-analysis-service"
INDICATORS_SERVICE_URL = os.getenv(
    "INDICATORS_SERVICE_URL", "http://indicators-service:8000"
).rstrip("/")
VEGETATION_PREFER_CANONICAL_OBSERVATIONS = os.getenv(
    "VEGETATION_PREFER_CANONICAL_OBSERVATIONS", "1"
) not in ("0", "false", "False", "")
VEGETATION_CANONICAL_SHADOW = os.getenv("VEGETATION_CANONICAL_SHADOW", "1") not in (
    "0",
    "false",
    "False",
    "",
)


# ── مصدر الحقول (Field source) — إغلاق مرن نحو خدمة الحقول ──────────────
# هذه الخدمة لا تملك pool قاعدة (لا asyncpg ولا DATABASE_URL — راجع رأس الملفّ
# واللايف‌سايكل). لذلك «القاعدة» تُقرأ عبر **field-management-service** (المالك
# المُعلَن لجدول fields + RLS + PostGIS حسب docs/architecture/db_ownership.yml؛ راجع
# GET /internal/fields/{id} الذي يُرجِع هندسة GeoJSON). نحوّل الهندسة إلى bbox محليّاً
# (مكافئ ST_Envelope) بصدق — لا نلفّق هندسة. كلّ المسار fail-soft خلف علم مُطفأ
# افتراضيّاً ⇒ السلوك الحاليّ تماماً. لا ارتداد للمنصّة.
#
# FEATURE_SENTINEL_DB_FIELDS: علم تفعيل قراءة الحقول من خدمة الحقول. off ⇒
#   السجلّ التركيبيّ القديم حصراً (لا تغيير سلوكيّ).
# ALLOW_LEGACY_FIELD_REGISTRY: عند false، فشلُ مصدر القاعدة لا يرتدّ للسجلّ القديم
#   (يُعيد None). الافتراض true ⇒ ارتداد مرن موسوم `legacy_field_registry_used`.
# FIELD_SERVICE_URL: قاعدة عنوان field-management-service لقراءة الحقل (إن غاب ⇒ لا
#   منفذ قاعدة، فيرتدّ للسجلّ بحسب ALLOW_LEGACY_FIELD_REGISTRY).
def _flag_enabled(value: str | None, *, default: bool) -> bool:
    """تطبيع علم بيئة منطقيّ (منطق نقيّ قابل للعزل — يُختبَر في الوحدة).

    قيم الإطفاء المتعارَفة: "0"/"false"/"False"/"" ⇒ False. أيّ شيء آخر ⇒ True.
    None (المتغيّر غير مضبوط) ⇒ القيمة الافتراضيّة.
    """
    if value is None:
        return default
    return value not in ("0", "false", "False", "")


PLATFORM_API_URL = os.getenv("PLATFORM_API_URL", "").rstrip("/")
# Field truth now lives in field-management-service (the declared owner of the
# `fields` table per docs/architecture/db_ownership.yml). It exposes service-token
# internal reads at /internal/fields[/{id}] — the tenant-scoped read that used to be
# duplicated on the platform. We read fields ONLY from here (no platform fallback).
FIELD_SERVICE_URL = os.getenv("FIELD_SERVICE_URL", "").rstrip("/")
# Runtime field truth is owned by field-management-service. Legacy synthetic field
# fixtures are disabled in every environment; tests must inject fixtures explicitly.
FEATURE_SENTINEL_DB_FIELDS = _flag_enabled(
    os.getenv("FEATURE_SENTINEL_DB_FIELDS"), default=bool(FIELD_SERVICE_URL)
)
ALLOW_LEGACY_FIELD_REGISTRY = _flag_enabled(os.getenv("ALLOW_LEGACY_FIELD_REGISTRY"), default=False)
# AC-6 evidence producer: push content-addressed vegetation snapshots to the
# decision-service immutable evidence store. Opt-in (default off) and fail-soft:
# the analysis response always reports the push outcome honestly, never hides it.
VEGETATION_EVIDENCE_PUSH_ENABLED = _flag_enabled(
    os.getenv("VEGETATION_EVIDENCE_PUSH_ENABLED"), default=False
)
DECISION_SERVICE_URL = os.getenv(
    # الافتراض يطابق خدمة compose الفعليّة (sahool-decision-service على المنفذ 8160) لا اسماً
    # أو منفذاً وهميّاً — الافتراض الخاطئ سابقاً كان يجعل دفع لقطات النبات يفشل صامتاً عند غياب env.
    "DECISION_SERVICE_URL",
    "http://sahool-decision-service:8160",
).rstrip("/")

security = HTTPBearer(auto_error=False)

# ── تحقّق JWT حقيقيّ (كان يُقبل أيّ Bearer غير فارغ بلا تحقّق توقيع) ──
# RS256 (غير متماثل) لإنهاء shared trust domain: auth يوقّع بمفتاحه الخاصّ والخدمة تتحقّق
# بالمفتاح العامّ (آمن للتوزيع). عند ضبط JWT_PUBLIC_KEY نتحقّق بـRS256؛ وإلّا HS256 (تطوير).
_VEG_JWT_PUBLIC = os.getenv("JWT_PUBLIC_KEY", "").strip()
_VEG_JWT_SECRET = _VEG_JWT_PUBLIC if _VEG_JWT_PUBLIC else os.getenv("JWT_SECRET", "")
_VEG_JWT_ALG = "RS256" if _VEG_JWT_PUBLIC else "HS256"
# المُصدِرون الداخليّون المسموح بهم — يُفرَض بعد فكّ التوكن (تدقيق B: iss لم يُفحَص).
_ALLOWED_ISS = {"sahool-auth", "sahool-platform"}

# تحصين الإنتاج (fail-closed، تماثُل مع auth/المنصّة): RS256 إلزاميّ — HS256 سرّ متماثل
# مشترَك لا يُنهي shared trust domain (أيّ خدمة تحمله تُزوّر توكناً). في الإنتاج بلا
# JWT_PUBLIC_KEY نرفض الإقلاع ما لم يُعطَّل صراحةً (مهرب ترحيل SAHOOL_ALLOW_HS256_IN_PROD=1).
if (
    not _VEG_JWT_PUBLIC
    and os.getenv("SAHOOL_ENV", "development").strip().lower() == "production"
    and os.getenv("SAHOOL_ALLOW_HS256_IN_PROD", "").strip().lower()
    not in {"1", "true", "yes", "on"}
):
    raise RuntimeError(
        "RS256 مطلوب في الإنتاج: اضبط JWT_PUBLIC_KEY (HS256 لا يُنهي shared trust domain). "
        "للترحيل المؤقّت فقط: SAHOOL_ALLOW_HS256_IN_PROD=1."
    )
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _verify_claims(token) -> dict:
    """يتحقّق من توقيع JWT وaudience، ويُرجِع المطالبات. fail-closed."""
    if not token or not token.credentials:
        raise HTTPException(401, "Authentication required")
    if not _VEG_JWT_SECRET or len(_VEG_JWT_SECRET) < 32:
        raise HTTPException(503, "JWT_SECRET غير مضبوط")
    try:
        payload = decode_access_token(
            token.credentials,
            _VEG_JWT_SECRET,
            algorithm=_VEG_JWT_ALG,
            backend="pyjwt",
            site="vegetation-analysis:_verify_claims",
        )
    except Exception:
        raise HTTPException(401, "توكن غير صالح") from None
    # تدقيق B: افرض المُصدِر بعد فكّ ناجح — مُصدِر مجهول ⇒ 401 كتوكن غير صالح.
    if payload.get("iss") not in _ALLOWED_ISS:
        raise HTTPException(401, "مُصدِر التوكن غير مسموح")
    return payload


def _tenant_from_claims(claims: dict) -> str:
    """المستأجِر من التوكن لا من العميل — يمنع حقن موضوع NATS عابر المستأجرين."""
    tid = str(claims.get("tenant_id") or "")
    if not tid:
        raise HTTPException(401, "توكن بلا مستأجِر")
    return tid


def _valid_date(s: str) -> str:
    """يتحقّق أنّ التاريخ بصيغة YYYY-MM-DD — يمنع حقن OData/الاستعلام المتسلسل."""
    if not _ISO_DATE_RE.match(s):
        raise HTTPException(400, "صيغة تاريخ غير صالحة (YYYY-MM-DD)")
    return s


# ── Prometheus (FIXED: removed field_id label to prevent cardinality explosion) ──
def _safe_metric(factory, *args, **kwargs):
    """مقياس Prometheus آمن عند إعادة الاستيراد: الاختبارات تُحمّل هذه الوحدة عبر
    exec_module أكثر من مرّة، فالتسجيل المكرّر في السجلّ الافتراضيّ العالميّ يرمي
    ValueError. عندها نُنشئ المقياس في سجلّ خاصّ معزول كي تبقى الوحدة قابلة للتحميل
    (الإنتاج يُحمّلها مرّة واحدة فتُسجَّل عادةً في السجلّ الافتراضيّ)."""
    try:
        return factory(*args, **kwargs)
    except ValueError:
        return factory(*args, registry=CollectorRegistry(), **kwargs)


ANALYSIS_COUNT = _safe_metric(
    Counter,
    "sahool_vegetation_analysis_total",
    "Vegetation analysis requests",
    ["source", "status"],
)
# نتيجة نشر حدث «صورة جديدة» منفصلةٌ عن نجاح التحليل: فشلُ النشر لا يُعَدّ تسليماً.
SATELLITE_EVENT_PUBLISH = _safe_metric(
    Counter,
    "sahool_vegetation_satellite_event_publish_total",
    "Satellite-image event publish outcomes (JetStream PubAck)",
    ["status"],
)
ANALYSIS_LATENCY = _safe_metric(
    Histogram,
    "sahool_vegetation_analysis_duration_seconds",
    "Vegetation analysis duration",
    ["source"],
)

# ── Field geometry registry ────────────────────────────────────
FIELD_REGISTRY: dict[str, dict] = {}


# ── مُحمِّل الحقول المرن (graceful field loader) ─────────────────────
def select_field_source(
    *,
    feature_db: bool,
    allow_legacy: bool,
    db_available: bool,
) -> str:
    """يختار مصدر الحقل (منطق نقيّ قابل للعزل — يُختبَر في الوحدة).

    يُرجِع أحد: "db" (اقرأ من القاعدة/المنصّة)، "legacy" (السجلّ التركيبيّ مع وسم
    صدق)، أو "none" (لا مصدر — العلم يمنع السجلّ القديم وفشل القاعدة).

    القرار لا يعتمد على I/O؛ `db_available` يُمرَّر من المتّصِل بعد محاولة القراءة.
      - العلم مُطفأ ⇒ السجلّ القديم دائماً (السلوك الحاليّ تماماً).
      - العلم مُفعَّل + قراءة قاعدة ناجحة ⇒ "db".
      - العلم مُفعَّل + فشل قاعدة + ارتداد مسموح ⇒ "legacy".
      - العلم مُفعَّل + فشل قاعدة + ارتداد ممنوع ⇒ "none".
    """
    if not feature_db:
        return "legacy"
    if db_available:
        return "db"
    return "legacy" if allow_legacy else "none"


def _geometry_to_bbox(geometry: dict | None) -> list[float] | None:
    """GeoJSON Polygon/MultiPolygon ⇒ bbox [minx, miny, maxx, maxy] (مكافئ
    ST_Envelope محليّاً). صدق: لا تلفيق — يُرجِع None لو الهندسة غائبة/غير صالحة.
    """
    if not isinstance(geometry, dict):
        return None
    coords = geometry.get("coordinates")
    if not coords:
        return None
    xs: list[float] = []
    ys: list[float] = []

    def _walk(node) -> None:
        # ورقة الإحداثيّة [x, y, ...] أو قائمة متداخلة.
        if (
            isinstance(node, (list, tuple))
            and len(node) >= 2
            and all(isinstance(v, (int, float)) for v in node[:2])
        ):
            xs.append(float(node[0]))
            ys.append(float(node[1]))
            return
        if isinstance(node, (list, tuple)):
            for child in node:
                _walk(child)

    _walk(coords)
    if not xs or not ys:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


def _kind(exc: BaseException) -> str:
    """The error's type and HTTP status for the log, never its text.

    Library errors quote what they refused: a header with the service token in it, or a whole body.
    """
    status = getattr(exc, "status_code", None) or getattr(
        getattr(exc, "response", None), "status_code", None
    )
    if type(status) is int and 100 <= status <= 599:
        return f"{type(exc).__name__} {status}"
    return type(exc).__name__


def _check_headers(*values: str) -> None:
    """Reject malformed values before HTTP debug logs can quote them."""
    if any(not v.isascii() or not v.isprintable() or v != v.strip() for v in values):
        raise httpx.LocalProtocolError("invalid outbound header")


async def _nats_error(exc: Exception) -> None:
    # The driver's default callback logs exc_info, including the original error text.
    logger.warning("NATS transport error: %s", _kind(exc))


async def _load_field_from_db(field_id: str, tenant_id: str | None = None) -> dict | None:
    """يقرأ الحقل من field-management-service (المالك المُعلَن لجدول fields + RLS
    + PostGIS حسب docs/architecture/db_ownership.yml). يُحوّل هندسة GeoJSON ⇒ bbox
    (مكافئ ST_Envelope) بصدق.

    قيد معماريّ صريح: هذه الخدمة بلا pool قاعدة خاصّ بها (لا asyncpg/DATABASE_URL)،
    فالعزل عبر المستأجِر (RLS / set app.current_tenant) يُفرَض في **خدمة الحقول** خلف
    GET /internal/fields/{id} (مُرشَّح بالمستأجِر هناك). نمرّر المستأجِر ترويسةً
    موثّقة. لو غاب FIELD_SERVICE_URL ⇒ لا منفذ قاعدة (None، fail-soft). لا ارتداد للمنصّة.

    fail-soft مطلق: أيّ تعذّر/مهلة/هندسة غير صالحة ⇒ None (يقرّر المتّصِل الارتداد).
    """
    if not FIELD_SERVICE_URL or not RASTER_SERVICE_TOKEN:
        return None
    headers = {
        "Accept": "application/json",
        "X-Agent-Token": RASTER_SERVICE_TOKEN,
        "X-Service-Name": FIELD_SERVICE_CALLER,
    }
    if tenant_id:
        headers["X-Tenant-Id"] = str(tenant_id)
        if not FIELD_SERVICE_TENANT_ASSERTION_KEY:
            raise HTTPException(503, "field_tenant_assertion_unavailable")
        request_id = str(uuid.uuid4())
        path = f"/internal/fields/{field_id}"
        headers["X-Request-Id"] = request_id
        headers["X-Tenant-Assertion"] = create_tenant_assertion(
            FIELD_SERVICE_TENANT_ASSERTION_KEY,
            FIELD_SERVICE_CALLER,
            str(tenant_id),
            key_id=FIELD_SERVICE_TENANT_ASSERTION_KEY_ID,
            method="GET",
            path=path,
            request_id=request_id,
        )
    # Distinct failure mapping — an unavailable/auth failure must NOT be masked as a
    # missing field (that masking is the very bug this extraction fixes). Only a real
    # 404 from the owner is a genuine "not found" (⇒ None ⇒ caller's honest 404).
    try:
        _check_headers(*headers.values())
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get(f"{FIELD_SERVICE_URL}/internal/fields/{field_id}", headers=headers)
    except Exception as e:  # noqa: BLE001 — الشبكة/المهلة ⇒ المالك غير متاح (لا يُخفى كـ404)
        logger.warning("field owner unavailable field_id=%s err=%s", field_id, _kind(e))
        r = None
    if r is None:
        raise HTTPException(503, "field_owner_unavailable") from None
    if r.status_code == 404:
        return None  # الحقل غير موجود لهذا المستأجِر (المتّصِل يرفع 404 صريحاً)
    if r.status_code in (401, 403):
        logger.error(
            "field owner auth-contract failure status=%s field=%s", r.status_code, field_id
        )
        raise HTTPException(502, "field_owner_auth_contract")
    if r.status_code != 200:
        logger.warning("field owner status=%s field=%s", r.status_code, field_id)
        raise HTTPException(503, "field_owner_unavailable")
    data = r.json()
    bbox = _geometry_to_bbox(data.get("geometry"))
    if bbox is None:
        return None
    return {
        "name": data.get("name") or field_id,
        "bbox": bbox,
        "area_ha": data.get("area_ha"),
        "crop": data.get("crop") or data.get("crop_type"),
        "soil": data.get("soil") or data.get("soil_type"),
        "source": "platform-db",
    }


async def list_fields_from_platform(tenant_id: str) -> list[dict]:
    """Return the tenant-scoped field catalog from field-management-service.

    field-management-service is the declared owner of the `fields` table. No local
    enumeration fallback is permitted, and there is NO platform fallback. The service
    token authenticates the internal caller while X-Tenant-Id scopes the query.

    (Name kept as ``list_fields_from_platform`` to avoid touching importers.)
    """
    if not FIELD_SERVICE_URL or not RASTER_SERVICE_TOKEN:
        raise HTTPException(503, "field catalog is not configured")
    if not FIELD_SERVICE_TENANT_ASSERTION_KEY:
        raise HTTPException(503, "field_tenant_assertion_unavailable")
    headers = {
        "Accept": "application/json",
        "X-Agent-Token": RASTER_SERVICE_TOKEN,
        "X-Service-Name": FIELD_SERVICE_CALLER,
        "X-Tenant-Id": str(tenant_id),
    }
    request_id = str(uuid.uuid4())
    headers["X-Request-Id"] = request_id
    headers["X-Tenant-Assertion"] = create_tenant_assertion(
        FIELD_SERVICE_TENANT_ASSERTION_KEY,
        FIELD_SERVICE_CALLER,
        str(tenant_id),
        key_id=FIELD_SERVICE_TENANT_ASSERTION_KEY_ID,
        method="GET",
        path="/internal/fields",
        request_id=request_id,
    )
    try:
        # Service-to-service enumeration against the field owner. Service-token
        # protected; tenant is our JWT-derived X-Tenant-Id header. No user Bearer JWT.
        _check_headers(*headers.values())
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(f"{FIELD_SERVICE_URL}/internal/fields", headers=headers)
    except Exception as exc:  # noqa: BLE001
        logger.warning("field catalog unavailable tenant=%s: %s", tenant_id, _kind(exc))
        response = None
    if response is None:
        raise HTTPException(503, "field_owner_unavailable") from None
    if response.status_code in (401, 403):
        logger.error("field owner auth-contract failure status=%s", response.status_code)
        raise HTTPException(502, "field_owner_auth_contract")
    if response.status_code != 200:
        raise HTTPException(503, "field_owner_unavailable")
    if VEGETATION_NDVI_BATCH_READ:
        # A corrupt or partial catalog must never look like an empty tenant
        # or reduce the number of fields submitted to the raster owner.
        try:
            items = response.json()
        except (ValueError, RecursionError):
            raise HTTPException(502, "invalid_field_catalog") from None
        if isinstance(items, dict):
            envelope = items
            keys = [key for key in ("fields", "items", "data") if key in envelope]
            # Anything else in the envelope may say the list is cut short or failed.
            known = {"tenant_id", "count", "total", "success", "partial", "has_more"}
            if (
                len(keys) != 1
                or not set(envelope) <= {*keys, *known, "next_cursor", "error"}
                or envelope.get("tenant_id", tenant_id) != tenant_id
                or envelope.get("success", True) is not True
                or envelope.get("partial", False) is not False
                or envelope.get("has_more", False) is not False
                or envelope.get("next_cursor")
                or envelope.get("error")
            ):
                raise HTTPException(502, "invalid_field_catalog")
            items = envelope[keys[0]]
            for key in ("count", "total"):
                if key in envelope and (
                    type(envelope[key]) is not int
                    or not isinstance(items, list)
                    or envelope[key] != len(items)
                ):
                    raise HTTPException(502, "invalid_field_catalog")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise HTTPException(502, "invalid_field_catalog")
        return items
    payload = response.json()
    if isinstance(payload, dict):
        items = payload.get("fields") or payload.get("items") or payload.get("data") or []
    elif isinstance(payload, list):
        items = payload
    else:
        items = []
    return [item for item in items if isinstance(item, dict)]


async def load_field(
    field_id: str,
    tenant_id: str | None = None,
    *,
    user_bearer: str | None = None,
) -> dict | None:
    """مُحمِّل الحقول المرن (الإغلاق المرن — لا كسر).

    خلف FEATURE_SENTINEL_DB_FIELDS (مُطفأ افتراضيّاً) يحاول قراءة الحقل من القاعدة/
    المنصّة؛ وإلّا — أو عند الفشل المسموح بارتداده — يرتدّ للسجلّ التركيبيّ القديم
    مع وسم صدق `legacy_field_registry_used`. لا يرفع استثناءً على مسار القراءة.

    user_bearer: JWT المستخدم يُمرَّر لـ_load_field_from_db لمصادقة طلب المنصّة.

    ملاحظة صدق: السجلّ القديم تقدير تركيبيّ (synthetic)، لا هندسة per-pixel حقيقيّة.
    """
    db_field: dict | None = None
    if FEATURE_SENTINEL_DB_FIELDS:
        try:
            db_field = await _load_field_from_db(field_id, tenant_id)
        except HTTPException:
            # owner-unavailable (503) / auth-contract (502) propagate with their
            # distinct status — they must NOT be swallowed to a misleading 404.
            raise
        except Exception as e:  # noqa: BLE001 — fail-soft شامل لغير HTTP
            logger.warning("db_field_load_error field_id=%s err=%s", field_id, _kind(e))
            db_field = None

    source = select_field_source(
        feature_db=FEATURE_SENTINEL_DB_FIELDS,
        allow_legacy=ALLOW_LEGACY_FIELD_REGISTRY,
        db_available=db_field is not None,
    )
    if source == "db":
        return db_field
    if source == "none":
        # العلم يمنع السجلّ القديم وفشلت القاعدة ⇒ لا مصدر (لا ارتداد تركيبيّ).
        logger.warning("field_source_unavailable field_id=%s (legacy disabled)", field_id)
        return None
    # Runtime paths never return synthetic field metadata. Compatibility flag is
    # retained only so stale deployments fail visibly instead of fabricating data.
    logger.error("legacy_field_registry_forbidden field_id=%s", field_id)
    return None


# Provider credentials and direct provider access were removed by RIV ownership consolidation.
# vegetation-analysis-service consumes only validated raster-service products.


WATER_STRESS_INPUTS = ("ndmi", "msi")


def _derive_water_stress_from_observed(indices: dict[str, float]) -> float | None:
    """Interpret observed NDMI/MSI without recomputing spectral indices.

    Neither input observed ⇒ ``None`` (unavailable). A neutral-looking 0.5 here was
    read downstream as "moderate water stress derived from observed NDMI/MSI",
    downgraded an NDVI-0.86 canopy to fair/55 and entered the satellite event.
    """
    ndmi = indices.get("ndmi")
    msi = indices.get("msi")
    components: list[float] = []
    if ndmi is not None:
        components.append(max(0.0, min(1.0, (0.4 - float(ndmi)) / 0.8)))
    if msi is not None:
        components.append(max(0.0, min(1.0, (float(msi) - 0.4) / 1.6)))
    return round(sum(components) / len(components), 3) if components else None


# No crop stage, season or expected-harvest context reaches this service (the field
# record carries name/bbox/area/crop/soil only), so no class below is an agronomic
# health verdict: NDVI 0.1 is "critical" for a dense vegetative canopy but normal at
# establishment or after harvest. Every class says so explicitly (RS-F03).
_NO_PHENOLOGY_CONTEXT = {
    "agronomic_health": None,
    "agronomic_health_assessed": False,
    "phenology_context": "unavailable",
    "abstention_reason": "crop_stage_and_season_context_unavailable",
}
_GREENNESS_LABEL_AR = {
    "excellent": "خضرة عالية جداً",
    "good": "خضرة عالية",
    "fair": "خضرة متوسّطة",
    "poor": "خضرة منخفضة",
    "critical": "خضرة منخفضة جداً",
}
_GREENNESS_NOTE_AR = (
    "تصنيف لخضرة الغطاء من NDVI وحده، لا حكم على صحّة المحصول: بلا مرحلة نموّ أو موسم "
    "قد تكون الخضرة المنخفضة طبيعيّة عند الإنبات أو بعد الحصاد."
)


def _health_classification(ndvi: float, cwsi: float | None = None) -> dict:
    """Canopy class from NDVI and, when it was actually measured, CWSI.

    Without a measured CWSI the class rests on NDVI alone and says so (``basis``) — the
    raster "current" path has no water-stress estimate, and assuming a constant one both
    crashed callers that omitted it and downgraded a dense canopy (0.86) to "fair".

    The legacy keys (status/label_ar/color/score) are kept for consumers, but the
    NDVI-only class is labelled as canopy greenness and ``agronomic_health`` is null:
    without crop stage/season context this service abstains from a health verdict.
    """
    if cwsi is None:
        if ndvi >= 0.72:
            out = {"status": "excellent", "label_ar": "ممتاز", "color": "#16a34a", "score": 95}
        elif ndvi >= 0.55:
            out = {"status": "good", "label_ar": "جيد", "color": "#65a30d", "score": 75}
        elif ndvi >= 0.38:
            out = {"status": "fair", "label_ar": "مقبول", "color": "#ca8a04", "score": 55}
        elif ndvi >= 0.20:
            out = {"status": "poor", "label_ar": "منخفض", "color": "#f97316", "score": 35}
        else:
            out = {"status": "critical", "label_ar": "حرج", "color": "#dc2626", "score": 10}
        return {
            **out,
            "label_ar": _GREENNESS_LABEL_AR[out["status"]],
            "basis": "ndvi_only",
            "semantics": "canopy_greenness",
            "note_ar": _GREENNESS_NOTE_AR,
            **_NO_PHENOLOGY_CONTEXT,
        }
    if ndvi >= 0.72 and cwsi < 0.3:
        out = {"status": "excellent", "label_ar": "ممتاز", "color": "#16a34a", "score": 95}
    elif ndvi >= 0.55 and cwsi < 0.5:
        out = {"status": "good", "label_ar": "جيد", "color": "#65a30d", "score": 75}
    elif ndvi >= 0.38 and cwsi < 0.7:
        out = {"status": "fair", "label_ar": "مقبول", "color": "#ca8a04", "score": 55}
    elif ndvi >= 0.20:
        out = {"status": "poor", "label_ar": "منخفض", "color": "#f97316", "score": 35}
    else:
        out = {"status": "critical", "label_ar": "حرج", "color": "#dc2626", "score": 10}
    return {**out, "semantics": "canopy_greenness_and_moisture_index", **_NO_PHENOLOGY_CONTEXT}


def _recommendations_ar(indices: dict, health: dict, crop: str) -> list[str]:
    """فرضيّات واقتراحات فحص (V4) — لا توصيات تنفيذيّة.

    صدق حدود المحرّكات: Vegetation يُنتج **فرضيّات/اقتراحات فحص** مبنيّة على مؤشّرات
    تقديريّة، لا أوامر تنفيذيّة («اروِ 30مم»/«رشّ X») — تلك لخدمة القرار (Decision).
    كانت سابقاً تقول «يُنصح بالري الفوري» مبنيّةً على CWSI **تقديريّ** ⇒ خطر مضاعف.
    نُبقي الكلمات المفتاحيّة (ريّ/آفة/مرض) كي لا نكسر مستهلكاً، لكن بصيغة فرضيّة.
    """
    recs = []
    ndvi = indices["ndvi"]
    # غياب water_stress (لا NDMI/MSI مرصود) لا يُختلَق له رقم ولا رسالة.
    _ws = indices.get("water_stress")
    cwsi = float(_ws) if _ws is not None else None
    # قرار المالك (2026-12-05، #1755): NDWI هنا صيغة McFeeters (Green/NIR) = **مياه سطحيّة**
    # لا محتوى ماء النبات؛ غطاءٌ كثيف سليم يعطي NDWI < -0.1 عادةً، فقاعدة «جفاف محتمل»
    # عليه كانت تُطلَق على حقولٍ سليمة ⇒ أُزيلت. إجهاد ماء النبات يأتي من water_stress
    # (NDMI/MSI المرصود) أعلاه؛ أيّ عتبة NDMI إضافيّة تحتاج اعتماد مهندس زراعيّ.
    # وفرع RECl أُزيل: لا يُغذّى أبداً (لا يُطلَب من raster، والسجلّ يَسِمه not_implemented)،
    # وعتبته 1.5 كُتبت لمقياس RECl لا لـRECI.
    if cwsi is None:
        pass
    elif cwsi > 0.6:
        recs.append(
            f"⚠️ فرضيّة: إجهاد مائي حاد محتمل (water-stress≈{cwsi:.2f}، مشتقّ من NDMI/MSI المرصود) — "
            "يوصى بالتحقّق الميدانيّ؛ قرار الريّ لخدمة القرار."
        )
    elif cwsi > 0.35:
        recs.append(
            f"💧 فرضيّة: إجهاد مائي متوسّط محتمل (water-stress≈{cwsi:.2f}، مشتقّ من NDMI/MSI المرصود) — راقب؛ القرار التنفيذي لخدمة القرار."
        )
    if ndvi < 0.40:
        recs.append(f"📉 فرضيّة: انخفاض NDVI ({ndvi}) — احتمال آفة أو مرض؛ يوصى بالفحص الميدانيّ.")
    if not recs:
        recs.append("✅ لا إشارات إجهاد واضحة في التقديرات الحاليّة — يوصى بالمتابعة الاعتياديّة.")
    return recs


_nc = None

# هويّةُ المشهد المرصود وحدها — مستقلّةٌ عن الموسم وعن تشغيل المعالجة.
_SATELLITE_EVENT_PROVENANCE_FIELDS = (
    "scene_id",
    "acquisition_datetime",
    "algorithm_version",
    "qa_mask_version",
    "asset_ref",
)


def _satellite_event_id(
    field_id: str, tenant_id: str, acquisition_date: str | None, index_contract: dict
) -> str:
    """هويّة حتميّة لحدث «صورة جديدة» مشتقّة من المنتج المقبول وحده.

    تُبنى من المستأجر والحقل وتاريخ الالتقاط ومنتجات المؤشّرات الموثوقة (القيمة + هويّة المشهد
    والخوارزميّة + data_available_at) — لا من وقت الطلب ولا من الموسم المطلوب. فإعادة
    قراءة التحليل نفسه تُنتج الهويّة نفسها: ``Nats-Msg-Id`` يُسقِط التكرار داخل نافذة JetStream،
    و``event_id`` يجعل إيصالات notification-agent تتعرّف عليه بعدها (``_delivery_key``).

    حقولُ provenance مُدرَجةٌ بالاسم لا كاملةً: ``canonical_observation_ref`` يشتقّه
    indicators-service من season_id (``observation_runtime.py``)، والموسم الافتراضيّ
    ``unscoped-<date_to>``؛ فإدخالُه يمنح المشهدَ نفسه هويّةً جديدة كلّ يوم وكلّ موسم.
    """
    authoritative = {}
    for k, v in index_contract.items():
        if v.get("source") != "raster-service" or v.get("estimated") is not False:
            continue
        provenance = v.get("provenance") or {}
        authoritative[k] = {
            "value": v.get("value"),
            "data_available_at": v.get("data_available_at"),
            **{f: provenance.get(f) for f in _SATELLITE_EVENT_PROVENANCE_FIELDS},
        }
    digest = canonical_hash(
        {
            "event": "vegetation.satellite.computed.v1",
            "tenant_id": tenant_id,
            "field_id": field_id,
            "acquisition_date": acquisition_date,
            "products": authoritative,
        }
    )
    return f"vegetation-satellite:{digest}"


async def _publish_analysis(
    field_id: str,
    tenant_id: str,
    indices: dict,
    source: str,
    *,
    event_id: str,
    acquisition_date: str | None = None,
    scene_id: str | None = None,
) -> dict:
    """ينشر حدث المنتج المقبول ويُعيد نتيجة النشر صراحةً — لا يبتلع الفشل كأنّه تسليم.

    نشرٌ مباشر بلا outbox: فشلُ الوسيط لا يُعاد تلقائيّاً، لكنّه يُعلَن في الردّ والمقياس.
    """
    global _nc
    subject = f"sahool.tenant.{tenant_id}.satellite.{field_id}.computed"
    try:
        if _nc is None:
            import nats

            # صندوقُ الردّ بهويّة الخدمة في nats/nats.conf: `_INBOX.>` محجوبٌ عنها، فبدونه
            # لا يصل PubAck ويفشل كلُّ نشرٍ بمهلة.
            _nc = await nats.connect(
                NATS_URL, inbox_prefix="_INBOX_sahool-vegetation-analysis", error_cb=_nats_error
            )
        payload = json.dumps(
            {
                "field_id": field_id,
                "tenant_id": tenant_id,
                "source": source,
                "timestamp": datetime.now(UTC).isoformat(),
                "event_type": "satellite",
                "event_id": event_id,
                "acquisition_date": acquisition_date,
                "scene_id": scene_id,
                # عنوان عرضيّ فقط — يبقى على اسم السجلّ التركيبيّ (لا حِمل قراءة
                # قاعدة إضافيّ على مسار النشر؛ غير حسّاس وموثَّق).
                "title": f"🛰️ صورة جديدة — {field_id}",
                "message": f"NDVI={indices.get('ndvi')} | EVI={indices.get('evi')}",
                **indices,
            },
            ensure_ascii=False,
        ).encode()
        js = _nc.jetstream()
        ack = await js.publish(subject, payload, headers={"Nats-Msg-Id": event_id})
    except Exception as e:  # noqa: BLE001 - التحليل لا يُكسَر، لكنّ الفشل يُعلَن لا يُبتلَع
        logger.warning("NATS publish failed: %s", _kind(e))
        SATELLITE_EVENT_PUBLISH.labels(status="failed").inc()
        return {
            "published": False,
            "event_id": event_id,
            "reason": f"unreachable:{type(e).__name__}",
        }
    duplicate = bool(getattr(ack, "duplicate", False))
    SATELLITE_EVENT_PUBLISH.labels(status="duplicate" if duplicate else "published").inc()
    logger.info(f"NATS published: {subject}")
    return {"published": True, "event_id": event_id, "duplicate": duplicate}


def _canonical_number(value) -> float | None:
    """رقمٌ من عقد ``CanonicalObservationV1`` كما يعبر الشبكة — أو ``None``.

    حقولُ العقد ``Decimal`` (``shared/contracts/remote_sensing/observation_v1.py``)، وPydantic
    يُسلسِلها في JSON **نصّاً** (``"0.1243"``). المقيس حيّاً (2026-09-29): المُحوِّلُ كان يمرّر
    النصَّ كما هو، و``run_analysis`` يقبل ``int``/``float`` وحدهما، فيُسقِط NDVI الحقيقيّ ويُجيب
    424 «validated real NDVI is required from raster-service» — والرصدُ موجود. و``baseline_engine
    ._value`` في هذه الخدمة نفسِها يقرأ الحقلَ نفسَه نصّاً منذ البداية. ``bool`` ليس رقماً،
    وغيرُ المتناهي ليس قياساً.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value) if isinstance(value, (int, float, str)) else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


async def _canonical_observation_bundle_from_indicators(
    field_id: str, tenant_id: str, season_id: str, raster_indices: list[str]
) -> dict | None:
    """Read canonical observations from indicators-service and adapt locally.

    The adapter exists only during cutover so downstream vegetation logic remains
    behavior-compatible while the legal source moves from raster bundles to
    CanonicalObservationV1. It never accesses the indicators database directly.
    Contract decimals arrive as JSON strings and are read as numbers here
    (``_canonical_number``) — the raster bundle this replaces carries floats.
    """
    if not VEGETATION_PREFER_CANONICAL_OBSERVATIONS:
        return None
    try:
        _check_headers(RASTER_SERVICE_TOKEN, str(tenant_id))
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.get(
                f"{INDICATORS_SERVICE_URL}/v1/fields/{field_id}/observations",
                params={"season_id": season_id, "indicators": ",".join(raster_indices)},
                # OI-01: indicators-service binds the tenant only to a verified caller.
                headers={"X-Tenant-Id": str(tenant_id), "X-Agent-Token": RASTER_SERVICE_TOKEN},
            )
        if response.status_code != 200:
            return None
        payload = response.json()
        canonical = payload.get("observations") or []
        observations: dict[str, dict] = {}
        dates: set[str] = set()
        for item in canonical:
            validated = CanonicalObservationV1.model_validate_json(json.dumps(item))
            if (
                str(validated.tenant_id) != str(tenant_id)
                or validated.field_id != field_id
                or validated.season_id != season_id
            ):
                return None
            item = validated.model_dump(mode="json")
            indicator = (item.get("indicator") or {}).get("code")
            if not indicator:
                continue
            acquired_at = item.get("acquired_at")
            if acquired_at:
                dates.add(str(acquired_at))
            quality = item.get("observation_quality") or {}
            summary = item.get("summary") or {}
            lineage = item.get("lineage") or {}
            raster_provenance = lineage.get("raster_provenance") or {}
            observations[str(indicator)] = {
                "real_data": True,
                "date": acquired_at,
                "stats": {
                    "mean": _canonical_number(summary.get("mean")),
                    "median": _canonical_number(summary.get("median")),
                    "p10": _canonical_number(summary.get("p10")),
                    "p90": _canonical_number(summary.get("p90")),
                    "std": _canonical_number(summary.get("stddev")),
                },
                "valid_pixel_ratio": _canonical_number(quality.get("valid_pixel_ratio")),
                "coverage_ratio": _canonical_number(quality.get("field_coverage_ratio")),
                "cloud_cover": _canonical_number(quality.get("field_cloud_ratio")),
                "confidence": _canonical_number(quality.get("score")),
                "index_quality_flags": quality.get("reason_codes") or [],
                "indicator_product": {
                    "source": raster_provenance.get("source"),
                    "quality_score": _canonical_number(quality.get("score")),
                    "valid_pixel_ratio": _canonical_number(quality.get("valid_pixel_ratio")),
                    "data_available_at": raster_provenance.get("data_available_at"),
                    "provenance": {
                        "asset_ref": item.get("asset_ref"),
                        "processing_run_ref": lineage.get("processing_run_ref"),
                        "algorithm_version": raster_provenance.get("algorithm_version"),
                        "scene_id": raster_provenance.get("scene_id"),
                        "qa_mask_version": raster_provenance.get("qa_mask_version"),
                        "acquisition_datetime": acquired_at,
                        "canonical_observation_ref": item.get("observation_ref"),
                    },
                },
            }
        if not observations:
            return None
        return {
            "field_id": field_id,
            "observations": observations,
            "acquisition_dates": sorted(dates),
            "bundle_consistency": len(dates) <= 1,
            "mixed_scene": len(dates) > 1,
            "real_data": True,
            "canonical": True,
            "source": "indicators-service",
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("canonical observation unavailable field=%s: %s", field_id, _kind(exc))
        return None


async def _real_observation_bundle_from_raster(
    field_id: str, tenant_id: str, raster_indices: list[str]
) -> dict | None:
    """Read one validated, tenant-scoped observation bundle from raster-service."""
    if not VEGETATION_PREFER_RASTER or not RASTER_SERVICE_TOKEN:
        return None
    try:
        _check_headers(RASTER_SERVICE_TOKEN, str(tenant_id))
        async with httpx.AsyncClient(timeout=12) as c:
            r = await c.get(
                f"{RASTER_SERVICE_URL}/v1/fields/{field_id}/indicator-observation-bundle",
                params={"indices": ",".join(raster_indices), "date": "latest", "grid": 16},
                headers={
                    "X-Tenant-Id": str(tenant_id),
                    "X-Agent-Token": RASTER_SERVICE_TOKEN,
                },
            )
        if r.status_code != 200:
            return None
        data = r.json()
        if (
            not data.get("real_data")
            or data.get("mixed_scene")
            or not data.get("bundle_consistency")
        ):
            return None
        return data
    except Exception as exc:  # noqa: BLE001 - fail closed to unavailable observation
        logger.debug("raster observation bundle unavailable field=%s: %s", field_id, _kind(exc))
        return None


async def _push_vegetation_evidence(snapshot: dict, tenant_id: str) -> dict:
    """Push one immutable snapshot to decision-service /v1/evidence/vegetation-snapshots.

    The snapshot_hash IS the idempotency key (content-addressed on the decision side:
    a replay returns the canonical existing snapshot). Fail-soft by design — an
    unreachable/mirror-mode (503) decision-service must never break the analysis —
    but the outcome is always reported, never silent.
    """
    from shared.security.decision_service_auth import (
        DecisionServiceAuthUnavailable,
        decision_service_auth_headers,
    )

    tenant = str(tenant_id or "").strip()
    try:
        UUID(tenant)
    except (ValueError, TypeError):
        # the decision evidence store is tenant-uuid scoped; enumeration/dev tenants
        # ("default", ...) are honestly skipped rather than coerced.
        return {"pushed": False, "reason": "tenant_not_uuid"}
    acq = snapshot.get("acquisition_date")
    body = {
        "field_id": snapshot["field_id"],
        "season_id": snapshot.get("season_id"),
        "contract_version": snapshot.get("contract_version", "vegetation-snapshot.v2"),
        "snapshot_hash": snapshot["snapshot_hash"],
        "acquisition_at": f"{acq}T00:00:00Z" if acq and "T" not in str(acq) else acq,
        "data_available_at": snapshot["data_available_at"],
        "quality_gate": snapshot["quality_gate"],
        "feature_manifest": snapshot.get("feature_manifest", {}),
        "payload": {"indices": snapshot["indices"], "source": snapshot["source"]},
    }
    try:
        headers = {**decision_service_auth_headers(), "X-Tenant-Id": tenant}
    except DecisionServiceAuthUnavailable as exc:
        return {"pushed": False, "reason": str(exc)}
    try:
        _check_headers(*headers.values())
        async with httpx.AsyncClient(timeout=10, trust_env=False) as c:
            r = await c.post(
                f"{DECISION_SERVICE_URL}/v1/evidence/vegetation-snapshots",
                json=body,
                headers=headers,
            )
        if r.status_code == 200:
            data = r.json()
            return {
                "pushed": True,
                "snapshot_id": data.get("snapshot_id"),
                "created": data.get("created"),
            }
        return {"pushed": False, "reason": f"http_{r.status_code}"}
    except Exception as exc:  # noqa: BLE001 - fail-soft: الدليل يُدفَع لاحقاً، التحليل لا يُكسَر
        logger.warning(
            "vegetation evidence push failed for %s: %s", snapshot["field_id"], _kind(exc)
        )
        return {"pushed": False, "reason": f"unreachable:{type(exc).__name__}"}


def _effective_resolution_m(sampling: dict | None) -> float | None:
    """Coarser of the output grid and the native bands; None when the grid is unknown."""
    if not isinstance(sampling, dict):
        return None
    output = sampling.get("output_pixel_size_m") or []
    native = (sampling.get("native_band_resolution_m") or {}).values()
    try:
        sizes = [float(v) for v in output] + [float(v) for v in native if v is not None]
    except (TypeError, ValueError):
        return None
    if not output or not sizes or not all(math.isfinite(v) and v > 0 for v in sizes):
        return None
    return max(sizes)


_SATELLITE_BY_SOURCE_FORMAT = {
    "sentinel2_l2a": "Sentinel-2 L2A",
    "sentinel2_l1c": "Sentinel-2 L1C",
    "landsat8": "Landsat 8/9",
}
# Product-name prefixes: Sentinel-2 (ESA/CDSE/Earth Search) and Landsat Collection 2 scenes.
_SATELLITE_BY_SCENE_PREFIX = (
    ("S2A_MSIL2A", "Sentinel-2 L2A"),
    ("S2B_MSIL2A", "Sentinel-2 L2A"),
    ("S2C_MSIL2A", "Sentinel-2 L2A"),
    ("S2A_MSIL1C", "Sentinel-2 L1C"),
    ("S2B_MSIL1C", "Sentinel-2 L1C"),
    ("S2C_MSIL1C", "Sentinel-2 L1C"),
    ("LC08", "Landsat 8"),
    ("LC09", "Landsat 9"),
)


def _satellite_label(provenance: dict | None) -> str | None:
    """Mission/product of the NDVI observation from its own provenance, else ``None``.

    The response used to say "Sentinel-2 L2A" for every analysis, including Landsat and
    custom/drone products. Only the observation's recorded source format or scene id may
    name the satellite; anything else stays unknown.
    """
    if not isinstance(provenance, dict):
        return None
    label = _SATELLITE_BY_SOURCE_FORMAT.get(str(provenance.get("source_format") or "").lower())
    if label:
        return label
    scene = str(provenance.get("scene_id") or "").upper()
    return next(
        (name for prefix, name in _SATELLITE_BY_SCENE_PREFIX if scene.startswith(prefix)), None
    )


def _response_resolution_m(index_quality: dict, observed: list[str]) -> float | None:
    """One response-level resolution only when every observed index reported one."""
    sizes = [_effective_resolution_m(index_quality[k].get("spatial_sampling")) for k in observed]
    if not sizes or any(v is None for v in sizes):
        return None
    return max(sizes)


async def run_analysis(
    field_id: str, tenant_id: str, date_from: str, date_to: str, season_id: str | None = None
) -> dict:
    field = await load_field(field_id, tenant_id)
    if not field:
        raise HTTPException(404, f"field_id {field_id!r} غير موجود")
    with ANALYSIS_LATENCY.labels(source="total").time():
        # RIV: Vegetation consumes only validated products from raster-service.
        # No provider access, synthetic bands, or spectral formulas live here.
        source = "raster-service"
        provider_reachable = False
        cloud_pct = None
        indices: dict[str, float] = {}
        index_sources: dict[str, str] = {}
        index_quality: dict[str, dict] = {}
        requested = ["ndvi", "evi", "savi", "ndmi", "msi", "ndwi", "gndvi"]
        raster_names = ["ndvi", "evi", "msavi", "moisture", "msi", "ndwi", "gndvi"]
        _season = season_id or f"unscoped-{date_to}"
        canonical_bundle = await _canonical_observation_bundle_from_indicators(
            field_id, tenant_id, _season, raster_names
        )
        raster_bundle = None
        if canonical_bundle is None or VEGETATION_CANONICAL_SHADOW:
            raster_bundle = await _real_observation_bundle_from_raster(
                field_id, tenant_id, raster_names
            )
        bundle = canonical_bundle or raster_bundle
        if canonical_bundle is not None and raster_bundle is not None:
            _canon_ndvi = (
                ((canonical_bundle.get("observations") or {}).get("ndvi") or {})
                .get("stats", {})
                .get("mean")
            )
            _raster_ndvi = (
                ((raster_bundle.get("observations") or {}).get("ndvi") or {})
                .get("stats", {})
                .get("mean")
            )
            if isinstance(_canon_ndvi, (int, float)) and isinstance(_raster_ndvi, (int, float)):
                _delta = abs(float(_canon_ndvi) - float(_raster_ndvi))
                if _delta > float(os.getenv("VEGETATION_CANONICAL_PARITY_TOLERANCE", "0.0001")):
                    logger.warning(
                        "canonical parity mismatch field=%s ndvi_delta=%s", field_id, _delta
                    )
        if bundle is None:
            raise HTTPException(424, "consistent validated canonical observation is required")
        source = str(bundle.get("source") or source)
        acquisition_dates: list[str] = list(bundle.get("acquisition_dates") or [])
        bundle_observations = bundle.get("observations") or {}
        for public_name, raster_name in zip(requested, raster_names, strict=True):
            raw = bundle_observations.get(raster_name)
            if not raw:
                continue
            product = raw.get("indicator_product") or {}
            mean = (raw.get("stats") or {}).get("mean")
            if not isinstance(mean, (int, float)):
                continue
            indices[public_name] = round(float(mean), 3)
            # The canonical service is the publisher; authority belongs to the
            # pixel producer only when the typed lineage retained its evidence.
            index_sources[public_name] = str(
                product.get("source") or bundle.get("source") or "raster-service"
            )
            valid = product.get("valid_pixel_ratio")
            provenance = product.get("provenance") or {}
            # Per-index sampling from the pixel owner (raster bundle carries it beside the
            # stats); None = not reported (the canonical contract has no such field).
            sampling = raw.get("spatial_sampling") or product.get("spatial_sampling")
            index_quality[public_name] = {
                "quality_score": product.get("quality_score"),
                "valid_pixel_ratio": valid,
                "valid_pixel_pct": round(float(valid) * 100.0, 3) if valid is not None else None,
                "provenance": provenance,
                "data_available_at": product.get("data_available_at") or product.get("created_at"),
                "spatial_sampling": sampling if isinstance(sampling, dict) else None,
            }
        if "ndvi" not in indices:
            raise HTTPException(424, "validated real NDVI is required from raster-service")
        observed_indices = list(indices)
        acq_date = max(acquisition_dates) if acquisition_dates else date_to
        lai = derive_lai_from_ndvi(indices["ndvi"])
        indices["lai"] = lai["value"]
        index_sources["lai"] = "vegetation-model"
        index_quality["lai"] = {
            "quality_score": index_quality.get("ndvi", {}).get("quality_score"),
            "provenance": {"algorithm": lai["algorithm"], "input": "ndvi"},
            "uncertainty": lai["uncertainty"],
        }
        water_stress = _derive_water_stress_from_observed(indices)
        water_stress_inputs = [k for k in WATER_STRESS_INPUTS if k in indices]
        if water_stress is not None:
            indices["water_stress"] = water_stress
            index_sources["water_stress"] = "vegetation-interpretation"
            # Quality comes from the moisture inputs only — never borrowed from NDVI.
            _input_quality = [
                index_quality[k].get("quality_score")
                for k in water_stress_inputs
                if index_quality.get(k, {}).get("quality_score") is not None
            ]
            index_quality["water_stress"] = {
                "quality_score": min(_input_quality) if _input_quality else None,
                "provenance": {
                    "algorithm": "observed-water-stress.v1",
                    "inputs": water_stress_inputs,
                },
            }
        health = _health_classification(indices["ndvi"], indices.get("water_stress"))
        recs = _recommendations_ar(indices, health, field.get("crop") or "wheat")
    # وسم مصدر كلّ مؤشّر بصدق من index_sources: الحقيقيّ (raster) عند توفّره، وإلّا تقدير.
    index_contract = {
        k: {
            "value": v,
            "unit": "dimensionless" if k != "lai" else "m2/m2",
            "source": index_sources.get(k, "estimate"),
            "estimated": index_sources.get(k, "estimate") != "raster-service",
            **(_PUBLISHED_AS.get(k, {}) if k in index_quality else {}),
            **(
                {
                    "quality_score": index_quality[k].get("quality_score"),
                    "valid_pixel_pct": index_quality[k].get("valid_pixel_pct"),
                    "provenance": index_quality[k].get("provenance"),
                    "data_available_at": index_quality[k].get("data_available_at"),
                    **(
                        {"uncertainty": index_quality[k].get("uncertainty")}
                        if index_quality[k].get("uncertainty") is not None
                        else {}
                    ),
                    **(
                        {"spatial_sampling": index_quality[k]["spatial_sampling"]}
                        if "spatial_sampling" in index_quality[k]
                        else {}
                    ),
                }
                if k in index_quality
                else {}
            ),
        }
        for k, v in indices.items()
    }
    gate = quality_gate(index_contract, min_quality=VEGETATION_MIN_QUALITY)
    if "water_stress" not in indices:
        # Explicitly unavailable, not a value: no number, no quality, no inputs. Added
        # after the gate so it is neither an authoritative nor a derived index.
        index_contract["water_stress"] = {
            "value": None,
            "unit": "dimensionless",
            "source": "vegetation-interpretation",
            "estimated": True,
            "available": False,
            "unavailable_reason": "ndmi_msi_not_observed",
            "quality_score": None,
            "provenance": {"algorithm": "observed-water-stress.v1", "inputs": []},
        }
    # OI-02: القبول قبل أيّ أثر نجاح — منتجٌ مرفوض الجودة لا يُعلَن «صورة جديدة» ولا يُعَدّ نجاحاً.
    if not gate["executable"]:
        ANALYSIS_COUNT.labels(source=source, status="quality_rejected").inc()
        if VEGETATION_REAL_ONLY:
            raise HTTPException(
                424, "validated real NDVI is required in production vegetation mode"
            )
        event_publish = {"published": False, "event_id": None, "reason": "not_admitted"}
    else:
        event_publish = await _publish_analysis(
            field_id,
            tenant_id,
            indices,
            source,
            event_id=_satellite_event_id(field_id, tenant_id, acq_date, index_contract),
            acquisition_date=acq_date,
            scene_id=((index_quality.get("ndvi") or {}).get("provenance") or {}).get("scene_id"),
        )
        ANALYSIS_COUNT.labels(source=source, status="success").inc()
    snapshot = build_snapshot(
        field_id=field_id,
        tenant_id=tenant_id,
        season_id=season_id,
        acquisition_date=acq_date,
        indices=index_contract,
        source="raster-service",
        quality=gate,
        data_available_at=(index_quality.get("ndvi") or {}).get("data_available_at"),
    )
    evidence_push = (
        await _push_vegetation_evidence(snapshot, tenant_id)
        if VEGETATION_EVIDENCE_PUSH_ENABLED
        else {"pushed": False, "reason": "disabled"}
    )
    return {
        "field_id": field_id,
        "field_name": field.get("name") or field_id,
        "crop": field.get("crop"),
        "area_ha": field.get("area_ha"),
        "tenant_id": tenant_id,
        # V5: سياق الموسم يُمرَّر ويُصدَّر للنَّسَب (تفسير المؤشّر حسب المرحلة/الموسم
        # يتمّ في المنصّة؛ هنا نحمله كي لا يُفقَد ويربط النتيجة بالموسم الصحيح).
        "season_id": season_id,
        "acquisition_date": acq_date,
        "cloud_coverage_pct": cloud_pct,
        # data_source يعكس مصدر NDVI (الرقم الرئيسيّ): raster الحقيقيّ أو التقدير.
        "data_source": "raster-service",
        # real_data يعكس NDVI تحديداً (بطاقة الصحّة تُبنى عليه): حقيقيّ من raster؟
        "real_data": True,
        "provider_reachable": provider_reachable,
        # نصّ آليّ موحّد اللغة (إنجليزيّ) في الحالتين — لا تتغيّر لغته بتغيّر المصدر
        # (تفادياً لكسر مستهلكين يطابقون النصّ، كما نبّهت مراجعة Copilot).
        "estimate_note": (
            "Validated per-pixel means from raster-service. LAI and water_stress are interpretation products with explicit provenance."
        ),
        "indices": index_contract,
        "quality_gate": gate,
        "vegetation_snapshot": snapshot,
        "evidence_push": evidence_push,
        # EXTRA-6: نتيجة نشر الحدث صريحة (نُشِر/فشل/غير مقبول) بهويّته الحتميّة.
        "event_publish": event_publish,
        "raw_bands": None,
        "health": health,
        "recommendations_ar": recs,
        # V4: هذه فرضيّات/اقتراحات فحص لا أوامر تنفيذيّة — القرارات (ريّ/رشّ/تسميد)
        # لخدمة القرار. مبنيّة على مؤشّرات تقديريّة ما لم يُوسَم مصدرها raster-service.
        "advisory_role": "hypothesis",
        "advisory_note_ar": (
            "فرضيّات واقتراحات فحص مبنيّة على مؤشّرات تقديريّة؛ القرارات التنفيذيّة لخدمة القرار."
        ),
        "analyzed_at": datetime.now(UTC).isoformat(),
        "satellite": _satellite_label((index_quality.get("ndvi") or {}).get("provenance")),
        # Coarsest effective resolution of the observed indices — null when any of them
        # did not report its sampling (a fixed 10 m mislabelled 20 m NDMI/MSI products).
        "resolution_m": _response_resolution_m(index_quality, observed_indices),
        "resolution_basis": "coarsest_effective_index_resolution",
    }


# عقد 424 التشخيصيّ: يبقى المنتج غير متوفّر (fail-closed) لكن **السبب مُصنَّف** كي تفهم
# الواجهة/المشغّل الحالة (لا اختلاق، لا تحويل 424→200). (رسالة، إجراء، قابل لإعادة المحاولة؟)
NDVI_UNAVAILABLE: dict[str, tuple[str, str, bool]] = {
    "NO_PROCESSED_IMAGERY": (
        "No validated NDVI imagery has been processed for this field yet.",
        "RUN_IMAGERY_BACKFILL",
        False,
    ),
    "NO_VALIDATED_NDVI_ASSET": (
        "No validated NDVI observation is available in the recent window for this field.",
        "RUN_IMAGERY_BACKFILL",
        False,
    ),
    "RASTER_DEPENDENCY_UNAVAILABLE": (
        "The imagery-processing service is temporarily unavailable.",
        "RETRY_LATER",
        True,
    ),
    "RASTER_AUTH_FAILURE": (
        "Imagery authorization failed for this tenant/field.",
        "REAUTH_OR_CONTACT_SUPPORT",
        False,
    ),
    "RASTER_RESPONSE_INVALID": (
        "The imagery service returned an unexpected response.",
        "CONTACT_SUPPORT",
        False,
    ),
}


def _ndvi_unavailable_detail(field_id: str, code: str) -> dict:
    """Structured 424 detail for a classified NDVI-unavailability reason (HTTP stays 424)."""
    message, action, retryable = NDVI_UNAVAILABLE.get(
        code, NDVI_UNAVAILABLE["RASTER_DEPENDENCY_UNAVAILABLE"]
    )
    return {
        "code": code,
        "message": message,
        "field_id": field_id,
        "action": action,
        "retryable": retryable,
    }


_batch_client: ContextVar[tuple[str, httpx.AsyncClient] | None] = ContextVar(
    "vegetation_raster_batch_client", default=None
)


@asynccontextmanager
async def raster_batch(tenant_id: str):
    """Reuse connections only inside one authenticated all_fields request."""
    async with httpx.AsyncClient(timeout=15) as client:
        token = _batch_client.set((tenant_id, client))
        try:
            yield
        finally:
            _batch_client.reset(token)


def _validated_ndvi_point(point: dict, now: datetime) -> tuple[datetime, float] | None:
    """Validate measurements once per series, using the raster owner's units and UTC clock."""
    # An older provider can ignore validated_ndvi=true, so each point must prove itself.
    if (
        point.get("quality_gate_passed") is not True
        or point.get("degraded", False) is not False
        or point.get("estimated", False) is not False
    ):
        return None
    value = point.get("mean")
    if type(value) not in (int, float) or not -1 <= value <= 1:
        return None
    for key, maximum in (("coverage_ratio", 1), ("quality_score", 100), ("cloud_pct", 100)):
        number = point.get(key)
        if number is not None and (
            type(number) not in (int, float)
            or not 0 <= number <= maximum
            or (key == "coverage_ratio" and number == 0)
        ):
            return None
    observed_at = point.get("datetime") or point.get("date")
    scene_id = point.get("scene_id") or point.get("asset_id")
    if (
        not isinstance(scene_id, str)
        or not scene_id.strip()
        or not isinstance(observed_at, str)
        or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
            r"(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)?)?",
            observed_at,
        )
    ):
        return None
    try:
        captured = datetime.fromisoformat(observed_at)
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=UTC)  # raster dates/naive captures are UTC
        captured = captured.astimezone(UTC)
        if captured > now:
            return None
    except (ValueError, OverflowError):
        return None
    # المالكُ يُصدِر النسبةَ (0..1)؛ ولا تقوم مئويّةٌ معروضة مقام النسبة المقيسة.
    valid_pixel_pct = point.get("valid_pixel_pct")
    ratio = point.get("valid_pixel_ratio")
    # Bound before float conversion: an arbitrarily large JSON integer can overflow.
    # Zero valid pixels cannot support a mean, even though a mean of zero is a valid measurement.
    if type(ratio) not in (int, float) or not 0 < ratio <= 1:
        return None
    pct = ratio * 100.0
    if valid_pixel_pct is not None:
        if (
            type(valid_pixel_pct) not in (int, float)
            or not 0 < valid_pixel_pct <= 100
            or not math.isclose(valid_pixel_pct, pct, abs_tol=0.0005)
        ):
            return None
        pct = min(valid_pixel_pct, pct)  # Keep precision at decision thresholds.
    return captured, pct


# A row says whose it is and holds a point or null; a row that says more may be a failed read.
_BATCH_ROW = {"field_id", "tenant_id", "index", "point"}
_UNREADABLE = "raster_image_unreadable"


def _batch_observations(data: dict, tenant: str, requested: list[str]) -> dict:
    """Validate all identities and points before any part of the batch is returned."""
    invalid = HTTPException(502, "invalid_raster_batch")

    def trusted(row):
        return (
            isinstance(row, dict)
            and row.get("tenant_id", tenant) == tenant
            and row.get("index", "ndvi") == "ndvi"
            and row.get("degraded", False) is False
            and row.get("synthetic", False) is False
            and row.get("estimated", False) is False
            and row.get("available", True) is True
            and row.get("quality_gate_passed", True) is True
            and row.get("real_data", True) is True
        )

    if (
        not trusted(data)
        or set(data) != {"tenant_id", "index", "observations"}
        or data["tenant_id"] != tenant
        or data["index"] != "ndvi"
    ):
        raise invalid
    rows = data.get("observations")
    if not isinstance(rows, list) or len(rows) != len(requested):
        raise invalid
    pending = set(requested)
    now = datetime.now(UTC)
    cutoff = now.date() - timedelta(days=45)
    observations = {}
    for row in rows:
        if not trusted(row) or "point" not in row:
            raise invalid
        extra = {k: row[k] for k in row if k not in _BATCH_ROW}
        # The one thing a row without a point may add: this field's newest image is unreadable.
        if extra and (row["point"] is not None or extra != {"reason": _UNREADABLE}):
            raise invalid
        fid = row.get("field_id")
        if not isinstance(fid, str) or fid not in pending:
            raise invalid
        pending.remove(fid)
        point = row["point"]
        if point is None:
            if extra:
                logger.warning("current NDVI of %s: its newest image cannot be read", fid)
            observations[fid] = None
            continue
        if (
            not trusted(point)
            or point.get("field_id", fid) != fid
            or point.get("quality_gate_passed") is not True
            or point.get("real_data") is not True
            or point.get("valid_pixel_ratio") is None
            or not point.get("scene_id")
            or not isinstance(point.get("datetime"), str)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", point["datetime"])
        ):
            raise invalid
        checked = _validated_ndvi_point(point, now)
        if checked is None or checked[0].date() < cutoff:
            raise invalid
        observations[fid] = {
            "value": float(point["mean"]),
            "observed_at": point["datetime"],
            "scene_id": point["scene_id"],
        }
    return observations


async def current_ndvi_batch(field_ids: list[str], tenant: str) -> list[dict | None]:
    """Issue a bounded read per 100 distinct fields; never retry as a per-field fanout."""
    if not field_ids:
        return []
    if not tenant or not RASTER_SERVICE_TOKEN.strip():
        raise HTTPException(503, "raster_batch_not_configured")
    if any(
        not isinstance(fid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", fid)
        for fid in field_ids
    ):
        raise HTTPException(502, "invalid_catalog_field")
    unique = list(dict.fromkeys(field_ids))
    headers = {"X-Agent-Token": RASTER_SERVICE_TOKEN, "X-Tenant-Id": tenant}
    observations = {}
    try:
        _check_headers(*headers.values())
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            for start in range(0, len(unique), 100):
                requested = unique[start : start + 100]
                response = await client.post(
                    f"{RASTER_SERVICE_URL}/internal/v1/ndvi/current-batch",
                    headers=headers,
                    json={"field_ids": requested},
                )
                if response.status_code != 200:
                    raise httpx.HTTPStatusError("", request=response.request, response=response)
                observations.update(_batch_observations(response.json(), tenant, requested))
    except httpx.HTTPError as exc:
        logger.warning("raster batch tenant=%s: %s", tenant, _kind(exc))
        error = HTTPException(503, "raster_batch_unavailable")
    except (HTTPException, ValueError, RecursionError) as exc:
        logger.warning("raster batch tenant=%s: %s", tenant, _kind(exc))
        error = HTTPException(502, "invalid_raster_batch")
    else:
        return [observations[fid] for fid in field_ids]
    raise error from None


async def _real_timeseries_from_raster(
    field_id: str,
    index: str,
    days: int | None,
    tenant_id: str | None = None,
    latest: int | None = None,
) -> tuple[dict | None, str]:
    """Read the authoritative per-field series from raster-service; never invent points.

    PERF-02: the window (``since``) and, for a current-value read, ``latest`` are sent to the
    owner, so it reads only the scenes this caller uses instead of the field's whole archive.

    Returns ``(data, code)``: ``data`` is the timeseries (or None), ``code`` is ``"OK"`` or a
    diagnostic reason (RASTER_AUTH_FAILURE / RASTER_DEPENDENCY_UNAVAILABLE /
    RASTER_RESPONSE_INVALID / NO_PROCESSED_IMAGERY). raster ``/timeseries`` authorizes by field
    ownership (``X-Tenant-Id``); a call without the authenticated tenant is rejected (403) ⇒ a
    spurious 424 even when NDVI exists — so we forward the caller's verified JWT tenant plus the
    service token for defence-in-depth.
    """
    today = datetime.now(UTC).date()
    cutoff = today - timedelta(days=days) if days is not None else None
    params: dict[str, str | int] = {"index": index}
    if index == "ndvi":
        params["validated_ndvi"] = "true"
    if cutoff is not None:
        params["since"] = cutoff.isoformat()
    else:
        # Keep the archive read bounded by result count and prevent a future
        # acquisition day from displacing the latest historical observation.
        if latest != 1:
            raise ValueError("archive lookup requires latest=1")
        params["before"] = (today + timedelta(days=1)).isoformat()
    if latest:
        params["latest"] = latest
    try:
        headers: dict[str, str] = {}
        if tenant_id:
            headers["X-Tenant-Id"] = str(tenant_id)
        if RASTER_SERVICE_TOKEN:
            headers["X-Agent-Token"] = RASTER_SERVICE_TOKEN
        _check_headers(*headers.values())
        batch = _batch_client.get()
        connection = (
            nullcontext(batch[1])
            if batch is not None and tenant_id and batch[0] == tenant_id
            else httpx.AsyncClient(timeout=15)
        )
        async with connection as c:
            r = await c.get(
                f"{RASTER_SERVICE_URL}/v1/fields/{field_id}/timeseries",
                params=params,
                headers=headers or None,
            )
    except Exception as exc:  # noqa: BLE001 — transient transport failure
        logger.warning("real vegetation timeseries unavailable for %s: %s", field_id, _kind(exc))
        return None, "RASTER_DEPENDENCY_UNAVAILABLE"
    if r.status_code in (401, 403):
        return None, "RASTER_AUTH_FAILURE"
    if r.status_code != 200:
        if _UNREADABLE in r.text:
            logger.warning("NDVI of %s: its newest image cannot be read", field_id)
        return None, "RASTER_DEPENDENCY_UNAVAILABLE"
    try:
        data = r.json()
    except Exception:  # noqa: BLE001 — malformed body from the raster dependency
        return None, "RASTER_RESPONSE_INVALID"
    if not isinstance(data, dict):
        return None, "RASTER_RESPONSE_INVALID"
    # Bind usable observations to the requested identity, not just archive reads.
    # Older unavailable responses may omit IDs; preserve their diagnostic codes.
    requires_identity = cutoff is None or data.get("available") is True
    flags = ("real_data", "available", "imagery_outside_window", "synthetic")
    if (
        (requires_identity and ("field_id" not in data or "index" not in data))
        or data.get("field_id", field_id) != field_id
        or data.get("index", index) != index
        or (tenant_id and data.get("tenant_id", tenant_id) != tenant_id)
        or any(not isinstance(data.get(key, False), bool) for key in flags)
        or data.get("synthetic")
        or data.get("degraded", False) is not False
        or (index == "ndvi" and data.get("estimated", False) is not False)
        or data.get("quality_gate_passed", True) is not True
    ):
        return None, "RASTER_RESPONSE_INVALID"
    if data.get("imagery_outside_window"):
        # Scenes exist but none inside the window: the same answer the local filter gave.
        if data.get("points"):
            return None, "RASTER_RESPONSE_INVALID"
        return {
            "field_id": field_id,
            "index": index,
            "available": True,
            "real_data": True,
            "points": [],
        }, "OK"
    if not data.get("available") or not data.get("real_data"):
        if index == "ndvi" and data.get("reason") == "NO_VALIDATED_NDVI_ASSET":
            return None, "NO_VALIDATED_NDVI_ASSET"
        return None, "NO_PROCESSED_IMAGERY"
    points = data.get("points")
    if not isinstance(points, list) or any(not isinstance(p, dict) for p in points):
        return None, "RASTER_RESPONSE_INVALID"
    selected = []
    now = datetime.now(UTC)
    # Points inherit the trusted envelope, never contradict it.
    for point in points:
        if (
            point.get("field_id", field_id) != field_id
            or point.get("index", index) != index
            or (tenant_id and point.get("tenant_id", tenant_id) != tenant_id)
            or point.get("real_data", True) is not True
            or point.get("available", True) is not True
            or point.get("synthetic", False) is not False
        ):
            return None, "RASTER_RESPONSE_INVALID"
        if index == "ndvi":
            checked = _validated_ndvi_point(point, now)
            if checked is None:
                return None, "RASTER_RESPONSE_INVALID"
            if cutoff is not None and checked[0].date() < cutoff:
                continue
        elif cutoff is not None and str(point.get("datetime", ""))[:10] < cutoff.isoformat():
            continue
        selected.append(point)
    if not selected or len(selected) != len(points):
        # A trend computed on excluded captures is not a trend for the requested window.
        data = {**data, "monthly_composite": [], "trend": None, "anomalies": []}
    return {**data, "points": selected}, "OK"


async def _current_ndvi_from_raster(
    field_id: str, tenant_id: str | None = None, days: int | None = 45
) -> tuple[dict | None, str]:
    """أحدث مشاهدة NDVI موثّقة من raster-service — ``(observation | None, code)``.

    لا تُبنى أيّ قيمة تركيبيّة عند غياب بيانات raster (المولِّد التركيبيّ محذوف). ``tenant_id``
    (مستأجِر JWT الموثّق) يُمرَّر لتفويض ملكيّة الحقل. ``code`` يُصنّف سبب غياب المنتج:
    NO_PROCESSED_IMAGERY (لا صور) · NO_VALIDATED_NDVI_ASSET (صور بلا مشاهدة صالحة حديثة) ·
    RASTER_* (فشل تبعيّة/تفويض/ردّ) — يُغذّي عقد 424 التشخيصيّ.
    """
    data, code = await _real_timeseries_from_raster(
        field_id, "ndvi", days, tenant_id=tenant_id, latest=1
    )
    if data is None:
        return None, code
    points = [p for p in (data.get("points") or []) if isinstance(p, dict)]
    if not points:
        # المنتج متوفّر عموماً (available) لكن لا مشاهدة صالحة في النافذة الحديثة.
        return None, "NO_VALIDATED_NDVI_ASSET"
    # Do not sort ISO strings with mixed offsets; a larger local day can be older.
    now = datetime.now(UTC)
    candidates = []
    for item in points:
        checked = _validated_ndvi_point(item, now)
        if checked is None:
            return None, "RASTER_RESPONSE_INVALID"
        candidates.append((checked[0], checked[1], item))
    _, valid_pixel_pct, point = max(candidates, key=lambda row: row[0])
    observed_at = point.get("datetime") or point.get("date")
    scene_id = point.get("scene_id") or point.get("asset_id")
    value = float(point["mean"])
    return {
        "value": value,
        "observed_at": observed_at,
        "scene_id": scene_id,
        "data_available_at": point.get("data_available_at") or data.get("generated_at"),
        "quality_score": point.get("quality_score"),
        "valid_pixel_pct": valid_pixel_pct,
        "algorithm_version": point.get("algorithm_version") or data.get("algorithm_version"),
        "qa_mask_version": point.get("qa_mask_version") or data.get("qa_mask_version"),
        "source": "raster-service",
        "real_data": True,
    }, "OK"


def _current_ndvi_payload(field_id: str, field: dict, analysis: dict) -> dict:
    """يشكّل ردّ NDVI الحالي من ناتج التحليل — دالّة نقيّة (لا قاعدة/شبكة).

    الواجهة (useCurrentNDVI) تتوقّع `ndvi.current` + تصنيف صحّي. نستخرجهما من
    مؤشّرات التحليل (indices[*].value) دون تكرار منطق الحساب. real_data يُمرَّر
    كما هو من التحليل (دائماً False في هذه الخدمة — تقدير لا بكسلات حقيقيّة).
    """
    indices = analysis.get("indices", {})
    ndvi_val = indices.get("ndvi", {}).get("value")
    return {
        "field_id": field_id,
        "field_name": field.get("name"),
        "crop": field.get("crop"),
        "ndvi": {"current": ndvi_val},
        "classification": analysis.get("health", {}),
        "acquisition_date": analysis.get("acquisition_date"),
        "data_source": analysis.get("data_source"),
        "real_data": analysis.get("real_data", False),
        "provider_reachable": analysis.get("provider_reachable", False),
    }
