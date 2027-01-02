"""cdse_client.py — تكامل Copernicus Data Space Ecosystem (CDSE) عبر Sentinel Hub Process API.

يسترجع العميل بيانات Sentinel-2 L2A من CDSE عبر OAuth. تُحسب معظم المؤشرات عند المزوّد.
تُحسب مؤشرات النطاقات المختلطة محلياً بعد تجميع الانعكاسات على شبكة تناسب نطاق العشرين متراً.

**التدرّج (fallback):** المنسّق (``api/imagery_automation.py``) يجرّب CDSE أوّلاً ثمّ يسقط تلقائيّاً
إلى Element84 Earth Search عند تعذّر CDSE (غير مُهيّأ / انقطاع / فشل). فلا توقّف ولا تلفيق.

صدق وأمان:
  - بلا ``CDSE_CLIENT_ID``/``CDSE_CLIENT_SECRET`` (أو ``CDSE_ENABLED=false``) ⇒ ``is_configured()=False``
    ⇒ يسقط المنسّق إلى Element84 (السلوك القائم تماماً — لا كسر).
  - الأسرار تُقرأ من **البيئة فقط** (``CDSE_CLIENT_SECRET``) ولا تُكتب في أيّ ملفّ متتبَّع.
  - دوالّ بناء evalscript/الأبعاد/الفحص **نقيّة** (قابلة للاختبار بلا شبكة).

المرجع: Sentinel Hub Process API على CDSE — https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Process.html
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from email.utils import parsedate_to_datetime

from cdse_native_product import MAX_RESPONSE_BYTES, NativeProduct, index_value_function

logger = logging.getLogger("sahool.cdse")


class CdseCatalogError(RuntimeError):
    """A failed catalogue lookup, distinct from a successful empty scene list."""

    def __init__(
        self,
        reason: str,
        upstream_status: int | None = None,
        *,
        retry_after_seconds: float | None = None,
    ):
        self.reason = reason
        self.upstream_status = upstream_status
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"CDSE catalogue unavailable: {reason}")


def _catalog_page(data: object) -> tuple[list[dict], str | int | None]:
    """Reject missing/malformed collections rather than inventing zero scenes."""
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        raise CdseCatalogError("invalid_response")
    features = data["features"]
    if data.get("type", "FeatureCollection") != "FeatureCollection":
        raise CdseCatalogError("invalid_response")
    for feature in features:
        if (
            not isinstance(feature, dict)
            or not isinstance(feature.get("id"), str)
            or not feature["id"]
            or feature["id"] != feature["id"].strip()
            or feature.get("type", "Feature") != "Feature"
            or feature.get("collection", _COLLECTION) != _COLLECTION
            or not isinstance(feature.get("properties", {}), (dict, type(None)))
        ):
            raise CdseCatalogError("invalid_response")
    context = data.get("context", {})
    if context is None:
        context = {}
    if not isinstance(context, dict):
        raise CdseCatalogError("invalid_response")
    for obj, key in ((data, "numberReturned"), (context, "returned")):
        if key in obj and (type(obj[key]) is not int or obj[key] != len(features)):
            raise CdseCatalogError("invalid_response")
    token = context.get("next")
    if token is not None and (isinstance(token, bool) or not isinstance(token, (str, int))):
        raise CdseCatalogError("invalid_response")
    if isinstance(token, str) and not token.strip():
        raise CdseCatalogError("invalid_response")
    # Sentinel Hub documents context.next as the continuation token. Never return
    # a partial list or follow a vendor-supplied URL if only a next link is present.
    links = data.get("links", [])
    if not isinstance(links, list):
        raise CdseCatalogError("invalid_response")
    for link in links:
        rel = link.get("rel") if isinstance(link, dict) else None
        if not isinstance(rel, str) or not rel or rel != rel.strip():
            raise CdseCatalogError("invalid_response")
        # Registered link relations are case-insensitive (RFC 8288 §2.1.1).
        if token is None and rel.lower() == "next":
            raise CdseCatalogError("incomplete_pagination")
    return features, token


_CATALOG_RETRYABLE = frozenset({429, 502, 503, 504})

# Downgrade only when the error actually identifies an optional search extension.
# A generic 400/422 may come from invalid coordinates, dates or a collection.
_OPTIONAL_KEY = r"(?:filter(?:-lang)?|cql2(?:-text)?|fields)"
_EXTENSION_ERROR = re.compile(
    rf"(?:unsupported|unknown|invalid|bad|problematic|unrecognized|unexpected|not supported)\s+"
    rf"(?:(?:query|request|search|stac)\s+)?(?:(?:parameter|key|extension|property)\s*[:=]?\s*)?['\"\x60]?{_OPTIONAL_KEY}\b"
    rf"|\b{_OPTIONAL_KEY}['\"\x60]?(?:\s+(?:parameter|extension))?\s+(?:is\s+)?(?:not (?:supported|allowed)|unsupported|not implemented)\b",
    re.IGNORECASE,
)


def _unsupported_catalog_extensions(response) -> bool:
    if response.status_code not in (400, 422):
        return False
    try:
        body = response.json()
    except (ValueError, TypeError):
        return False
    if not isinstance(body, dict):
        return False
    details = [body, body.get("error"), body.get("detail")]
    messages = [part for part in details if isinstance(part, str)]
    for detail in details:
        if isinstance(detail, dict):
            messages.extend(
                detail.get(key)
                for key in ("code", "message", "description", "detail", "title")
                if isinstance(detail.get(key), str)
            )
    return any(_EXTENSION_ERROR.search(message[:1200]) for message in messages)


def _clamp_cloud_pct(value: float | int | str | None) -> float:
    """Return a provider-safe cloud percentage in [0, 100]."""
    try:
        cloud = float(value) if value is not None and not isinstance(value, bool) else 40.0
    except (TypeError, ValueError, OverflowError):
        cloud = 40.0
    if not math.isfinite(cloud):
        return 40.0
    return max(0.0, min(cloud, 100.0))


def _to_rfc3339(value: str) -> str:
    """Normalize date/date-time text for Sentinel Hub STAC Catalog.

    The service accepts RFC3339 datetimes. UI/API calls often pass bare dates;
    make them explicit UTC datetimes to avoid provider-side 400s caused by
    ambiguous date intervals.
    """
    text = str(value or "").strip()
    if not text:
        raise ValueError("datetime value is required")
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return f"{text}T00:00:00Z"
    if text.endswith("+00:00"):
        return text[:-6] + "Z"
    return text if text.endswith("Z") else text


def _validate_bbox_4326(values: list[float]) -> list[float]:
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        raise ValueError("bbox must be [west,south,east,north]")
    west, south, east, north = [float(v) for v in values]
    if not all(math.isfinite(v) for v in (west, south, east, north)):
        raise ValueError(f"bbox contains non-finite values: {values!r}")
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError(f"bbox must be EPSG:4326 [west,south,east,north], got {values!r}")
    return [west, south, east, north]


def _geometry_object(geometry: dict | None) -> dict | None:
    if not geometry:
        return None
    geom = geometry
    if geom.get("type") == "Feature":
        geom = geom.get("geometry") or {}
    elif geom.get("type") == "FeatureCollection":
        geoms = [
            f.get("geometry")
            for f in geom.get("features") or []
            if isinstance(f, dict) and f.get("geometry")
        ]
        if len(geoms) > 1:
            # Every feature is part of the field: only features[0] was sent to CDSE.
            from shapely.geometry import mapping, shape
            from shapely.ops import unary_union

            geom = mapping(unary_union([shape(g) for g in geoms]))
            geom = json.loads(json.dumps(geom))  # tuples -> lists for the JSON payload
        else:
            geom = (geoms[0] if geoms else None) or {}
    if geom.get("type") not in {"Polygon", "MultiPolygon"}:
        raise ValueError(
            f"CDSE geometry must be Polygon/MultiPolygon EPSG:4326, got {geom.get('type')!r}"
        )
    return geom


def _safe_log_payload(payload: dict) -> dict:
    """Small, non-sensitive payload summary for provider error logs."""
    keys = ("collections", "bbox", "datetime", "filter", "filter-lang", "limit", "intersects")
    out = {k: payload.get(k) for k in keys if k in payload}
    if "intersects" in out:
        geom = out["intersects"] or {}
        out["intersects"] = {"type": geom.get("type"), "coordinates": "<omitted>"}
    return out


# نقاط CDSE الافتراضيّة (قابلة للتجاوز بالبيئة). الأسرار **ليست** هنا — البيئة فقط.
_TOKEN_URL = os.getenv(
    "SH_TOKEN_URL",
    "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token",
)
_BASE_URL = os.getenv("SH_BASE_URL", "https://sh.dataspace.copernicus.eu")
_COLLECTION = "sentinel-2-l2a"

# سقفٌ صريح لعدد صفحات الكتالوج المُتتبَّعة. سقفٌ لا لانهاية: مزوّدٌ يُعيد ``next``
# بلا نهاية يجب أن يتوقّف عندنا لا أن يستنزف الطلب. وتجاوزُه **يُعلَن في السجلّ**
# بدل أن يُقرأ الاقتطاع تغطيةً كاملة.
_CATALOG_MAX_PAGES = 10

# ترتيبا الفسيفساء بالاسم الرسميّ. ثابتان مُسمّيان لا نصّ حرّ: النصّ الحرّ يجعل
# خطأً إملائيّاً يُقبَل بصمت ويُغيّر الدلالة دون أن يُحمِرّ شيء.
MOSAIC_LEAST_CLOUD = "leastCC"
MOSAIC_MOST_RECENT = "mostRecent"
_MOSAIC_ORDERS = frozenset({MOSAIC_LEAST_CLOUD, MOSAIC_MOST_RECENT})


def _validated_mosaicking_order(value: str) -> str:
    """يرفض ترتيباً غير معروف بدل تمريره إلى المزوّد.

    fail-closed مقصود: قيمةٌ مجهولة تُمرَّر قد يتجاهلها المزوّد فيعود إلى افتراضِه —
    فنحصل على دلالةٍ غير التي طلبناها **بلا أيّ إشارة**، وهو عين العطل المُصلَح هنا.
    """
    if value not in _MOSAIC_ORDERS:
        raise ValueError(f"mosaickingOrder غير معروف: {value!r} (المتاح: {sorted(_MOSAIC_ORDERS)})")
    return value


def _env_float(name: str, default: float, *, minimum: float | None = None) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    if minimum is not None:
        value = max(minimum, value)
    return value


# ── مرشّح الغيوم: شرط جودة، لا حقل اختياريّ ──────────────────────────────────
# SILENT-EXCEPTION-HANDLERS-11-01، آخر المواضع. كان `except (TypeError, ValueError): pass`
# يسقط إلى `filtered.append(feature)` — أي أنّ قيمة `eo:cloud_cover` **غير القابلة
# للتحليل تُقبَل المشهدَ**. والتعليق فوقه يقول إنّ هذا المرشّح موجود تحديداً لأنّ مسار
# fallback قد يكون أسقط مرشّح المزوّد؛ فهو أحياناً المرشّح **الوحيد** العامل.
#
# المبدأ الحاكم (قرار المالك): «عدم القدرة على إثبات أنّ المشهد تحت الحدّ لا يساوي
# إثبات أنّه صالح».
#
# لكنّ `invalid` و`missing` ليسا سواءً:
#   • `"bad"` ⇒ بيانات وصفيّة **تالفة** ⇒ رفض (`invalid_cloud_cover`).
#   • غياب الحقل ⇒ **جودة مجهولة**؛ رفضه اليوم بلا قياس حيّ قد يحوّل نقص بيانات من
#     المزوّد إلى فقد مشاهد واسع. فيُقبَل مؤقّتاً مع تسجيله وعدّه صراحةً
#     (`quality_unknown`) حتّى تُقاس نسبته في بيئة حيّة، ثمّ تُشدَّد السياسة بقرار.
# وفي الحالتين **لا إسقاط صامت**: لكلّ مشهد سطر تشخيص بسببه وقيمته الخام.
_CLOUD_POLICY_ENV = "CDSE_CLOUD_POLICY"
_ALLOW_UNKNOWN = "allow_unknown"

# عدّادان مُسمّيان — لا حقل `reason` داخل قائمة تشخيص. الفرق ليس شكليّاً: قرار قبول
# `missing` مؤقّت **مشروط بقياس نسبته حيّاً ثمّ التشديد**؛ وبلا عدّاد يقرأه أحد يستحيل
# ذلك القياس، فتتحوّل السياسة المؤقّتة إلى دائمة صامتاً. النمط نفسه المستعمل في
# `tile_observability.TILE_OBS` — داخل العمليّة، منخفض البطاقات.
CDSE_METADATA_OBS: dict[str, int] = {
    "cdse_metadata_invalid_rejected": 0,
    "cdse_metadata_missing_accepted": 0,
    "cdse_metadata_invalid_accepted_allow_unknown": 0,
}


def metadata_obs_inc(name: str, amount: int = 1) -> None:
    """يزيد عدّاد جودة بيانات CDSE الوصفيّة."""
    CDSE_METADATA_OBS[name] = int(CDSE_METADATA_OBS.get(name, 0)) + amount


def metadata_obs_snapshot() -> dict[str, int]:
    """لقطة للعدّادات — تُعرَض عبر /metrics بلا كشف معرّفات مشاهد."""
    return dict(CDSE_METADATA_OBS)


def _cloud_policy() -> str:
    """``strict`` (افتراض) يرفض التالف؛ ``allow_unknown`` عقد صريح يقبل المجهول.

    الافتراضيّ **ليس** ``allow_unknown`` عمداً: وضع البحث الذي يسمح بجودة مجهولة
    عقدٌ مختلف يُطلَب صراحةً، لا سلوك يُورَث صامتاً.
    """
    return (os.getenv(_CLOUD_POLICY_ENV, "strict") or "strict").strip().lower()


def _apply_cloud_filter(features: list[dict], cloud: float) -> tuple[list[dict], list[dict]]:
    """يُرجِع (المشاهد المقبولة، تشخيص كلّ مشهد غير مُثبَت الجودة).

    التصنيف صريح لكلّ مشهد: ``accepted`` · ``rejected_over_threshold`` ·
    ``invalid_cloud_cover`` · ``quality_unknown``.
    """
    policy = _cloud_policy()
    accepted: list[dict] = []
    diagnostics: list[dict] = []
    for feature in features:
        props = feature.get("properties") or {}
        raw = props.get("eo:cloud_cover")
        scene_id = feature.get("id") or props.get("productIdentifier") or "<unknown>"

        if raw is None:
            # غياب ≠ صفر. لا يُحوَّل إلى 0.0 (وهو ما كان يجعله يمرّ أيّ عتبة).
            diagnostics.append(
                {
                    "scene_id": scene_id,
                    "accepted": True,
                    "reason": "quality_unknown",
                    "raw_value": None,
                    "provider": "cdse",
                }
            )
            metadata_obs_inc("cdse_metadata_missing_accepted")
            accepted.append(feature)
            continue

        try:
            value = math.nan if isinstance(raw, bool) else float(raw)
        except (TypeError, ValueError, OverflowError):
            value = math.nan
        # ``float()`` يقبل "NaN" و"-Infinity" والسالب، وفحص الحدّ الأعلى وحده يُمرّرها
        # (EXTRA-1). ``eo:cloud_cover`` نسبة مئويّة [0, 100]: ما خرج عنها تالف لا «صافٍ».
        if not math.isfinite(value) or not 0.0 <= value <= 100.0:
            accepted_flag = policy == _ALLOW_UNKNOWN
            diagnostics.append(
                {
                    "scene_id": scene_id,
                    "accepted": accepted_flag,
                    "reason": "invalid_cloud_cover",
                    "raw_value": raw,
                    "provider": "cdse",
                }
            )
            metadata_obs_inc(
                "cdse_metadata_invalid_accepted_allow_unknown"
                if accepted_flag
                else "cdse_metadata_invalid_rejected"
            )
            if accepted_flag:
                accepted.append(feature)
            continue

        if value > cloud:
            continue  # فوق العتبة — رفض عاديّ مُثبَت، لا تشخيص
        accepted.append(feature)
    return accepted, diagnostics


def _summarize_cloud_diagnostics(diagnostics: list[dict]) -> str:
    """ملخّص مُجمَّع بالسبب — لا يطبع مشهداً مشهداً كي لا يُغرِق السجلّ."""
    counts: dict[str, int] = {}
    for d in diagnostics:
        key = f"{d['reason']}:{'accepted' if d['accepted'] else 'rejected'}"
        counts[key] = counts.get(key, 0) + 1
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    if minimum is not None:
        value = max(minimum, value)
    return value


_PROCESS_RATE_LOCK = threading.Lock()
_PROCESS_NEXT_ALLOWED_AT = 0.0


def _retry_after_seconds(
    value: str | None, fallback: float, *, status: int, sentinel_hub: bool = True
) -> float:
    """Only Sentinel Hub 429 uses milliseconds; the identity provider uses HTTP semantics.

    https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Overview/RateLimiting.html
    """
    if not value:
        return fallback
    raw = value.strip()
    if raw.isascii() and raw.isdecimal():
        return float(raw) / (1000.0 if sentinel_hub and status == 429 else 1.0)
    try:
        retry_at = parsedate_to_datetime(raw)
        if retry_at.tzinfo is None:
            return fallback
        return max(0.0, retry_at.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        return fallback


def _throttle_process_api() -> None:
    """Cross-thread minimum spacing for Sentinel Hub/CDSE Process API calls.

    The async backfill worker executes individual scene/index jobs in threads.
    Without a process-wide gate, multiple jobs or containers can hit CDSE in a
    burst and trigger 429. This gate limits one Python process to a steady pace.
    Horizontal deployments should keep worker replicas at 1 per CDSE account or
    increase ``CDSE_PROCESS_MIN_INTERVAL_SECONDS``.
    """
    global _PROCESS_NEXT_ALLOWED_AT
    interval = _env_float("CDSE_PROCESS_MIN_INTERVAL_SECONDS", 2.0, minimum=0.0)
    if interval <= 0:
        return
    with _PROCESS_RATE_LOCK:
        now = time.monotonic()
        wait = _PROCESS_NEXT_ALLOWED_AT - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _PROCESS_NEXT_ALLOWED_AT = now + interval


# ─────────────────────────────────────────────────────────────────────────────
# تعريف المؤشّرات: index → (نطاقات Sentinel-2 المطلوبة، تعبير JS بدلالة s.Bxx).
# النطاقات انعكاس [0,1] كما يوفّرها Sentinel Hub. الصيغ تطابق مصدر الحقيقة في
# band_math.py/soil_indices.py (نفس المؤشّر المحسوب عميلاً في مسار Element84).
# ─────────────────────────────────────────────────────────────────────────────
# B02 أزرق · B03 أخضر · B04 أحمر · B05 حافّة حمراء · B08 NIR · B11 SWIR1 · B12 SWIR2
INDEX_EXPR: dict[str, tuple[tuple[str, ...], str]] = {
    "ndvi": (("B04", "B08"), "(s.B08 - s.B04) / (s.B08 + s.B04)"),
    "evi": (
        ("B02", "B04", "B08"),
        "2.5 * (s.B08 - s.B04) / (s.B08 + 6.0 * s.B04 - 7.5 * s.B02 + 1.0)",
    ),
    "savi": (("B04", "B08"), "1.5 * (s.B08 - s.B04) / (s.B08 + s.B04 + 0.5)"),
    "msavi": (
        ("B04", "B08"),
        "(2.0 * s.B08 + 1.0 - Math.sqrt(Math.pow(2.0 * s.B08 + 1.0, 2) "
        "- 8.0 * (s.B08 - s.B04))) / 2.0",
    ),
    "ndwi": (("B03", "B08"), "(s.B03 - s.B08) / (s.B03 + s.B08)"),
    "ndmi": (("B08", "B11"), "(s.B08 - s.B11) / (s.B08 + s.B11)"),
    "moisture": (("B08", "B11"), "(s.B08 - s.B11) / (s.B08 + s.B11)"),
    "gndvi": (("B03", "B08"), "(s.B08 - s.B03) / (s.B08 + s.B03)"),
    "ndre": (("B05", "B08"), "(s.B08 - s.B05) / (s.B08 + s.B05)"),
    "msi": (("B08", "B11"), "s.B11 / s.B08"),
    # ملوحة التربة (NDSI قائم على SWIR — حرج للسياق اليمنيّ): (SWIR1 - SWIR2)/(SWIR1 + SWIR2).
    # قشور الملح/الجبس لها امتصاص قرب 2200nm (B12) ⇒ B11 > B12 ⇒ قيمة أعلى للتربة المالحة.
    # (المؤشّر السابق كان (B04-B08)/(B04+B08) = NDVI معكوس — انعكاس غطاء نباتيّ لا ملوحة فعليّة.)
    # ⚠ يحتاج معايرة ميدانيّة (عيّنات EC أرضيّة) لربط القيمة بمستوى ملوحة فعليّ — fixed لا verified.
    "ndsi": (("B11", "B12"), "(s.B11 - s.B12) / (s.B11 + s.B12)"),
    # مؤشرات زراعية متقدمة شائعة في منصات المراقبة العالمية (Advanced/on-demand).
    "reci": (("B05", "B08"), "(s.B08 / s.B05) - 1.0"),
    "gci": (("B03", "B08"), "(s.B08 / s.B03) - 1.0"),
    "arvi": (
        ("B02", "B04", "B08"),
        "(s.B08 - (2.0 * s.B04 - s.B02)) / (s.B08 + (2.0 * s.B04 - s.B02))",
    ),
    "sipi": (("B02", "B04", "B08"), "(s.B08 - s.B02) / (s.B08 - s.B04)"),
    "nbr": (("B08", "B12"), "(s.B08 - s.B12) / (s.B08 + s.B12)"),
    "ccci": (
        ("B04", "B05", "B08"),
        "((s.B08 - s.B05) / (s.B08 + s.B05)) / ((s.B08 - s.B04) / (s.B08 + s.B04))",
    ),
    "vari": (("B02", "B03", "B04"), "(s.B03 - s.B04) / (s.B03 + s.B04 - s.B02)"),
    "gli": (("B02", "B03", "B04"), "(2.0 * s.B03 - s.B04 - s.B02) / (2.0 * s.B03 + s.B04 + s.B02)"),
    "bsi": (
        ("B02", "B04", "B08", "B12"),
        "((s.B12 + s.B04) - (s.B08 + s.B02)) / ((s.B12 + s.B04) + (s.B08 + s.B02))",
    ),
}


def supported_indices() -> set[str]:
    """المؤشّرات التي يدعمها CDSE Process API هنا (evalscript معرَّف) + الصورة الخام
    ``truecolor`` (evalscript ألوان طبيعيّة RGBA)."""
    return set(INDEX_EXPR) | {TRUECOLOR}


# الصورة الخام بالألوان الطبيعيّة (True Color) — ليست مؤشّراً أحاديّ النطاق بل RGB بصريّ.
TRUECOLOR = "truecolor"


def is_truecolor(index: str | None) -> bool:
    """هل ``index`` هو الصورة الخام بالألوان الطبيعيّة؟ (تطبيع مسافات/شرطات؛ يقبل
    ``truecolor`` و``true_color``)."""
    key = (index or "").strip().lower().replace(" ", "_").replace("-", "_")
    return key in (TRUECOLOR, "true_color")


def _cdse_credentials() -> tuple[str | None, str | None]:
    """اعتماد Copernicus: ``CDSE_CLIENT_ID/SECRET`` مع ارتداد إلى ``SH_CLIENT_ID/SECRET``.

    ``SH_*`` و``CDSE_*`` كلاهما عميل OAuth على نفس realm الـCDSE (``SH_TOKEN_URL`` يؤكّده:
    ``identity.dataspace.copernicus.eu/.../CDSE``). خدمات أخرى تُلزِم ``SH_*`` (``:?``)، فإن
    ضبط المشغّل ``SH_*`` فقط دون ``CDSE_*`` كانت الصور تُعطَّل صامتاً (بلاطات شفّافة). نقرأ
    ``SH_*`` كبديل لسدّ فخّ تهيئة شائع (مزوّدان لنفس الاعتماد). فارغ ⇒ None.
    """
    cid = os.getenv("CDSE_CLIENT_ID") or os.getenv("SH_CLIENT_ID")
    secret = os.getenv("CDSE_CLIENT_SECRET") or os.getenv("SH_CLIENT_SECRET")
    return (cid or None), (secret or None)


def is_configured() -> bool:
    """هل CDSE مُهيّأ فعليّاً؟ (اعتمادات موجودة و``CDSE_ENABLED`` ليس ``false``).

    صدق: غيابها ⇒ False ⇒ يسقط المنسّق إلى Element84 دون كسر (لا توقّف، لا تلفيق).
    """
    if os.getenv("CDSE_ENABLED", "true").strip().lower() == "false":
        return False
    cid, secret = _cdse_credentials()
    return bool(cid and secret)


# أصناف SCL (Scene Classification) للغيوم/الظلال/السيرس/الثلج التي تُقنَّع per-pixel،
# مطابقةً لمسار Element84 (main.py ~1641): 3 ظلّ غيمة · 8 غيمة متوسّطة · 9 عالية ·
# 10 سيرس · 11 ثلج. أيّ بكسل في هذه الأصناف ⇒ NaN (مستبعَد من الإحصاء).
SCL_CLOUD_CLASSES: tuple[int, ...] = (3, 8, 9, 10, 11)
# Only these native classes are eligible in measured_pixels and block-mean products.
# Emit the same predicate in the ordinary scalar and RGBA scripts.
_USABLE_SAMPLE_JS = "s.dataMask === 1 && [2, 4, 5, 6, 7].indexOf(s.SCL) !== -1"


def build_evalscript(index: str) -> str:
    """يبني evalscript (V3) يحسب ``index`` ويُخرِجه FLOAT32 نطاقاً واحداً.

    نقيّ وقابل للاختبار. يقنّع per-pixel: يُرجِع ``NaN`` عندما يكون البكسل بلا
    بيانات (``dataMask !== 1``) **أو** يقع في صنف غيمة/ظلّ/سيرس/ثلج من نطاق
    ``SCL`` (الأصناف في ``SCL_CLOUD_CLASSES``) — نظير قناع SCL في مسار Element84.
    الصورة الخام ``truecolor`` تُوجَّه لـ``build_truecolor_evalscript`` (RGBA UINT8).
    يرفع ``ValueError`` لمؤشّر غير مدعوم.
    """
    if is_truecolor(index):
        return build_truecolor_evalscript()
    if index not in INDEX_EXPR:
        raise ValueError(f"مؤشّر غير مدعوم في CDSE: {index} (المتاح: {sorted(INDEX_EXPR)})")
    bands, expr = INDEX_EXPR[index]
    # نطلب نطاق "SCL" إلى جانب نطاقات المؤشّر + dataMask كي نقنّع الغيوم per-pixel.
    band_list = ", ".join(f'"{b}"' for b in (*bands, "SCL"))
    return (
        "//VERSION=3\n"
        "function setup() {\n"
        f'  return {{ input: [{{ bands: [{band_list}, "dataMask"] }}],\n'
        '           output: { bands: 1, sampleType: "FLOAT32" } };\n'
        "}\n"
        f"{index_value_function(index, bands, expr)}"
        "function evaluatePixel(s) {\n"
        "  let v = indexValue(s);\n"
        f"  return [({_USABLE_SAMPLE_JS} && Number.isFinite(v)) ? v : NaN];\n"
        "}\n"
    )


def build_truecolor_evalscript() -> str:
    """يبني evalscript (V3) للصورة الخام بالألوان الطبيعيّة (True Color) — RGBA UINT8.

    R=B04 · G=B03 · B=B02 (انعكاس [0,1]) بكسبٍ بصريّ (``CDSE_TRUECOLOR_GAIN``، افتراض
    3.5) ثمّ قصّ إلى [0,255]. تُقنَّع per-pixel: البكسل بلا بيانات (``dataMask !== 1``)
    **أو** في صنف غيمة/ظلّ/سيرس/ثلج (``SCL_CLOUD_CLASSES``) ⇒ ألفا 0 (شفّاف) — نظير قناع
    SCL في مسار المؤشّرات (اتّساق: لا نعرض غيوماً كأنّها حقل). نقيّ قابل للاختبار (بلا
    شبكة). يُخرِج 4 نطاقات UINT8 (RGBA) بخلاف مسار المؤشّر أحاديّ النطاق FLOAT32."""
    gain = _env_float("CDSE_TRUECOLOR_GAIN", 3.5, minimum=0.1)
    return (
        "//VERSION=3\n"
        "function setup() {\n"
        '  return { input: [{ bands: ["B04", "B03", "B02", "SCL", "dataMask"] }],\n'
        '           output: { bands: 4, sampleType: "UINT8" } };\n'
        "}\n"
        f"const G = {gain:.6f};\n"
        "function clamp255(v) { return Math.max(0, Math.min(255, Math.round(v * 255.0 * G))); }\n"
        "function evaluatePixel(s) {\n"
        f"  if (!({_USABLE_SAMPLE_JS})) {{ return [0, 0, 0, 0]; }}\n"
        "  return [clamp255(s.B04), clamp255(s.B03), clamp255(s.B02), 255];\n"
        "}\n"
    )


def bbox_dims(bbox: list[float], target_res_m: float = 10.0, max_px: int = 2500) -> tuple[int, int]:
    """Approximate whole source samples in the requested WGS84 extent (one cell minimum)."""
    west, south, east, north = _validate_bbox_4326(bbox)
    if not math.isfinite(target_res_m) or target_res_m <= 0 or max_px < 1:
        raise ValueError("invalid_cdse_grid_parameters")
    lat_mid = math.radians((south + north) / 2.0)
    width_m = (east - west) * 111_320.0 * math.cos(lat_mid)
    height_m = (north - south) * 111_320.0
    return tuple(max(1, min(int(length / target_res_m), max_px)) for length in (width_m, height_m))


_BAND_RESOLUTION_M = {"B02": 10, "B03": 10, "B04": 10, "B08": 10, "B05": 20, "B11": 20, "B12": 20}
# Mixed native resolutions require a common support before nonlinear arithmetic.
_AGGREGATED_INDICES = {
    name
    for name, (bands, _) in INDEX_EXPR.items()
    if len({_BAND_RESOLUTION_M[b] for b in bands}) > 1
}


def spatial_sampling(index: str) -> dict:
    bands = ("B04", "B03", "B02") if is_truecolor(index) else INDEX_EXPR[index][0]
    method = "nearest_provider_samples"
    if index in _AGGREGATED_INDICES:
        suffix = (
            "normalized_difference" if index in {"ndre", "ndmi", "moisture", "nbr"} else "index"
        )
        method += "_then_block_mean_reflectance_before_" + suffix
    return {
        "native_band_resolution_m": {band: _BAND_RESOLUTION_M[band] for band in bands},
        "resampling_method": method,
    }


def _sampling_grid(index, bbox):
    bands = spatial_sampling(index)["native_band_resolution_m"]
    if index not in _AGGREGATED_INDICES:
        return bbox_dims(bbox, max(bands.values())), (1, 1)
    # The largest four-reflectance return includes three QA planes. Leave
    # room for the TIFF and TAR headers under the decoder's 128 MiB ceiling.
    wire_bands = len(bands) + 3
    max_working_px = min(2500, math.isqrt((MAX_RESPONSE_BYTES - 1024**2) // (4 * wire_bands)))
    target = bbox_dims(bbox, 20, max_px=max_working_px // 2)
    fine = bbox_dims(bbox, 10)
    factors = tuple(
        2 if available >= 2 * cells else 1 for cells, available in zip(target, fine, strict=True)
    )
    return tuple(n * k for n, k in zip(target, factors, strict=True)), factors


class CdseQuotaExhausted(RuntimeError):
    """حساب CDSE نفدت وحدات معالجته/رصيده (403 ACCESS_INSUFFICIENT_PROCESSING_UNITS).

    حالة نهائيّة على مستوى الحساب لا تُصلَح بإعادة المحاولة ولا بالانتقال إلى مشهد/مؤشّر
    آخر (كلّها ستُرفَض بـ403 حتى إضافة رصيد). يلتقطها مُشغّلو الدُّفعات ليتوقّفوا فوراً
    ويُعلنوا السبب بوضوح بدل طحن كلّ المؤشّرات/المشاهد وإغراق السجلّ."""


# رمز الخطأ الذي تُعيده CDSE عند نفاد وحدات المعالجة/الرصيد على مستوى الحساب.
CDSE_QUOTA_EXHAUSTED_CODE = "ACCESS_INSUFFICIENT_PROCESSING_UNITS"


def build_process_payload(
    *,
    index: str,
    bbox: list[float],
    time_from: str,
    time_to: str,
    geometry: dict | None = None,
    max_cloud_pct: float = 40.0,
    mosaicking_order: str = MOSAIC_LEAST_CLOUD,
    with_native_qa: bool = False,
) -> dict:
    """Pure request construction shared by processing and ready-product lookup."""
    import cdse_native_product

    evalscript = (
        cdse_native_product.build_evalscript(index, INDEX_EXPR)
        if with_native_qa
        else build_evalscript(index)
    )
    bbox = _validate_bbox_4326(bbox)
    (width, height), factors = _sampling_grid(index, bbox)
    if index in _AGGREGATED_INDICES:
        import cdse_reflectance

        evalscript = cdse_reflectance.build_evalscript(index, INDEX_EXPR[index][0], factors)
    bounds: dict = {
        "bbox": bbox,
        "properties": {"crs": "http://www.opengis.net/def/crs/EPSG/0/4326"},
    }
    geom = _geometry_object(geometry)
    if geom:
        bounds["geometry"] = geom
    processing = {"upsampling": "NEAREST", "downsampling": "NEAREST"}
    if index == "ndvi":
        # The provider default clamps negative reflectance to zero, losing
        # the evidence needed to exclude an invalid optical input.
        processing["harmonizeValues"] = False
    payload = {
        "input": {
            "bounds": bounds,
            "data": [
                {
                    "type": _COLLECTION,
                    "processing": processing,
                    "dataFilter": {
                        "timeRange": {"from": time_from, "to": time_to},
                        "maxCloudCoverage": _clamp_cloud_pct(max_cloud_pct),
                        "mosaickingOrder": _validated_mosaicking_order(mosaicking_order),
                    },
                }
            ],
        },
        "output": {
            "width": width,
            "height": height,
            "responses": [{"identifier": "default", "format": {"type": "image/tiff"}}],
        },
        "evalscript": evalscript,
    }
    if with_native_qa:
        payload["output"]["responses"].append(
            {"identifier": "userdata", "format": {"type": "application/json"}}
        )
    return payload


def backfill_request_bbox(scene: dict, clip: dict | None):
    """The area a historical/single-scene request asks CDSE for: the FIELD, not the scene.

    ``scene["bbox"]`` is the whole Sentinel-2 tile (~1 degree). Asking for it rendered a
    2500x2500 image at ~44 m/px (the size cap) instead of the field at 10 m, and spent about
    two thousand times the field's pixels from the shared CDSE quota. The scene bbox is used
    only when no field geometry exists at all.
    """
    from raster_date_geo import bbox_from_geojson

    field_bbox = bbox_from_geojson(clip) if clip else None
    return field_bbox or scene.get("bbox")


def backfill_request_identity(scene: dict, index: str, clip: dict | None) -> tuple[str, str]:
    import hashlib

    from cdse_native_product import request_digest

    day = str(scene.get("datetime") or "")[:10]
    if len(day) != 10:
        raise ValueError("cdse_native_request_date_missing")
    payload = build_process_payload(
        index=index,
        bbox=backfill_request_bbox(scene, clip),
        time_from=f"{day}T00:00:00Z",
        time_to=f"{day}T23:59:59Z",
        geometry=clip,
        max_cloud_pct=40.0,
        with_native_qa=True,
    )
    return request_digest(payload), "cdse-evalscript-sha256:" + hashlib.sha256(
        payload["evalscript"].encode()
    ).hexdigest()


class CdseClient:
    """عميل Process API مع ذاكرة توكن OAuth (client_credentials) آمنة للخيوط.

    network فقط داخل الدوالّ (httpx كسول). لا حالة أسرار في الذاكرة سوى التوكن المؤقّت.
    """

    def __init__(self, *, token_url: str | None = None, base_url: str | None = None) -> None:
        self._token_url = token_url or _TOKEN_URL
        self._base_url = (base_url or _BASE_URL).rstrip("/")
        self._token: str | None = None
        self._token_exp: float = 0.0
        self._lock = threading.Lock()

    # ── OAuth ────────────────────────────────────────────────────────────────
    def _fetch_token(self) -> str:
        import httpx

        client_id, client_secret = _cdse_credentials()
        if not (client_id and client_secret):
            raise RuntimeError("CDSE غير مُهيّأ (لا CDSE_CLIENT_ID/SECRET ولا SH_CLIENT_ID/SECRET).")
        resp = httpx.post(
            self._token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30.0,
        )
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Retry-After on the separate OIDC endpoint follows HTTP (RFC 9110 §10.2.3).
            # Preserve its origin; callers still receive the original HTTPStatusError.
            exc.response.extensions["sahool_cdse_identity"] = True
            raise
        body = resp.json()
        token = body.get("access_token")
        if not token:
            raise RuntimeError("استجابة توكن CDSE بلا access_token.")
        # نطرح هامش أمان 60ث من العمر كي لا نستخدم توكناً يوشك على الانتهاء.
        self._token = token
        self._token_exp = time.time() + max(float(body.get("expires_in", 600)) - 60.0, 30.0)
        return token

    def token(self) -> str:
        """يُرجِع توكناً صالحاً (من الذاكرة إن لم ينتهِ، وإلّا يجلب جديداً)."""
        with self._lock:
            if self._token and time.time() < self._token_exp:
                return self._token
            return self._fetch_token()

    # ── Process API ──────────────────────────────────────────────────────────
    def process_index(
        self,
        *,
        index: str,
        bbox: list[float],
        time_from: str,
        time_to: str,
        geometry: dict | None = None,
        max_cloud_pct: float = 40.0,
        mosaicking_order: str = MOSAIC_LEAST_CLOUD,
        with_native_qa: bool = False,
        externally_scheduled: bool = False,
    ) -> bytes | NativeProduct:
        """يطلب من Process API حساب ``index`` للفترة، ويُرجِع GeoTIFF (بايتات).

        يُعاد المؤشر في GeoTIFF. تحسب المؤشرات ذات تجميع الانعكاس محلياً. ``geometry``
        (Polygon EPSG:4326) يقصّ على الحقل.

        ``mosaicking_order`` يجب أن **يوافق عقد المُستدعي**: ``MOSAIC_MOST_RECENT`` لمسار
        «أحدث اكتساب» و``MOSAIC_LEAST_CLOUD`` لمسار «أفضل جودة». الافتراضيّ يبقى
        ``leastCC`` حفاظاً على سلوك المستدعين القدامى، **وهو ليس دلالة الحداثة**:
        اختيارُ الأقلّ غيوماً على بيانات بلاطةٍ واسعة، لا الأحدث زمنيّاً
        (IMAGERY-LATEST-SELECTION-SEMANTICS-02).

        يرفع عند فشل الشبكة/التصديق (يلتقطه المنسّق → fallback إلى Element84).
        """
        # الصورة الخام (truecolor) تُوجَّه داخل build_evalscript إلى evalscript ألوان RGBA.
        import cdse_native_product
        import httpx

        payload = build_process_payload(
            index=index,
            bbox=bbox,
            time_from=time_from,
            time_to=time_to,
            geometry=geometry,
            max_cloud_pct=max_cloud_pct,
            mosaicking_order=mosaicking_order,
            with_native_qa=with_native_qa,
        )
        evalscript = payload["evalscript"]
        # A durable worker parks the intent in PostgreSQL instead of sleeping on a hold.
        max_retries = (
            0 if externally_scheduled else _env_int("CDSE_PROCESS_MAX_RETRIES", 5, minimum=0)
        )
        base_backoff = _env_float("CDSE_PROCESS_RETRY_BASE_SECONDS", 5.0, minimum=0.0)
        max_backoff = _env_float("CDSE_PROCESS_RETRY_MAX_SECONDS", 120.0, minimum=1.0)
        attempt = 0
        last_resp: httpx.Response | None = None
        while True:
            _throttle_process_api()
            # httpx.TransportError يغطّي فشل الاتّصال قبل وصول أيّ ردّ: قطع TLS
            # (`SSL: UNEXPECTED_EOF_WHILE_READING` ⇒ ConnectError/RemoteProtocolError)،
            # إعادة تعيين الوصلة، مهلة القراءة… وهي غالباً عابرة (proxy/egress/إعادة
            # تفاوض TLS) وتنجح عند الإعادة. سابقاً كانت تُرمى فوراً بلا إعادة فتفشل
            # بلاطة البكسل وتعود شفّافة. نعيدها بنفس backoff الـ429 حتى نفاد المحاولات.
            try:
                resp = httpx.post(
                    f"{self._base_url}/api/v1/process",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {self.token()}",
                        "Accept": "application/tar" if with_native_qa else "image/tiff",
                    },
                    timeout=120.0,
                )
            except httpx.TransportError as exc:
                if attempt >= max_retries:
                    logger.warning(
                        "CDSE Process API transport error exhausted retries=%s err=%r payload=%s",
                        max_retries,
                        exc,
                        _safe_log_payload(payload),
                    )
                    raise
                delay = min(max_backoff, base_backoff * (2**attempt))
                logger.warning(
                    "CDSE Process API transport error attempt=%s/%s sleeping=%.1fs err=%r",
                    attempt + 1,
                    max_retries,
                    delay,
                    exc,
                )
                time.sleep(delay)
                attempt += 1
                continue
            last_resp = resp
            if resp.status_code not in (429, 503):
                # نفاد رصيد/وحدات الحساب (403): حالة نهائيّة لا تُصلَح بإعادة المحاولة ولا
                # بالانتقال لمؤشّر/مشهد آخر. نرفعها كنوع مميَّز كي يتوقّف مُشغّل الدُّفعة فوراً
                # ويُعلن السبب بوضوح بدل رفض كلّ طلب لاحق بـ403 وإغراق السجلّ.
                if resp.status_code == 403 and CDSE_QUOTA_EXHAUSTED_CODE in resp.text:
                    logger.warning(
                        "CDSE quota exhausted (%s): الحساب نفدت وحدات معالجته — أضِف رصيداً. payload=%s",
                        CDSE_QUOTA_EXHAUSTED_CODE,
                        _safe_log_payload(payload),
                    )
                    raise CdseQuotaExhausted(
                        "CDSE account has insufficient processing units; add credits to resume imagery."
                    )
                try:
                    resp.raise_for_status()
                except httpx.HTTPStatusError:
                    logger.warning(
                        "CDSE Process API failed status=%s body=%s payload=%s",
                        resp.status_code,
                        resp.text[:1200],
                        _safe_log_payload(payload),
                    )
                    raise
                if index in _AGGREGATED_INDICES:
                    import cdse_reflectance

                    _, factors = _sampling_grid(index, bbox)
                    return cdse_reflectance.finish(
                        resp.content, index, INDEX_EXPR[index][0], payload, factors, with_native_qa
                    )
                if with_native_qa:
                    return cdse_native_product.decode_response(
                        resp.content, evalscript, request_payload=payload
                    )
                return resp.content

            if attempt >= max_retries:
                logger.warning(
                    "CDSE Process API retries exhausted status=%s retries=%s body=%s payload=%s",
                    resp.status_code,
                    max_retries,
                    resp.text[:1200],
                    _safe_log_payload(payload),
                )
                resp.raise_for_status()

            delay = min(max_backoff, base_backoff * (2**attempt))
            delay = _retry_after_seconds(
                resp.headers.get("Retry-After"), delay, status=resp.status_code
            )
            # A long server hold may exceed our synchronous worker budget. Do not retry
            # early or occupy the worker indefinitely; preserve the upstream response.
            if delay > max_backoff:
                resp.raise_for_status()
            logger.warning(
                "CDSE Process API transient status=%s attempt=%s/%s sleeping=%.1fs payload=%s",
                resp.status_code,
                attempt + 1,
                max_retries,
                delay,
                _safe_log_payload(payload),
            )
            time.sleep(delay)
            attempt += 1
        assert last_resp is not None  # for type checkers; loop returns or raises above

    def search_scenes(
        self,
        *,
        bbox: list[float],
        time_from: str,
        time_to: str,
        max_cloud_pct: float = 40.0,
        limit: int = 20,
        geometry: dict | None = None,
        max_retries: int | None = None,
        diagnostic_unfiltered: bool = False,
    ) -> list[dict]:
        """Search CDSE Sentinel Hub Catalog for Sentinel-2 scenes.

        ``max_retries`` overrides ``CDSE_PROCESS_MAX_RETRIES`` for callers that must
        not wait out the transport backoff (the failure-path diagnostic probe).
        ``diagnostic_unfiltered`` preserves unknown cloud metadata for evidence only:
        one catalogue response, no cloud filter, pagination, fallback or retry.
        Incomplete answers raise instead of providing evidence of absence.

        Hardened behavior:
        - normalizes date inputs to explicit RFC3339 intervals;
        - validates bbox before sending it to the provider;
        - uses provider-safe cloud limits;
        - tries CQL2 text first and falls back to a minimal STAC request if the
          provider rejects optional filtering syntax;
        - retries transient failures on the exact page under one search-wide budget;
        - returns only a complete result; ambiguous or excessive pagination fails closed.
        """
        import httpx

        def _bbox(values: list[float]) -> list[float]:
            return _validate_bbox_4326(values)

        cloud = _clamp_cloud_pct(max_cloud_pct)
        dt = f"{_to_rfc3339(time_from)}/{_to_rfc3339(time_to)}"
        payload: dict = {
            "collections": [_COLLECTION],
            "datetime": dt,
            "limit": max(1, min(int(limit), 100)),
            "filter": f"eo:cloud_cover <= {cloud}",
            "filter-lang": "cql2-text",
            "fields": {
                "include": [
                    "id",
                    "bbox",
                    "geometry",
                    "properties.datetime",
                    "properties.eo:cloud_cover",
                    "properties.platform",
                    "properties.s2:mgrs_tile",
                ],
                "exclude": ["assets"],
            },
            # sortby removed: CDSE catalog rejects it with 400 ("problematic key 'sortby'").
            # NOTE: this file does NOT sort. Two comments here used to claim a
            # "client-side date sorting applied below" that never existed in the code,
            # and callers were built on that claim (IMAGERY-LATEST-SELECTION-SEMANTICS-02).
            # Ordering is the caller's job now, via scene_policy.select_scene(policy=...),
            # which is deterministic and does not depend on undocumented provider order.
        }
        geom = _geometry_object(geometry)
        if diagnostic_unfiltered:
            payload.pop("filter")
            payload.pop("filter-lang")
        if geom:
            payload["intersects"] = geom
        else:
            payload["bbox"] = _bbox(bbox)

        headers = {
            "Authorization": f"Bearer {self.token()}",
            "Accept": "application/geo+json, application/json",
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/api/v1/catalog/1.0.0/search"

        if diagnostic_unfiltered:
            max_retries = 0
        elif max_retries is None:
            max_retries = _env_int("CDSE_PROCESS_MAX_RETRIES", 5, minimum=0)
        # One budget for the entire query, shared by first page, optional fallback,
        # and all continuations; retrying a late page never repeats older pages.
        max_retries = min(10, max(0, max_retries))
        base_backoff = _env_float("CDSE_PROCESS_RETRY_BASE_SECONDS", 5.0, minimum=0.0)
        max_backoff = _env_float("CDSE_PROCESS_RETRY_MAX_SECONDS", 120.0, minimum=1.0)
        retries = 0

        def request(page: dict):
            nonlocal retries
            while True:
                server_wait = None
                cause = None
                try:
                    response = httpx.post(url, json=page, headers=headers, timeout=30.0)
                except httpx.TransportError as exc:
                    cause = exc
                    reason = (
                        "timeout" if isinstance(exc, httpx.TimeoutException) else "transport_error"
                    )
                    failure = CdseCatalogError(reason)
                else:
                    if response.status_code not in _CATALOG_RETRYABLE:
                        return response
                    parsed = _retry_after_seconds(
                        response.headers.get("Retry-After"), -1.0, status=response.status_code
                    )
                    if not math.isfinite(parsed):
                        raise CdseCatalogError("invalid_response", response.status_code)
                    if parsed >= 0:
                        server_wait = parsed
                    failure = CdseCatalogError(
                        "http_error", response.status_code, retry_after_seconds=server_wait
                    )
                delay = (
                    server_wait
                    if server_wait is not None
                    else min(max_backoff, base_backoff * 2**retries)
                )
                if retries >= max_retries or delay > max_backoff:
                    raise failure from cause
                retries += 1
                logger.warning(
                    "CDSE catalog transient failure reason=%s status=%s retry=%s/%s wait=%.3fs",
                    failure.reason,
                    failure.upstream_status,
                    retries,
                    max_retries,
                    delay,
                )
                time.sleep(delay)

        try:
            effective_payload = payload
            response = request(payload)
            if not diagnostic_unfiltered and _unsupported_catalog_extensions(response):
                # No widening of the bbox/intersection, acquisition time or collection.
                keys = ("collections", "datetime", "limit", "bbox", "intersects")
                effective_payload = {key: payload[key] for key in keys if key in payload}
                response = request(effective_payload)

            result = []
            seen_tokens = set()
            seen_ids = set()
            expected = None
            for page_no in range(1, _CATALOG_MAX_PAGES + 1):
                # Only a synchronous 200 can prove a complete page, even for an empty search.
                if not 200 <= response.status_code < 300:
                    raise CdseCatalogError("http_error", response.status_code)
                if response.status_code != 200:
                    raise CdseCatalogError("incomplete_pagination", response.status_code)
                body = response.json()
                features, token = _catalog_page(body)
                # Counts are optional. A stated total applies to the unfiltered query,
                # including pages that omit it, before local cloud filtering.
                for obj, key in ((body, "numberMatched"), (body.get("context") or {}, "matched")):
                    if key not in obj:
                        continue
                    total = obj[key]
                    if type(total) is not int or total < 0:
                        raise CdseCatalogError("invalid_response")
                    if expected is not None and total != expected:
                        raise CdseCatalogError("incomplete_pagination")
                    expected = total
                for feature in features:
                    if feature["id"] in seen_ids:
                        raise CdseCatalogError("incomplete_pagination")
                    seen_ids.add(feature["id"])
                result.extend(features)
                if expected is not None and (
                    len(result) > expected or (token is None and len(result) != expected)
                ):
                    raise CdseCatalogError("incomplete_pagination")
                if token is None:
                    if diagnostic_unfiltered:
                        return result
                    filtered, diagnostics = _apply_cloud_filter(result, cloud)
                    if diagnostics:
                        logger.warning(
                            "CDSE cloud filter: %s scenes with unproven quality — %s",
                            len(diagnostics),
                            _summarize_cloud_diagnostics(diagnostics),
                        )
                    return filtered
                if diagnostic_unfiltered:
                    raise CdseCatalogError("incomplete_diagnostic_response")
                if token in seen_tokens or page_no >= _CATALOG_MAX_PAGES:
                    raise CdseCatalogError("incomplete_pagination")
                seen_tokens.add(token)
                response = request({**effective_payload, "next": token})
            raise CdseCatalogError("incomplete_pagination")
        except CdseCatalogError:
            raise
        except (ValueError, TypeError, AttributeError) as exc:
            raise CdseCatalogError("invalid_response") from exc
        except Exception as exc:  # noqa: BLE001
            raise CdseCatalogError("provider_error") from exc


# مثيل وحيد (يُعيد استخدام ذاكرة التوكن عبر الطلبات).
_client: CdseClient | None = None
_client_lock = threading.Lock()


def get_client() -> CdseClient:
    """يُرجِع المثيل الوحيد لـ:class:`CdseClient` (lazy، آمن للخيوط)."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = CdseClient()
    return _client
