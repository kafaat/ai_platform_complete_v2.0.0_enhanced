"""Tenant/security/source helpers for raster-service.

Extracted from main.py in phase 9 to keep main.py as a thin service façade while
preserving the existing private main._* compatibility API used by routers/tests.
"""

from __future__ import annotations

import hmac
import os
from contextvars import ContextVar
from urllib.parse import urlparse

from fastapi import HTTPException

REQ_TENANT: ContextVar[str | None] = ContextVar("req_tenant", default=None)


def _clean(value: str | None) -> str | None:
    if not value:
        return None
    return str(value).strip() or None


def tenant_from_header(value: str | None) -> str | None:
    """Backwards-compatible normalizer used by tests and older call sites."""
    return _clean(value)


def _bearer_token(request) -> str | None:
    """JWT المستخدم من ``Authorization: Bearer`` أو ``access_token`` (بلاطة <img> في التطوير)."""
    scheme, _, token = (request.headers.get("Authorization") or "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return _clean(request.query_params.get("access_token"))


def verified_token_tenant(request) -> str | None:
    """مستأجر JWT مُتحقَّق التوقيع (المُتحقِّق المشترك)، أو None إن غاب/فشل/لم يُهيَّأ."""
    token = _bearer_token(request)
    if not token:
        return None
    try:
        from shared.security.access_tokens import verify_access_token

        return _clean(verify_access_token(token).get("tenant_id"))
    except (ImportError, ValueError):
        return None


def tenant_from_request(request) -> str | None:
    """مستأجر الطلب من مصدر موثَّق فقط؛ ``tid``/``tenant_id`` في الاستعلام تلميح يطابقه أو 403.

    المصدر الموثَّق: رأس ``X-Tenant-Id`` الذي تحقنه البوّابة بعد التحقّق من JWT (وتمسح نسخة
    العميل — ``frontend/nginx.conf``، ``nginx/nginx.v9.conf`` R6)، وإلّا مستأجر JWT مُتحقَّق
    التوقيع (``Authorization`` أو ``access_token`` لبلاطات <img> في التطوير بلا بوّابة).
    كان ``tid`` يُقبَل وحده بلا رأس، فأيّ مُنادٍ يبلغ الخدمة دون البوّابة يختار مستأجره.
    الآن: تلميح استعلام لا يطابق المستأجر الموثَّق — أو بلا مستأجر موثَّق — ⇒ ``403``.
    """
    verified = _clean(request.headers.get("X-Tenant-Id")) or verified_token_tenant(request)
    for name in ("tid", "tenant_id"):
        hint = _clean(request.query_params.get(name))
        if hint is not None and hint != verified:
            raise HTTPException(403, f"{name} لا يطابق المستأجِر المُصادَق للطلب")
    return verified


_field_owner_cache: dict[str, tuple[str | None, float]] = {}
_FIELD_OWNER_TTL_OK = 300.0
_FIELD_OWNER_TTL_MISS = 15.0


async def field_owner(field_id: str) -> str | None:
    """Trusted field owner lookup with short TTL caching."""
    import time as _t

    now = _t.monotonic()
    hit = _field_owner_cache.get(field_id)
    if hit is not None and hit[1] > now:
        return hit[0]
    import db_persist

    owner = await db_persist.field_owner_tenant(field_id)
    ttl = _FIELD_OWNER_TTL_OK if owner else _FIELD_OWNER_TTL_MISS
    _field_owner_cache[field_id] = (owner, now + ttl)
    return owner


async def require_field_tenant(
    field_id: str,
    *,
    hide_existence: bool = False,
    layers: dict[str, dict],
    field_layers: dict[str, list[str]],
    logger,
    owner_lookup=None,
) -> None:
    """Authorize field ownership using DB as source of truth when available."""
    req_tenant = REQ_TENANT.get()
    import db_persist

    try:
        owner = await (owner_lookup or field_owner)(field_id)
    except db_persist.OwnerLookupUnavailable as e:
        raise HTTPException(503, "تعذّر إثبات ملكيّة الحقل — أعد المحاولة لاحقاً") from e

    if owner:
        if not req_tenant or owner != req_tenant:
            raise HTTPException(
                404 if hide_existence else 403,
                "الحقل غير موجود" if hide_existence else "الحقل لا يخصّ مستأجِرك",
            )
        kept: list[str] = []
        for lid in field_layers.get(field_id, []):
            lyr = layers.get(lid)
            cached_owner = lyr.get("tenant_id") if lyr else None
            if cached_owner and cached_owner != req_tenant:
                logger.warning(
                    "pruning stale field layer tenant cache field=%s layer=%s cached=%s request=%s",
                    field_id,
                    lid,
                    cached_owner,
                    req_tenant,
                )
                continue
            kept.append(lid)
        if kept != field_layers.get(field_id, []):
            field_layers[field_id] = kept
        return

    # G-H1: الحقل غير معروف لمصدر الملكيّة. كان هذا الفرع يمرّر الطلب ما لم تُثبت
    # الذاكرة مالكاً **آخر** — «لا دليل ⇒ مسموح» — فأيّ مستخدم مُصادَق يسمّي ``field_id``
    # غيرَ موجود يصيّر بلاطات CDSE على الحصّة المشتركة. الرفض بالرمز نفسه المُعاد لحقل
    # مستأجِرٍ آخر، كي لا يُميَّز «غير موجود» من «ليس لك».
    denied = HTTPException(
        404 if hide_existence else 403,
        "الحقل غير موجود" if hide_existence else "الحقل لا يخصّ مستأجِرك",
    )
    if _ownership_source_expected(db_persist):
        # القاعدة مُهيّأة (أو الإنتاج): مالكٌ غائب يعني حقلاً غير موجود ⇒ fail-closed.
        logger.warning("refusing field with no owner in fields table field=%s", field_id)
        raise denied

    # وضعٌ بلا قاعدة مقصود (تطوير/اختبار، خارج الإنتاج): لا مصدر ملكيّة أصلاً، فيبقى
    # دفاع الذاكرة وحده — طبقةٌ مخبّأة لمستأجِرٍ آخر ⇒ رفض.
    for lid in field_layers.get(field_id, []):
        lyr = layers.get(lid)
        cached_owner = lyr.get("tenant_id") if lyr else None
        if cached_owner and cached_owner != req_tenant:
            raise denied


_PRODUCTION_ENV_VARS = ("SAHOOL_ENV", "APP_ENV", "ENV", "ENVIRONMENT")


def _ownership_source_expected(db_module) -> bool:
    """هل يجب أن يُعرَف مالكُ كلّ حقل؟ نعم متى هُيّئت القاعدة، ودائماً في الإنتاج.

    الإنتاج بلا ``DATABASE_URL`` تهيئةٌ مكسورة لا «وضعٌ بلا قاعدة»: يُرفَض كلّ حقل غير
    مُثبَت الملكيّة بدل فتح البلاطات لكلّ مُصادَق (نفس قاعدة ``secret_guard.is_production``).
    """
    if getattr(db_module, "DATABASE_URL", ""):
        return True
    return any(os.getenv(v, "").strip().lower() == "production" for v in _PRODUCTION_ENV_VARS)


def require_layer_tenant(layer_id: str, *, layers: dict[str, dict]) -> None:
    """Fast in-memory authorization for layer ownership."""
    req_tenant = REQ_TENANT.get()
    lyr = layers.get(layer_id)
    owner = lyr.get("tenant_id") if lyr else None
    if owner and owner != req_tenant:
        raise HTTPException(403, "الطبقة لا تخصّ مستأجِرك")


async def require_layer_tenant_authorized(
    layer_id: str, *, layers: dict[str, dict], logger
) -> None:
    """Authorize layer ownership with DB as source of truth when available."""
    req_tenant = REQ_TENANT.get()
    try:
        import db_persist

        db_owner = await db_persist.layer_owner_tenant(layer_id)
    except db_persist.OwnerLookupUnavailable as e:
        raise HTTPException(503, "تعذّر إثبات ملكيّة الطبقة — أعد المحاولة لاحقاً") from e

    if db_owner:
        if not req_tenant:
            raise HTTPException(403, "مستأجر الطلب مطلوب لقراءة الطبقة")
        if db_owner != req_tenant:
            raise HTTPException(403, "الطبقة لا تخصّ مستأجِرك")
        lyr = layers.get(layer_id)
        if lyr and lyr.get("tenant_id") and lyr.get("tenant_id") != req_tenant:
            logger.warning(
                "correcting stale layer tenant cache layer=%s cached=%s db=%s",
                layer_id,
                lyr.get("tenant_id"),
                db_owner,
            )
            lyr["tenant_id"] = db_owner
        return

    require_layer_tenant(layer_id, layers=layers)
    lyr = layers.get(layer_id)
    owner = lyr.get("tenant_id") if lyr else None
    if owner and not req_tenant:
        raise HTTPException(403, "مستأجر الطلب مطلوب لقراءة الطبقة")
    if not owner and not req_tenant:
        raise HTTPException(403, "مستأجر الطلب مطلوب لقراءة الطبقة")


def authenticated_tenant(body_tenant: str | None) -> str | None:
    """المستأجِر المُصادَق من سياق الطلب (رأس البوّابة الموثوق) — جسم الطلب لا يتجاوزه أبداً.

    عزل صارم fail-closed (مراجعة P0-1): بنية «الهويّة الموثوقة بالبوّابة» (SEC-3) تجعل المستأجِر
    يُشتقّ حصراً من السياق المُصادَق (نفس ما تحقّق منه _require_field_tenant). ``body_tenant``
    مطابق ⇒ يُقبَل؛ مختلف ⇒ 403 — لا إنشاء run/item ولا تصدير تحليلات تحت مستأجِر يخالف
    المُصادَق عليه (النمط القديم «body-or-context» كان يسمح للجسم بتجاوز السياق المُصادَق).
    """
    context_tenant = REQ_TENANT.get()
    if body_tenant is not None and str(body_tenant) != str(context_tenant):
        raise HTTPException(403, "tenant_id في الجسم لا يطابق المستأجِر المُصادَق للطلب")
    return context_tenant


def job_owner_tenant(body_tenant: str | None) -> str | None:
    """The tenant a newly created job is bound to (P3-AUTH).

    The trusted request context (gateway ``X-Tenant-Id``) is what job reads are compared
    against; the request body is the fallback for a caller without that header. When both are
    present they must agree — the job is processed, persisted and batch-deduplicated under the
    body tenant (``indicator_batch_claim.batch_claim_key``), so binding it to a different header
    tenant would split owner from data and let a mismatched request take over another tenant's
    claim key. Mismatch ⇒ ``403`` (same contract as ``authenticated_tenant``).
    Call it before any claim or job write. ``None`` leaves the job unowned (no tenant context
    at all), i.e. service-token-only.
    """
    context = REQ_TENANT.get() or ""
    body = str(body_tenant).strip() if body_tenant else ""
    if context and body and body != context:
        raise HTTPException(403, "tenant_id في الجسم لا يطابق المستأجِر المُصادَق للطلب")
    return context or body or None


def require_job_tenant(job: dict) -> None:
    """Authorize a job status/result read against the job's bound tenant (P3-AUTH).

    The shared service token proves the caller is a SAHOOL service, not which tenant it
    acts for: without this check a job created for tenant A was readable with
    ``X-Tenant-Id: B``. A foreign or absent request tenant gets the same ``404`` as an
    unknown job, so job ids of another tenant cannot be probed. Jobs with no owner (created
    without any tenant context, or stored before owners were recorded) keep the previous
    service-token-only contract.
    """
    owner = str(job.get("tenant_id") or "").strip()
    if not owner:
        return
    if REQ_TENANT.get() != owner:
        raise HTTPException(404, "مهمّة غير موجودة")


def public_cog_url(cog_url: str | None) -> str | None:
    """Return cog_url only when a tile can actually be served from it.

    **The accept-set must stay inside the transport's accept-set.** This predicate
    decides whether a tile template is *advertised*; `fetch_registered_cog_tile`
    decides whether that same source may be *fetched*, and it requires `https`
    on the default port with no embedded credentials or fragment. When this
    function was the looser of the two — it accepted `http://` and any port — a
    layer carrying such a source passed here, TileJSON advertised its tiles, and
    every tile then returned `422 cog_tile_source_not_allowed`: an advertised
    template that cannot produce one pixel. Widening either side alone restores
    that split, so the agreement is measured, not restated
    (`test_every_advertised_source_is_one_the_transport_will_fetch`).
    """
    if not cog_url:
        return None
    low = cog_url.strip().lower()
    if not low.startswith("https://"):
        return None
    if any(h in low for h in ("sahool-", "minio", "localhost", "127.0.0.1", ":9000", ".internal")):
        return None
    try:
        parsed = urlparse(cog_url.strip())
    except ValueError:
        return None
    if parsed.username or parsed.password or parsed.fragment:
        return None
    try:
        if parsed.port not in (None, 443):
            return None
    except ValueError:  # malformed port — not a servable source
        return None
    return cog_url


def safe_raster_source(url: str | None, upload_dir: str, blocked_hosts: set[str]) -> str:
    """Validate a raster source before rasterio.open; blocks path traversal and SSRF."""
    if not url or not isinstance(url, str):
        raise HTTPException(400, "مصدر راستر غير صالح")
    if url.startswith("file://") or url.startswith("/"):
        raw = url[len("file://") :] if url.startswith("file://") else url
        path = os.path.realpath(raw)
        base = os.path.realpath(upload_dir)
        if path != base and not path.startswith(base + os.sep):
            raise HTTPException(400, "مسار ملفّ خارج المجلّد المسموح (traversal مرفوض)")
        if os.path.exists(path) and not os.path.isfile(path):
            # GDAL waits on a pipe for ever, and holds the worker of the job.
            raise HTTPException(400, "مصدر الراستر ليس ملفًّا")
        return path
    if url.startswith(("http://", "https://")):
        host = (urlparse(url).hostname or "").lower()
        if host in blocked_hosts:
            raise HTTPException(400, "مضيف محجوب (SSRF)")
        return url
    raise HTTPException(400, "مخطّط URL غير مدعوم لمصدر الراستر")


def assert_readable_size(src, *, what: str, ceiling: int) -> int:
    """يرفض راستراً أكبر من السقف **قبل** تخصيص أيّ مصفوفة. يُرجِع عدد بكسلات-النطاق.

    ``UNBOUNDED-RASTER-READ-ON-ARBITRARY-URL-01``. ``rasterio.open`` يعطي الأبعاد بلا
    قراءة بكسل واحد، فالفحص هنا مجّانيّ — بينما ``src.read()`` يخصّص
    ``width × height × count`` بايتاً دفعةً واحدة. و``safe_raster_source`` أعلاه يقبل
    **أيّ** رابط ``http(s)`` غير محجوب، فحجم المصدر ليس تحت سيطرة الخدمة.

    **الرفض المُعلَن أصدق من OOM صامت:** حاويةٌ تُقتَل بـSIGKILL لا تترك سبباً في أيّ
    سجلّ ولا في أيّ صفّ، بينما هذا يُسمّي الأبعاد والسقف ويقول ماذا يفعل المُستدعي.
    """
    band_pixels = int(src.width) * int(src.height) * int(src.count)
    if band_pixels > int(ceiling):
        raise HTTPException(
            413,
            f"راستر أكبر من سقف القراءة ({what}): "
            f"{src.width}×{src.height}×{src.count} = {band_pixels:,} بكسل-نطاق "
            f"> {int(ceiling):,}. قُصّ المصدر، أو ارفع RASTER_MAX_READ_BAND_PIXELS بوعي.",
        )
    return band_pixels


def require_service_token(x_agent_token: str | None, agent_token: str | None = None) -> None:
    """Service-to-service authentication for write/storage endpoints.

    ``agent_token`` اختياريّ: غيابُه يعني «التوكن المضبوط للخدمة» (`raster_settings.AGENT_TOKEN`
    يُقرأ عند النداء لا عند الاستيراد، فتراه الاختبارات والتهيئة المتأخّرة). كان الوسيط
    إلزاميّاً بينما 14 نداءً في خمسة راوترات تمرّر الترويسة وحدَها — فكان كلُّ طلب على تلك
    النقاط يسقط بـTypeError (500) قبل أيّ تحقّق (التدقيق الموحَّد 2026-09-13، P0).
    """
    if agent_token is None:
        import raster_settings as _settings

        agent_token = _settings.AGENT_TOKEN
    if not agent_token:
        raise HTTPException(503, "SAHOOL_AGENT_TOKEN غير مضبوط — الرفع معطّل بأمان")
    # Compared as bytes: ``hmac.compare_digest`` on ``str`` raises TypeError for a non-ASCII
    # header value (a 500), where a wrong token must answer 401.
    if not hmac.compare_digest((x_agent_token or "").encode(), agent_token.encode()):
        raise HTTPException(401, "توكن خدمة غير صالح")
