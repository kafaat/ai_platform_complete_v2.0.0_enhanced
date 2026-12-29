"""
db_persist.py — حفظ أصول الراستر في قاعدة البيانات (best-effort).

يُدرج صفّاً في جدول raster_assets بعد كتابة COG، مع ضبط app.current_tenant
لعزل المستأجر (RLS). كلّ شيء مغلّف في try/except: غياب القاعدة (DATABASE_URL
غير مضبوط أو الجدول غير مُهاجَر بعد) لا يُفشل المعالجة.

⚠ الجدول raster_assets يُضاف بمهاجرة أخرى — نشير إليه، لا ننشئه.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import UTC as _UTC
from datetime import date as _date
from datetime import datetime as _datetime

logger = logging.getLogger("raster-service.db")

DATABASE_URL = os.getenv("DATABASE_URL", "")
ATOMIC_OUTBOX = os.getenv("RASTER_ATOMIC_OBSERVATION_OUTBOX", "").strip().lower() in {
    "1",
    "true",
    "on",
}


async def _queue_ready(conn, tenant, field, key, uri, provenance, indicator):
    import observation_transaction as outbox

    if isinstance(provenance, str):
        provenance = json.loads(provenance)
    provenance = provenance or {}
    payload = provenance.get(outbox.PROVENANCE_PAYLOAD_KEY)
    if (
        not isinstance(payload, dict)
        or not str(key or "").strip()
        or not str(uri or "").strip()
        or not str(indicator or "").strip()
        or payload.get("indicator") != str(indicator or "").strip().lower()
        or not tenant
        or payload.get("field_id") != field
        or payload.get("tenant_id") != str(tenant)
        or payload.get("product_identity_key") != key
        or payload.get("cog_uri") != uri
        or outbox.payload_sha256(payload) != provenance.get(outbox.PROVENANCE_DIGEST_KEY)
    ):
        raise ValueError("unbound raster observation")
    if await outbox.enqueue_in_transaction(conn, payload) is None:
        raise RuntimeError("observation not queued")


def _iso_date_or_none(value: object) -> _date | None:
    """Coerce an ISO date string (or date) to ``datetime.date`` for asyncpg DATE binds.

    asyncpg يطلب ``datetime.date`` لأيّ معامل/عمود من نوع DATE؛ تمرير نصّ خام إلى
    مُعامل مُستنتَج كـ``date`` (مثل ``$3::date``) يُفشل الترميز بـ«'str' object has no
    attribute 'toordinal'» ويُبتلَع كتحذير ⇒ لا صفوف. نطبّع هنا: نصّ ISO (أوّل 10
    محارف) ⇒ ``date``؛ ``date`` كما هو؛ فارغ/None/غير صالح (بما فيه "latest") ⇒ None.

    T4 (acq-provenance): الطابع الزمنيّ يُطبَّع إلى يوم UTC قبل أخذ التاريخ — قصّ أوّل 10
    محارف كان يُخزِّن ``2026-10-01T00:30:00+03:00`` تحت 1 أكتوبر ويومه بـUTC 30 سبتمبر.
    المنطق نفسه في ``raster_available_dates.utc_day`` (هذه الوحدة تُحمَّل منفردةً في
    اختبارات تُحمّلها بمسار الملفّ، فلا تستورد وحدات محلّيّة)؛ اختبار تكافؤ يحرس التطابق.
    """
    if value is None or value == "":
        return None
    if isinstance(value, _datetime):
        if value.tzinfo is not None:
            value = value.astimezone(_UTC)
        return value.date()
    if isinstance(value, _date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            if len(text) == 10:
                return _date.fromisoformat(text)
            instant = _datetime.fromisoformat(text)
        except ValueError:
            return None
        if instant.tzinfo is not None:
            instant = instant.astimezone(_UTC)
        return instant.date()
    return None


def _parse_quality_flags(raw: object) -> list:
    """Normalize index_quality_flags (jsonb text from asyncpg) to a list.

    asyncpg يعيد jsonb نصّاً (بلا codec مُسجَّل). None/فارغ ⇒ []؛ نصّ غير صالح ⇒ [].
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _valid_uuid_text(value: str | None) -> bool:
    """Validate UUID text before asyncpg binds it to UUID columns."""
    if not value or not str(value).strip():
        return False
    try:
        uuid.UUID(str(value))
        return True
    except Exception:
        return False


# معرّف الحقل القانونيّ في المنصّة نصّيّ (fld_<hex>) والعمود VARCHAR(50) لا UUID —
# فرضُ UUID عليه (تصليب 2026-06-26 الزائد) كان يُسقط حفظ raster_assets لكلّ حقل
# حقيقيّ بصمت (بلاغ 2026-07-04: «persist skipped: missing/invalid field_id='fld_…'»
# رغم نجاح المعالجة). نقبل محارف آمنة فقط وبطول العمود — UUID يطابق أيضاً.
_FIELD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,50}$")


def _valid_field_id_text(value: str | None) -> bool:
    """معرّف حقل نصّيّ آمن لعمود VARCHAR(50) (fld_* أو UUID) — لا فارغ/محارف غريبة."""
    return bool(value) and bool(_FIELD_ID_RE.fullmatch(str(value).strip()))


async def _connect():
    """يفتح اتّصالاً جديداً لكلّ عمليّة (لا pool مُخزَّن).

    FIX: تخزين pool واحد يكسر عبر حلقات الحدث — الإدراج يجري في حلقة
    asyncio.run الخاصّة بمهمّة الخلفية، والقراءة في حلقة الخادم؛ مشاركة pool
    مُقيَّد بحلقة ميّتة ⇒ 'another operation is in progress'. اتّصال قصير العمر
    لكلّ عمليّة (نادرة: الإدراج مرّة لكلّ معالجة، والقراءة مرّة لكلّ حقل بعد
    إعادة التشغيل) يتجنّب ذلك تماماً.
    """
    if not DATABASE_URL:
        return None
    try:
        import asyncpg
    except ImportError:
        return None
    try:
        return await asyncpg.connect(DATABASE_URL, statement_cache_size=0)
    except Exception as e:  # noqa: BLE001 — غياب القاعدة لا يُفشل المعالجة
        logger.warning("raster_assets connect unavailable: %s", type(e).__name__)
        return None


async def _hold_scene_product(conn, tenant_id, key) -> None:
    """One publication at a time decides which calibration of a scene is the shown one."""
    if key:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            json.dumps(["raster_scene_product", str(tenant_id or "").lower(), key]),
        )


async def _withdraw_other_calibrations(conn, tenant_id, field_id, own_key, key) -> None:
    """The scene has just been published on what one request declared of its pixels: products of
    the same scene on other declarations are shown no more. Published again, one comes back."""
    if key:
        await conn.execute(
            # The third and fourth forms are how a release before this one keyed the same product.
            """
            UPDATE raster_assets r SET asset_status = 'stale' FROM raster_assets own
            WHERE own.product_identity_key = $3 AND own.tenant_id IS NOT DISTINCT FROM $1::uuid
              AND r.tenant_id IS NOT DISTINCT FROM $1::uuid AND r.field_id = $2
              AND r.asset_status = 'ready' AND r.product_identity_key <> $3
              AND (r.product_identity_key = $4
                   OR r.provenance ->> 'undeclared_product_key' = $4
                   OR r.product_identity_key = own.provenance ->> 'undeclared_previous_key'
                   OR (r.product_identity_key = own.provenance ->> 'undeclared_legacy_key'
                       AND lower(r.provenance ->> 'provider') = lower(own.provenance ->> 'provider')))
            """,
            tenant_id,
            field_id,
            own_key,
            key,
        )


async def insert_raster_asset(
    *,
    field_id: str | None,
    tenant_id: str | None,
    scene_id: str | None,
    acquisition_date: str | None,
    satellite: str | None,
    index_name: str,
    cloud_pct: float | None,
    srid: int | None,
    cog_uri: str,
    bands: dict | list | None,
    nodata: float | None,
    footprint: dict | None,
    provenance: dict | None,
    valid_pixel_ratio: float | None = None,
    coverage_ratio: float | None = None,
    index_quality_flags: list | None = None,
    processing_job_id: str | None = None,
    quality_score: float | None = None,
    aoi_cloud_pct: float | None = None,
    cloud_mask_sources: list | None = None,
    geometry_revision: int | None = None,
    asset_status: str = "ready",
    product_identity_key: str | None = None,
    legacy_product_identity_key: str | None = None,
    previous_product_identity_key: str | None = None,
    algorithm_version: str | None = None,
    qa_mask_version: str | None = None,
    field_geometry_hash: str | None = None,
) -> bool:
    """يُدرج صفّاً في raster_assets (best-effort). يُرجِع True عند النجاح.

    يضبط app.current_tenant عبر set_config قبل الإدراج (RLS). أيّ خطأ
    (لا قاعدة / لا جدول / لا شبكة) يُبتلع بصدق ويُرجِع False دون رمي.
    """
    if not _valid_field_id_text(field_id):
        logger.warning("raster_assets insert skipped: missing/invalid field_id=%r", field_id)
        return False
    if tenant_id is not None and str(tenant_id).strip() and not _valid_uuid_text(tenant_id):
        logger.warning("raster_assets insert skipped: invalid tenant_id=%r", tenant_id)
        return False

    # New rows may not carry another parcel's observation envelope. A writer
    # without a canonical observation is still allowed to retain the asset.
    if provenance and "observation_payload" in provenance:
        payload = provenance["observation_payload"]
        if (
            not isinstance(payload, dict)
            or payload.get("field_id") != field_id
            or payload.get("tenant_id") != str(tenant_id)
        ):
            logger.warning("raster_assets skipped: observation ownership mismatch")
            return False

    # An all-masked COG is a retained processing artifact, not an observation.
    # Keep the asset/provenance for diagnosis, but never publish it as ready.
    # ``pending`` too: a staged row must not be promotable to ready later.
    if valid_pixel_ratio is not None and valid_pixel_ratio <= 0:
        index_quality_flags = list(dict.fromkeys([*(index_quality_flags or []), "no_valid_pixels"]))
        quality_score = 0.0
        if asset_status in ("ready", "pending"):
            asset_status = "failed"

    conn = await _connect()
    if conn is None:
        return False

    footprint_geojson = json.dumps(footprint) if footprint else None
    bands_json = json.dumps(bands) if bands is not None else None
    provenance_json = json.dumps(provenance) if provenance else None
    # v131 (v62.3-B): أعمدة جودة الصور. القيم غياب ⇒ NULL (لا نخترع 0). القيد
    # chk_raster_quality_ratios يحرس 0..1 فيزيائيّاً؛ القائمة تُخزَّن jsonb.
    flags_json = json.dumps(index_quality_flags) if index_quality_flags is not None else None
    # v105 (v4-audit): أعمدة الجودة كانت تُنشأ في المخطّط لكن لا تُكتب أبداً ⇒ ترتيب
    # fetch_latest_asset حسب quality_score كان بلا أثر (كلّها NULL). نملؤها الآن من stats.
    mask_sources_json = json.dumps(cloud_mask_sources) if cloud_mask_sources is not None else None
    # asyncpg يطلب datetime.date لعمود DATE (تمرير نصّ ⇒ 'str' has no attribute
    # 'toordinal'). التطبيع المشترك عبر _iso_date_or_none (نفس المسار في fetch_latest_asset).
    acq_date = _iso_date_or_none(acquisition_date)

    # v142/v145: idempotency على مستوى «المنتَج» لا مسار COG. ON CONFLICT على الفهرس
    # الفريد الجزئيّ (tenant/field/index/date/scene) — بلا cog_uri (v8-F6/v9-F8): مسار
    # COG عشوائيّ ({indicator}_{uuid}.tif) كان يُفلِت الفهرس فيُدرَج صفّ مكرّر لنفس المنتَج.
    # الآن cog_uri قيمة قابلة للتحديث (يشير الصفّ الوحيد إلى أحدث COG) لا جزء من الهويّة.
    sql = """
        INSERT INTO raster_assets (
            field_id, tenant_id, scene_id, acquisition_date, satellite,
            index_name, cloud_pct, srid, cog_uri, bands, nodata,
            footprint, provenance,
            valid_pixel_ratio, coverage_ratio, index_quality_flags,
            processing_job_id, quality_score, aoi_cloud_pct, cloud_mask_sources,
            geometry_revision, asset_status,
            product_identity_key, algorithm_version, qa_mask_version, field_geometry_hash
        ) VALUES (
            $1, $2, $3, $4, $5,
            $6, $7, $8, $9, $10::jsonb, $11,
            CASE WHEN $12::text IS NULL THEN NULL
                 ELSE ST_SetSRID(ST_GeomFromGeoJSON($12), 4326) END,
            $13::jsonb,
            $14, $15, COALESCE($16::jsonb, '[]'::jsonb),
            $17, $18, $19, COALESCE($20::jsonb, '[]'::jsonb),
            $21, $22,
            $23, $24, $25, $26
        )
        ON CONFLICT (product_identity_key)
        WHERE product_identity_key IS NOT NULL
        DO UPDATE SET
            cog_uri = EXCLUDED.cog_uri,
            satellite = EXCLUDED.satellite,
            cloud_pct = EXCLUDED.cloud_pct,
            bands = EXCLUDED.bands,
            provenance = EXCLUDED.provenance,
            valid_pixel_ratio = EXCLUDED.valid_pixel_ratio,
            coverage_ratio = EXCLUDED.coverage_ratio,
            index_quality_flags = EXCLUDED.index_quality_flags,
            processing_job_id = COALESCE(EXCLUDED.processing_job_id, raster_assets.processing_job_id),
            quality_score = EXCLUDED.quality_score,
            aoi_cloud_pct = EXCLUDED.aoi_cloud_pct,
            cloud_mask_sources = EXCLUDED.cloud_mask_sources,
            geometry_revision = COALESCE(EXCLUDED.geometry_revision, raster_assets.geometry_revision),
            asset_status = EXCLUDED.asset_status,
            algorithm_version = EXCLUDED.algorithm_version,
            qa_mask_version = EXCLUDED.qa_mask_version,
            field_geometry_hash = EXCLUDED.field_geometry_hash
        WHERE raster_assets.field_id = EXCLUDED.field_id
          AND lower(btrim(raster_assets.index_name)) = lower(btrim(EXCLUDED.index_name))
          AND raster_assets.tenant_id IS NOT DISTINCT FROM EXCLUDED.tenant_id
    """
    try:
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        undeclared_key = (provenance or {}).get("undeclared_product_key")
        async with conn.transaction():
            await _hold_scene_product(conn, tenant_id, undeclared_key)
            if product_identity_key and any(
                k and k != product_identity_key
                for k in (previous_product_identity_key, legacy_product_identity_key)
            ):
                # Two writers may simultaneously see the same legacy row. Serialize
                # key promotion + upsert and publish neither change until both succeed.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", product_identity_key
                )
                await conn.execute(
                    """
                    UPDATE raster_assets SET product_identity_key=$1
                    WHERE id = (
                        SELECT r.id FROM raster_assets r
                        WHERE r.tenant_id IS NOT DISTINCT FROM $4::uuid AND r.field_id=$5
                          AND (r.product_identity_key=$2 OR (
                              r.product_identity_key=$3 AND $6::text IS NOT NULL
                              AND lower(r.provenance->>'provider')=lower($6)
                          ))
                          AND r.product_identity_key<>$1
                          AND NOT EXISTS (SELECT 1 FROM raster_assets current
                                          WHERE current.product_identity_key=$1)
                        ORDER BY (r.product_identity_key=$2) DESC NULLS LAST, r.id
                        LIMIT 1
                    )
                    """,
                    product_identity_key,
                    previous_product_identity_key,
                    legacy_product_identity_key,
                    tenant_id,
                    field_id,
                    (provenance or {}).get("provider"),
                )
            result = await conn.execute(
                sql,
                field_id,
                tenant_id,
                scene_id,
                acq_date,
                satellite,
                index_name,
                cloud_pct,
                srid,
                cog_uri,
                bands_json,
                nodata,
                footprint_geojson,
                provenance_json,
                valid_pixel_ratio,
                coverage_ratio,
                flags_json,
                processing_job_id,
                quality_score,
                aoi_cloud_pct,
                mask_sources_json,
                geometry_revision,
                asset_status,
                product_identity_key,
                algorithm_version,
                qa_mask_version,
                field_geometry_hash,
            )
            if asset_status == "ready" and result == "INSERT 0 1":
                await _withdraw_other_calibrations(
                    conn, tenant_id, field_id, product_identity_key, undeclared_key
                )
            if ATOMIC_OUTBOX and asset_status == "ready" and result == "INSERT 0 1":
                await _queue_ready(
                    conn,
                    tenant_id,
                    field_id,
                    product_identity_key,
                    cog_uri,
                    provenance_json,
                    index_name,
                )
        return result == "INSERT 0 1"
    except Exception as e:  # noqa: BLE001 — صدق: لا نُفشل المعالجة لغياب القاعدة
        logger.warning("raster_assets insert skipped: %s", e)
        return False
    finally:
        await conn.close()


async def set_raster_asset_status(
    *,
    tenant_id: str | None,
    product_identity_key: str,
    cog_uri: str,
    status: str,
) -> bool:
    """ينقل صفّ أصلٍ مُرحَّل (``pending``) إلى ``ready`` أو ``failed`` — خطوة بوّابة النشر.

    ``persist_raster_asset`` يُدرج الأصل ``pending`` (غير مرئيّ لكلّ قارئ يطلب
    ``asset_status = 'ready'``) ثمّ يسجّله في كتالوج ``raster_registry``، ولا يُرقّيه إلى
    ``ready`` إلّا بعد نجاح الكتالوج (P2-PUB-3). الشرط على ``cog_uri`` و``pending`` يمنع
    ترقية صفٍّ كتبه منتِجٌ آخر بعدنا أو صفٍّ خُفِّض إلى ``failed`` (كلّه مقنَّع). يُرجِع True
    فقط إن تغيّر صفّ فعلاً؛ أيّ خطأ يُبتلع ويُرجِع False (لا يرمي).
    """
    if status not in ("ready", "failed") or not product_identity_key or not cog_uri:
        return False
    conn = await _connect()
    if conn is None:
        return False
    try:
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        update = (
            "UPDATE raster_assets SET asset_status = $1 "
            "WHERE product_identity_key = $2 AND cog_uri = $3 AND asset_status = 'pending'"
        )
        if status == "ready":
            async with conn.transaction():
                undeclared_key = await conn.fetchval(
                    "SELECT provenance ->> 'undeclared_product_key' FROM raster_assets "
                    "WHERE product_identity_key = $1 AND tenant_id IS NOT DISTINCT FROM $2::uuid",
                    product_identity_key,
                    tenant_id,
                )
                await _hold_scene_product(conn, tenant_id, undeclared_key)
                row = await conn.fetchrow(
                    update + " AND tenant_id IS NOT DISTINCT FROM $4::uuid"
                    " RETURNING field_id, provenance, index_name",
                    status,
                    product_identity_key,
                    cog_uri,
                    tenant_id,
                )
                if row is None:
                    return False
                await _withdraw_other_calibrations(
                    conn, tenant_id, row["field_id"], product_identity_key, undeclared_key
                )
                if ATOMIC_OUTBOX:
                    await _queue_ready(
                        conn,
                        tenant_id,
                        row["field_id"],
                        product_identity_key,
                        cog_uri,
                        row["provenance"],
                        row["index_name"],
                    )
            return True
        result = await conn.execute(update, status, product_identity_key, cog_uri)
        return str(result or "").rsplit(" ", 1)[-1] not in ("", "0")
    except Exception as e:  # noqa: BLE001 — صدق: الفشل يُبلَّغ False لا يرمي
        logger.warning("raster_assets status %s skipped: %s", status, e)
        return False
    finally:
        await conn.close()


def _clamp_score_0_100(value) -> int | None:
    """يحوّل درجة جودة إلى int في [0,100] (قيد raster_registry/stac_item_registry).
    يقبل 0..1 (يضربها 100) أو 0..100 كما هي. None/غير رقميّ ⇒ None (لا اختراع)."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if 0.0 <= v <= 1.0:
        v *= 100.0
    return max(0, min(100, int(round(v))))


async def insert_raster_registry_entry(
    *,
    tenant_id: str | None,
    field_id: str | None,
    scene_id: str | None,
    product_date: str | None,
    index_type: str,
    cog_url: str,
    cloud_pct: float | None,
    quality_score: int | None,
    resolution_m: float | None = None,
    bbox: list | dict | None = None,
    bands: dict | list | None = None,
    metadata: dict | None = None,
) -> bool:
    """يجسر أصل راستر مُنتَج إلى كتالوج ``raster_registry`` (v114) — سدّ FINDING-008.

    raster_registry كان يكتبه فقط مسار REST يدويّ (/cog-registry)؛ الأنبوب لم يملأه ⇒
    كتالوج GIS فارغ. نكتب صفّاً مُقابِلاً عند كلّ أصل ناجح. best-effort (لا يُفشل المعالجة).
    RLS أصرم هنا (FORCE + WITH CHECK): نضبط app.current_tenant قبل الإدراج فيطابق tenant_id.

    D1: الكتابةُ نفسُها صارت في ``upsert_raster_registry_entry`` (تُعيد الصفّ) كي يخدم
    المسارَ الداخليّ وأمرَ الكتابة المملوك (``POST /v1/registry/cogs``) استعلامٌ واحد."""
    row = await upsert_raster_registry_entry(
        tenant_id=tenant_id,
        field_id=field_id,
        scene_id=scene_id,
        product_date=product_date,
        index_type=index_type,
        cog_url=cog_url,
        cloud_pct=cloud_pct,
        quality_score=quality_score,
        resolution_m=resolution_m,
        bbox=bbox,
        bands=bands,
        metadata=metadata,
    )
    return row is not None


def _jsonish_text(value: object) -> object:
    """asyncpg يُعيد jsonb نصّاً (بلا codec مُسجَّل) — نُعيده كائناً؛ نصٌّ غيرُ صالح يبقى كما هو."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


async def upsert_raster_registry_entry(
    *,
    tenant_id: str | None,
    field_id: str | None,
    scene_id: str | None,
    product_date: str | None,
    index_type: str,
    cog_url: str,
    cloud_pct: float | None,
    quality_score: int | None,
    resolution_m: float | None = None,
    bbox: list | dict | None = None,
    bands: dict | list | None = None,
    metadata: dict | None = None,
) -> dict | None:
    """يُدرج/يحدّث صفّاً في ``raster_registry`` ويُعيده — الكتابةُ الوحيدة للكتالوج (D1).

    ``raster_registry`` مملوكٌ لـ``raster-service`` (`docs/architecture/db_ownership.yml`)؛
    كانت المنصّة تكتبه مباشرةً من ``/cog-registry`` فصارت تُرسل أمرَ كتابةٍ مُصادَقاً إلى
    ``POST /v1/registry/cogs`` وهذه الدالّةُ تنفّذه. idempotent على مفتاح v114 الفريد
    ``(tenant_id, field_id, product_date, index_type, cog_url)``. RLS: ``app.current_tenant``
    يُضبط قبل الكتابة (FORCE + WITH CHECK) **و**``tenant_id`` يُمرَّر صراحةً في القيم.
    يُعيد ``None`` عند مُدخَلٍ غير صالح أو قاعدةٍ متعذّرة — لا يرمي."""
    if not _valid_field_id_text(field_id) or not (tenant_id and _valid_uuid_text(tenant_id)):
        return None
    if not product_date or not cog_url:
        return None
    # T4 (acq-provenance): يوم UTC نفسه الذي يُكتب في raster_assets.acquisition_date للأصل
    # ذاته (لا أوّل 10 محارف من طابع بإزاحة)؛ تاريخ غير صالح ⇒ لا كتابة.
    product_day = _iso_date_or_none(product_date)
    if product_day is None:
        return None
    conn = await _connect()
    if conn is None:
        return None
    bbox_json = json.dumps(bbox) if bbox is not None else None
    bands_json = json.dumps(bands) if bands is not None else None
    meta_json = json.dumps(metadata or {})
    sql = """
        INSERT INTO raster_registry (
            tenant_id, field_id, scene_id, product_date, index_type, cog_url,
            cloud_pct, quality_score, resolution_m, bbox, bands, metadata
        ) VALUES (
            $1::uuid, $2, $3, $4::text::date, $5, $6,
            $7, $8, $9, $10::jsonb, COALESCE($11::jsonb, '{}'::jsonb), $12::jsonb
        )
        ON CONFLICT (tenant_id, field_id, product_date, index_type, cog_url)
        DO UPDATE SET
            scene_id = EXCLUDED.scene_id,
            cloud_pct = EXCLUDED.cloud_pct,
            quality_score = EXCLUDED.quality_score,
            resolution_m = EXCLUDED.resolution_m,
            bbox = EXCLUDED.bbox,
            bands = EXCLUDED.bands,
            metadata = raster_registry.metadata || EXCLUDED.metadata
        RETURNING id::text AS id, tenant_id::text AS tenant_id, field_id, scene_id,
                  product_date::text AS product_date, index_type, cog_url,
                  cloud_pct::float8 AS cloud_pct, quality_score,
                  resolution_m::float8 AS resolution_m,
                  bbox::text AS bbox, bands::text AS bands, metadata::text AS metadata,
                  created_at::text AS created_at
    """
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant_id))
        row = await conn.fetchrow(
            sql,
            str(tenant_id),
            field_id,
            scene_id,
            product_day.isoformat(),
            index_type,
            cog_url,
            cloud_pct,
            _clamp_score_0_100(quality_score),
            resolution_m,
            bbox_json,
            bands_json,
            meta_json,
        )
        if row is None:
            return None
        out = dict(row)
        for key in ("bbox", "bands", "metadata"):
            out[key] = _jsonish_text(out.get(key))
        return out
    except Exception as e:  # noqa: BLE001 — الكتالوج best-effort لا يُفشل المعالجة
        logger.warning("raster_registry bridge skipped: %s", e)
        return None
    finally:
        await conn.close()


# مفتاحُ طلب الإبطال: محارفُ آمنة بطول محدود (يُخزَّن في metadata->>'request_id').
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

# مفاتيحُ حالة ``cache_invalidation_worker`` في ``metadata`` نفسِه (إجارة/محاولات/مهلة/نتيجة):
# يكتبها العامل وحده. مُستدعٍ يكتبها يُفشل الصفَّ بلا عمل (محاولاتٌ مستنفَدة) أو يُخفيه
# (مهلةٌ بعيدة) أو يُزيّف سجلَّه — فتُسقَط من مُدخَله هنا. نسخةُ ``WORKER_METADATA_KEYS``
# (لا استيراد: العاملُ يجرّ asyncpg وكاشَ البلاطات إلى مسار الطلب)، ويقارنهما اختبار.
CACHE_INVALIDATION_WORKER_KEYS = frozenset(
    {"claim_attempts", "lease_until", "retry_after", "layer_evict", "last_error"}
)


def _valid_request_id_text(value: str | None) -> bool:
    return bool(value) and bool(_REQUEST_ID_RE.fullmatch(str(value)))


async def enqueue_cache_invalidation(
    *,
    tenant_id: str | None,
    field_id: str | None,
    reason: str,
    request_id: str,
    metadata: dict | None = None,
) -> dict | None:
    """يُدرج طلبَ إبطالٍ في ``raster_cache_invalidations`` — الكتابةُ المملوكة الوحيدة (D1).

    الجدولُ طابورٌ يملكه ``raster-service`` (v96؛ يستهلكه ``cache_invalidation_worker``).
    كانت المنصّة تُدرج فيه مباشرةً عند تغيّر هندسة الحقل (``mark_raster_cache_stale``)؛
    صارت تُرسل أمراً مُصادَقاً إلى ``POST /v1/fields/{field_id}/cache-invalidations`` وهذه
    الدالّةُ تنفّذه.

    **idempotent بمفتاح الطلب:** ``request_id`` يُخزَّن في ``metadata`` ويُقرأ به قبل
    الإدراج. طلبٌ مكرَّر (إعادةُ محاولة بعد مهلة، نشرٌ مزدوج) يُعيد الصفَّ القائم
    بـ``deduplicated=True`` ولا يُدرج ثانياً. **حدٌّ مُعلَن:** الفحصُ ثمّ الإدراجُ ليسا
    ذرّيَّين، فطلبان متزامنان بالمفتاح نفسِه قد يُدرجان صفَّين؛ فهرسٌ فريد جزئيّ على
    ``(tenant_id, field_id, (metadata->>'request_id'))`` يُغلق ذلك — وهو هجرةٌ على مسارٍ
    مجمَّد (GATE-01: ``migrations/MANIFEST.txt``) تحتاج تفويضَ المالك، فلم تُدرَج هنا.
    الكودُ جاهزٌ لها: ``UniqueViolation`` عند وجودها ⇒ إعادةُ قراءةٍ لا فشل.

    **العزل:** ``app.current_tenant`` يُضبط قبل أيّ عبارة (RLS FORCE + WITH CHECK)
    **و**المستأجِر مُسنَدٌ صراحةً في ``WHERE``/``VALUES`` — دفاعٌ عميق لا اعتمادٌ على
    السياسة وحدَها. يُعيد ``None`` عند مُدخَلٍ غير صالح أو قاعدةٍ متعذّرة — لا يرمي."""
    if not _valid_field_id_text(field_id) or not (tenant_id and _valid_uuid_text(tenant_id)):
        return None
    if not _valid_request_id_text(request_id) or not str(reason or "").strip():
        return None
    meta = dict(metadata or {})
    reserved = sorted(CACHE_INVALIDATION_WORKER_KEYS.intersection(meta))
    if reserved:
        logger.warning(
            "cache invalidation enqueue dropped worker-owned metadata keys (field=%s): %s",
            field_id,
            reserved,
        )
        for key in reserved:
            del meta[key]
    meta["request_id"] = str(request_id)
    lookup = """
        SELECT id, status, created_at::text AS created_at
        FROM raster_cache_invalidations
        WHERE tenant_id = $1::uuid AND field_id = $2
          AND metadata->>'request_id' = $3
        ORDER BY id
        LIMIT 1
    """
    insert = """
        INSERT INTO raster_cache_invalidations (tenant_id, field_id, reason, metadata)
        VALUES ($1::uuid, $2, $3, $4::jsonb)
        RETURNING id, status, created_at::text AS created_at
    """
    conn = await _connect()
    if conn is None:
        return None
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant_id))
        existing = await conn.fetchrow(lookup, str(tenant_id), field_id, str(request_id))
        if existing is not None:
            return {**dict(existing), "deduplicated": True}
        try:
            row = await conn.fetchrow(
                insert, str(tenant_id), field_id, str(reason).strip(), json.dumps(meta)
            )
        except Exception as e:  # noqa: BLE001 — إن وُجد فهرسٌ فريد لمفتاح الطلب فالسباقُ يحسمه
            if type(e).__name__ != "UniqueViolationError":
                raise
            row = None
        if row is not None:
            return {**dict(row), "deduplicated": False}
        raced = await conn.fetchrow(lookup, str(tenant_id), field_id, str(request_id))
        return {**dict(raced), "deduplicated": True} if raced is not None else None
    except Exception as e:  # noqa: BLE001 — غياب الجدول/القاعدة ⇒ None (النقطة تُرجِع 503)
        logger.warning("cache invalidation enqueue skipped (field=%s): %s", field_id, e)
        return None
    finally:
        await conn.close()


async def insert_stac_item(
    *,
    tenant_id: str | None,
    scene_id: str | None,
    collection: str,
    captured_at: str | None = None,
    bbox: list | dict | None = None,
    cloud_pct: float | None = None,
    quality_score: int | None = None,
    assets: dict | None = None,
    raw_item: dict | None = None,
) -> bool:
    """يستمرّ مشهد STAC مُختار في ``stac_item_registry`` (v114) — سدّ FINDING-009.

    الجدول كان بلا أيّ كاتب. نكتب المشهد عند اختياره في backfill. best-effort، RLS
    مضبوط بـapp.current_tenant قبل الإدراج."""
    if not (tenant_id and _valid_uuid_text(tenant_id)) or not scene_id:
        return False
    conn = await _connect()
    if conn is None:
        return False
    bbox_json = json.dumps(bbox) if bbox is not None else None
    assets_json = json.dumps(assets or {})
    raw_json = json.dumps(raw_item or {})
    sql = """
        INSERT INTO stac_item_registry (
            tenant_id, scene_id, collection, captured_at, bbox,
            cloud_pct, quality_score, assets, raw_item
        ) VALUES (
            $1::uuid, $2, $3, $4::text::timestamptz, $5::jsonb,
            $6, $7, COALESCE($8::jsonb, '{}'::jsonb), COALESCE($9::jsonb, '{}'::jsonb)
        )
        ON CONFLICT (tenant_id, scene_id)
        DO UPDATE SET
            collection = EXCLUDED.collection,
            captured_at = EXCLUDED.captured_at,
            bbox = EXCLUDED.bbox,
            cloud_pct = EXCLUDED.cloud_pct,
            quality_score = EXCLUDED.quality_score,
            assets = EXCLUDED.assets,
            raw_item = EXCLUDED.raw_item
    """
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant_id))
        await conn.execute(
            sql,
            str(tenant_id),
            scene_id,
            collection,
            captured_at if captured_at and len(captured_at.strip()) > 10 else None,
            bbox_json,
            cloud_pct,
            _clamp_score_0_100(quality_score),
            assets_json,
            raw_json,
        )
        return True
    except Exception as e:  # noqa: BLE001 — الكتالوج best-effort
        logger.warning("stac_item_registry persist skipped: %s", e)
        return False
    finally:
        await conn.close()


async def insert_backfill_run(
    *,
    tenant_id: str | None,
    field_id: str | None,
    preset: str | None,
    from_date: str | None,
    to_date: str | None,
    months: int | None,
    indices: list | None,
    max_cloud_pct: float | None,
    geometry_revision: int | None = None,
    clip_polygon_geojson: dict | None = None,
    apply_cloud_mask: bool = True,
    limit_per_month: int = 2,
    source: str = "sentinel-2",
    run_kind: str = "backfill",
    admission_plan: dict | None = None,
) -> int | None:
    """يُنشئ تشغيلة backfill (status='planned') ويُرجِع id — يمكّن الردّ الفوريّ بلا
    مسح STAC في مسار الطلب (v5-F1/F2). العامل يلتقطها لاحقاً. RLS: يضبط app.current_tenant.

    ``run_kind`` (v213): 'backfill' (الافتراض، مسح تاريخيّ) أو 'single_scene' (معالجة
    تاريخٍ واحد معروف — العامل يتخطّى الاكتشاف الشهريّ)."""
    if not _valid_field_id_text(field_id) or not (tenant_id and _valid_uuid_text(tenant_id)):
        return None
    if run_kind not in ("backfill", "single_scene"):
        run_kind = "backfill"
    conn = await _connect()
    if conn is None:
        return None
    sql = """
        INSERT INTO backfill_runs (
            tenant_id, field_id, preset, from_date, to_date, months, indices,
            max_cloud_pct, geometry_revision, clip_polygon_geojson, apply_cloud_mask,
            limit_per_month, source, run_kind, status, cdse_scene_plan
        ) VALUES (
            $1::uuid, $2, $3, $4::text::date, $5::text::date, $6, COALESCE($7::jsonb, '[]'::jsonb),
            $8, $9, $10::jsonb, $11, $12, $13, $14, 'planned', $15::jsonb
        )
        RETURNING id
    """
    from bootstrap_admission import BootstrapRefusal

    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant_id))
        run_id = await _submit_backfill_run(
            conn,
            sql,
            str(tenant_id),
            field_id,
            preset,
            from_date[:10] if isinstance(from_date, str) else from_date,
            to_date[:10] if isinstance(to_date, str) else to_date,
            months,
            json.dumps(indices or []),
            max_cloud_pct,
            geometry_revision,
            json.dumps(clip_polygon_geojson) if clip_polygon_geojson else None,
            apply_cloud_mask,
            int(limit_per_month),
            source,
            run_kind,
            json.dumps(admission_plan) if admission_plan else None,
        )
        return int(run_id) if run_id is not None else None
    except BootstrapRefusal:
        raise
    except Exception as e:  # noqa: BLE001 — غياب الجدول لا يُفشل الطلب (يسقط للمسار المتزامن)
        logger.warning("backfill_runs insert skipped: %s", e)
        return None
    finally:
        await conn.close()


async def get_backfill_run_status(run_id: int, tenant_id: str | None = None) -> dict | None:
    """حالة تشغيلة backfill + عدّادات عناصرها المجمَّعة (v10-F10).

    يُرجِع status/عدّادات التشغيلة + تجميع فعليّ لـbackfill_run_items (persisted/failed/
    skipped/processing) كي لا تبقى الواجهة تعرض «نجاحاً» بلا رؤية للتقدّم الحقيقيّ.
    None إن غاب الصفّ/الجدول/القاعدة. مُصفّى بالمستأجِر (WHERE + app.current_tenant).
    """
    conn = await _connect()
    if conn is None:
        return None
    try:
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        run = await conn.fetchrow(
            """
            SELECT id, field_id, preset, from_date, to_date, geometry_revision, status, months_scanned, scenes_selected, jobs_scheduled,
                   items_persisted, items_failed, items_skipped, error,
                   cdse_retry_attempts, cdse_retry_due_at::text AS retry_due_at,
                   cdse_retry_started_at::text AS retry_started_at,
                   created_at::text AS created_at, updated_at::text AS updated_at
            FROM backfill_runs
            WHERE id = $1 AND ($2::uuid IS NULL OR tenant_id = $2::uuid)
            """,
            int(run_id),
            str(tenant_id) if tenant_id else None,
        )
        if run is None:
            return None
        # تجميع حيّ لحالات العناصر (مصدر الحقيقة الفعليّ لا عدّادات التشغيلة وحدها).
        items = await conn.fetch(
            "SELECT status, count(*) AS n FROM backfill_run_items "
            "WHERE run_id = $1 GROUP BY status",
            int(run_id),
        )
        item_counts = {str(r["status"]): int(r["n"]) for r in items}
        # **أسباب العناصر الفاشلة — العمود الذي كان يُكتَب ولا يُقرأ.**
        #
        # `backfill_runs.error` أعلاه هو خطأ **التشغيلة**، وقد كان يُقرأ منذ `v144`.
        # أمّا `backfill_run_items.error` فعمودٌ آخر في جدولٍ آخر يحمل الاسم نفسه، ولم
        # يكن يختاره أيّ استعلام في الشجرة: التجميع أعلاه يعدّ الحالات ولا يقرأ السبب.
        # فكتابةُ السبب بلا هذا الاستعلام تُنتج ديناً صامتاً — عملٌ يُبذَل وأثرٌ لا يصل
        # إلى المُشغِّل، وهو العطل نفسه الذي يُصلحه هذا التغيير طبقةً أعلى.
        #
        # مسقوف بـ50: تشغيلةٌ بآلاف الإخفاقات تحمل أنماطاً معدودة، والسقف يمنع استجابةً
        # لا تُقرأ. و`failed_items_truncated` يقول ذلك صراحةً بدل قصٍّ صامت.
        failed = await conn.fetch(
            "SELECT id, scene_id, index_name, acquisition_date::text AS acquisition_date, "
            "error, processed_at::text AS processed_at "
            "FROM backfill_run_items WHERE run_id = $1 AND status = 'failed' "
            "ORDER BY id LIMIT 51",
            int(run_id),
        )
        out = dict(run)
        preset = out.pop("preset", None)
        out.pop("from_date", None)
        out.pop("to_date", None)
        if tenant_id and (preset or "").startswith("bootstrap:"):
            from bootstrap_admission import coverage

            out["bootstrap_key"] = preset.removeprefix("bootstrap:")
            if run["status"] in {"completed", "completed_with_errors"}:
                out["coverage"] = await coverage(conn, tenant_id, run)
        else:
            out.pop("geometry_revision", None)
        out["item_counts"] = item_counts
        out["failed_items"] = [dict(r) for r in failed[:50]]
        out["failed_items_truncated"] = len(failed) > 50
        return out
    except Exception as e:  # noqa: BLE001 — غياب الجدول لا يُفشل القراءة
        logger.warning("backfill_runs status fetch skipped (%s): %s", run_id, e)
        return None
    finally:
        await conn.close()


async def enqueue_single_scene_process(
    *,
    tenant_id: str | None,
    field_id: str | None,
    acquisition_date: str,
    index_name: str,
    scene_id: str,
    geometry_revision: int | None = None,
    clip_polygon_geojson: dict | None = None,
    max_cloud_pct: float = 60.0,
    apply_cloud_mask: bool = True,
    provider: str | None = None,
) -> dict | None:
    """يُجدوِل معالجة مشهد مفرد لتاريخ اختاره المستخدم بإعادة استعمال نموذج backfill (v213، V8-05 PR1-a).

    يفصل «اختيار التاريخ» عن «المعالجة»: النقطة تُنشئ تشغيلة ``run_kind='single_scene'``
    وعنصراً واحداً مُنشأً مسبقاً (queued)، ويعالجهما العامل لاتزامنيّاً. **لا جدول/آلة حالة
    جديدة** — نفس backfill_runs/backfill_run_items + مفتاح idempotency.

    الإرجاع (dict) أو None عند إدخال غير صالح/قاعدة متعذّرة:
      • status: 'already_ready' (أصلٌ جاهز موجود — لا تشغيلة) · 'in_progress' (عنصر قائم قيد
        المعالجة — يُعاد استعماله) · 'planned' (أُنشئت تشغيلة/عنصر جديد أو أُعيد ربط عنصر فاشل).
      • run_id / item_id: مُعرّفا التشغيلة/العنصر (None حين already_ready).
      • reused_existing_job: True حين لم تُجدوَل معالجة جديدة (جاهز مسبقاً أو عنصر حيّ قائم).

    fail-closed: لا اختلاق نجاح — العنصر يبقى 'queued' حتى يعالجه العامل فعليّاً.
    """
    if not _valid_field_id_text(field_id) or not (tenant_id and _valid_uuid_text(tenant_id)):
        return None
    scene_id = str(scene_id or "").strip()
    index_name = str(index_name or "").strip()
    acq = str(acquisition_date or "")[:10]
    if not scene_id or not index_name or len(acq) != 10:
        return None
    # PR1-b: المفتاح القانونيّ v2 عبر كائن القيمة الوحيد (يشمل processing_version من مسار
    # المعالجة القانونيّ لا من العميل) — مطابق تماماً لبناء العامل الجماعيّ.
    import sys
    from pathlib import Path as _Path

    _svc = str(_Path(__file__).resolve().parent)
    if _svc not in sys.path:
        sys.path.insert(0, _svc)
    import backfill_admission_policy as scan_policy
    import radiometry_containment
    from imagery_product_identity import ImageryProductIdentity, canonical_processing_version

    active_provider, stamp = await scan_policy.historical_selection()
    if provider is None:
        provider = active_provider
    if scene_id.lower().startswith("cdse:"):
        provider = "cdse"
    identity = ImageryProductIdentity.create(
        tenant_id=tenant_id,
        field_id=field_id,
        geometry_revision=geometry_revision,
        provider=provider,
        scene_id=scene_id,
        product=index_name,
        processing_version=canonical_processing_version(),
    )
    key = identity.to_canonical_key()
    conn = await _connect()
    if conn is None:
        if identity.provider == "cdse":
            return {
                "status": "scan_unavailable",
                **scan_policy.refusal("worker_status_unavailable"),
            }
        return None
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant_id))
        async with conn.transaction():
            # PR1-b dual-read: رحّل عنصراً قديماً مطابقاً (بلا processing_version) إلى المفتاح v2
            # مرّةً واحدةً عند إمكان إثبات التطابق دون غموض (single-write، لا إعادة كتابة جماعيّة).
            if identity.legacy_matches_baseline():
                await conn.execute(
                    "UPDATE backfill_run_items SET idempotency_key=$3 "
                    "WHERE tenant_id=$1::uuid AND idempotency_key=$2 "
                    "AND NOT EXISTS (SELECT 1 FROM backfill_run_items b2 "
                    "WHERE b2.tenant_id=$1::uuid AND b2.idempotency_key=$3)",
                    str(tenant_id),
                    identity.legacy_backfill_key(),
                    key,
                )
            # ١. preflight: أصلٌ جاهز **للمشهد نفسه** بنفس مراجعة الهندسة ⇒ لا معالجة جديدة.
            # مراجعة P1-1: يجب مطابقة scene_id (جزء من الهويّة القانونيّة) وإلّا أعاد أصلٌ لمشهدٍ
            # آخر في اليوم نفسه «already_ready» زوراً للمشهد المختار. هذا يطابق preflight العامل
            # (backfill_scan_worker يطابق scene_id أصلاً). provider ليس عموداً في raster_assets
            # فالمطابقة على scene_id (المُميِّز الفعليّ «يوم نفسه، مشهد مختلف»).
            # أصلٌ بلا حصّةٍ مقيسة من الحقل لا يُعتمَد أبداً (raster_indices_evidence)، فطلبُ شخصٍ
            # لمعالجته يُنفَّذ ولا يُجاب «جاهز». الصورةُ الملوّنة لا تُقرّر شيئاً فلا تحتاجها.
            stored = (
                "SELECT 1 FROM raster_assets WHERE tenant_id=$1::uuid AND field_id=$2 "
                "AND index_name=$3 AND acquisition_date=$4::text::date AND scene_id=$5 "
                "AND asset_status='ready' "
                "AND ($6::int IS NULL OR geometry_revision=$6::int) "
                "AND algorithm_version=$7::text"
            )
            asset = (
                str(tenant_id),
                field_id,
                index_name,
                acq,
                scene_id,
                geometry_revision,
                # أصلٌ جاهز حُسب بإصدار خوارزميّة آخر (أو بلا إصدار) ليس «جاهزاً» لهذه الهويّة،
                # كما في preflight العامل (backfill_scan_worker._ready_asset).
                identity.processing_version,
            )
            ready = await conn.fetchval(
                f"{stored} AND (index_name='truecolor' OR "
                "provenance #>> '{field_coverage,valid_pixel_ratio}' IS NOT NULL) LIMIT 1",
                *asset,
            )
            if ready:
                return {
                    "status": "already_ready",
                    "run_id": None,
                    "item_id": None,
                    "reused_existing_job": True,
                }
            # ٢. عنصر قائم بنفس المفتاح؟ إعادة استعمال حيّ (queued/processing) أو جاهز (persisted).
            existing = await conn.fetchrow(
                "SELECT id, run_id, status, error FROM backfill_run_items "
                "WHERE tenant_id=$1::uuid AND idempotency_key=$2 FOR UPDATE",
                str(tenant_id),
                key,
            )
            # فشلٌ دائم لنسخة المعالجة هذه (احتواء Element84→VRT): لا تشغيلة ولا إعادة صفّ —
            # المفتاح يحمل processing_version، فيُرفَع الحجب بنسخة معالجة جديدة لا بنقرة.
            # (مراجعة Copilot على #1135: هذا المسار كان يمسح الخطأ ويُعيد العنصر إلى queued.)
            if (
                existing is not None
                and str(existing["status"]) == "failed"
                and str(existing["error"] or "").startswith(radiometry_containment.ITEM_ERROR)
            ):
                return {
                    "status": radiometry_containment.RADIOMETRY_UNRESOLVED,
                    "run_id": int(existing["run_id"]) if existing["run_id"] is not None else None,
                    "item_id": int(existing["id"]),
                    "reused_existing_job": True,
                    "retryable": False,
                    "error": str(existing["error"]),
                }
            if identity.provider == "cdse" and active_provider != "cdse":
                return {"status": "scan_unavailable", **scan_policy.refusal("provider_changed")}
            if identity.provider == "cdse":
                refusal = await scan_policy.blocked(str(tenant_id), conn)
                if refusal:
                    return {"status": "scan_unavailable", **refusal}
            # A historical item may outlive its asset. Only the ready-asset lookup
            # above can prove a CDSE result exists at this revision and version.
            reusable = {"queued", "processing"}
            if identity.provider != "cdse" and not (
                existing is not None
                and str(existing["status"]) == "persisted"
                and await conn.fetchval(f"{stored} LIMIT 1", *asset)
            ):  # its asset is there without a share: processed again, as above
                reusable.add("persisted")
            if existing is not None and str(existing["status"]) in reusable:
                st = str(existing["status"])
                return {
                    "status": "already_ready" if st == "persisted" else "in_progress",
                    "run_id": int(existing["run_id"]) if existing["run_id"] is not None else None,
                    "item_id": int(existing["id"]),
                    "reused_existing_job": True,
                }
            # ٣. أنشئ تشغيلة single_scene (نافذة يوم واحد؛ العامل يحلّ المشهد المعروف بلا اكتشاف).
            run_id = await conn.fetchval(
                """
                INSERT INTO backfill_runs (
                    tenant_id, field_id, preset, from_date, to_date, months, indices,
                    max_cloud_pct, geometry_revision, clip_polygon_geojson, apply_cloud_mask,
                    limit_per_month, source, run_kind, status, cdse_scene_plan
                ) VALUES (
                    $1::uuid, $2, 'single_scene', $3::text::date, $3::text::date, 1,
                    COALESCE($4::jsonb, '[]'::jsonb), $5, $6, $7::jsonb, $8, 1, 'sentinel-2',
                    'single_scene', 'planned', $9::jsonb
                )
                RETURNING id
                """,
                str(tenant_id),
                field_id,
                acq,
                json.dumps([index_name]),
                max_cloud_pct,
                geometry_revision,
                json.dumps(clip_polygon_geojson) if clip_polygon_geojson else None,
                apply_cloud_mask,
                json.dumps(scan_policy.pending_catalog(identity.provider, stamp))
                if identity.provider in {"cdse", "element84"}
                else None,
            )
            if run_id is None:
                return None
            # ٤. أعِد ربط عنصر فاشل/متخطّى سابقاً بالتشغيلة الجديدة، أو أنشئ عنصراً جديداً.
            if existing is not None:  # status ∈ (skipped, failed) — إعادة محاولة صادقة
                item_id = await conn.fetchval(
                    "UPDATE backfill_run_items SET run_id=$1, status='queued', job_id=NULL, "
                    "error=NULL, processed_at=NULL WHERE tenant_id=$2::uuid AND idempotency_key=$3 "
                    "AND (error IS NULL OR NOT starts_with(error, $4)) "
                    "RETURNING id",
                    int(run_id),
                    str(tenant_id),
                    key,
                    radiometry_containment.ITEM_ERROR,
                )
                if item_id is None:
                    # لم يُعَد الصفّ: العنصر صار فشلاً دائماً بين القراءة والتحديث. تشغيلتنا يتيمة
                    # (P1-2) فتُحذف، والنتيجة غيرُ قابلة لإعادة المحاولة — لا «planned» بلا عنصر.
                    await conn.execute(
                        "DELETE FROM backfill_runs WHERE id=$1 AND run_kind='single_scene' "
                        "AND NOT EXISTS (SELECT 1 FROM backfill_run_items WHERE run_id=$1)",
                        int(run_id),
                    )
                    return {
                        "status": radiometry_containment.RADIOMETRY_UNRESOLVED,
                        "run_id": None,
                        "item_id": int(existing["id"]),
                        "reused_existing_job": True,
                        "retryable": False,
                        "error": radiometry_containment.ITEM_ERROR,
                    }
            else:
                item_id = await conn.fetchval(
                    """
                    INSERT INTO backfill_run_items (
                        run_id, tenant_id, field_id, scene_id, index_name, acquisition_date,
                        provider, idempotency_key, status
                    ) VALUES ($1, $2::uuid, $3, $4, $5, $6::text::date, $7, $8, 'queued')
                    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                    RETURNING id
                    """,
                    int(run_id),
                    str(tenant_id),
                    field_id,
                    scene_id,
                    index_name,
                    acq,
                    provider,
                    key,
                )
                if item_id is None:
                    # سباق نادر: أُدرِج العنصر بين SELECT وINSERT (ON CONFLICT DO NOTHING).
                    # مراجعة P1-2: التشغيلة التي أنشأناها للتوّ صارت **يتيمة** (بلا عناصر) لأنّ عنصر
                    # الفائز مرتبط بتشغيلته. احذف تشغيلتنا اليتيمة قبل إعادة عنصر الفائز — لا صفوف
                    # planned بلا عناصر، لا إحصاءات مُضلِّلة، لا التقاط العامل لتشغيلة فارغة.
                    await conn.execute(
                        "DELETE FROM backfill_runs WHERE id=$1 AND run_kind='single_scene' "
                        "AND NOT EXISTS (SELECT 1 FROM backfill_run_items WHERE run_id=$1)",
                        int(run_id),
                    )
                    race = await conn.fetchrow(
                        "SELECT id, run_id FROM backfill_run_items "
                        "WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                        str(tenant_id),
                        key,
                    )
                    if race is not None:
                        return {
                            "status": "in_progress",
                            "run_id": int(race["run_id"]) if race["run_id"] is not None else None,
                            "item_id": int(race["id"]),
                            "reused_existing_job": True,
                        }
                    return None
            return {
                "status": "planned",
                "run_id": int(run_id),
                "item_id": int(item_id) if item_id is not None else None,
                "reused_existing_job": False,
            }
    except Exception as e:  # noqa: BLE001 — غياب الجدول/القاعدة ⇒ None (النقطة تُرجِع 503)
        logger.warning("single_scene enqueue skipped (field=%s): %s", field_id, e)
        return None
    finally:
        await conn.close()


async def confirm_asset_versions(reads, *, display_prior=None):
    """Use one new snapshot for every selected day, with the same ranking as fetch_latest_asset."""
    from ndvi_revision import serveable_sql
    from raster_read_pool import connect as connect_read

    tenant = reads[0][0]["tenant_id"]
    if not tenant or any(layer["tenant_id"] != tenant for layer, _ in reads):
        raise ConnectionError("raster_scope_changed")
    query = """
        SELECT asked.n, chosen.id, chosen.row_version
          FROM unnest($2::text[], $3::text[], $4::date[]) WITH ORDINALITY AS asked(fid,idx,day,n)
          LEFT JOIN LATERAL (
              SELECT a.id, a.xmin::text AS row_version
                FROM raster_assets a
               WHERE a.tenant_id = $1::uuid AND a.field_id = asked.fid AND a.index_name = asked.idx
                 AND (asked.day IS NULL OR a.acquisition_date = asked.day)
                 AND a.asset_status = 'ready' AND NULLIF(a.cog_uri, '') IS NOT NULL
                 AND (a.valid_pixel_ratio IS NULL OR a.valid_pixel_ratio > 0)
                 AND /* applicable_ndvi_revision */
               ORDER BY a.acquisition_date DESC NULLS LAST, a.quality_score DESC NULLS LAST,
                 CASE WHEN a.cloud_pct BETWEEN 0 AND 100 THEN a.cloud_pct END ASC NULLS LAST,
                 a.created_at DESC, a.id DESC LIMIT 1
          ) chosen ON true /* displayed_row */ ORDER BY asked.n
    """.replace("/* applicable_ndvi_revision */", serveable_sql())
    extra = ()
    if display_prior is not None:
        # Only a single pixel may display a labelled predecessor. Its original row
        # must still be ready in the same snapshot that confirms the signed winner.
        if len(reads) != 1:
            raise ConnectionError("raster_scope_changed")
        extra = display_prior["_catalogue_version"]
        query = query.replace(
            "/* displayed_row */",
            """
            WHERE EXISTS (
                SELECT 1 FROM raster_assets p
                 WHERE p.tenant_id = $1::uuid AND p.field_id = asked.fid AND p.index_name = asked.idx
                   AND p.id = $5::bigint AND p.xmin::text = $6::text AND p.asset_status = 'ready'
            )""",
        )
    conn = await connect_read(DATABASE_URL, _connect)
    if conn is None:
        raise ConnectionError("raster_store_unavailable")
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant))
        rows = await conn.fetch(
            query,
            str(tenant),
            [layer["field_id"] for layer, _ in reads],
            [layer["index"] for layer, _ in reads],
            [None if day in (None, "", "latest") else _iso_date_or_none(day) for _, day in reads],
            *extra,
        )
    except Exception:  # noqa: BLE001 — no partial result if the store cannot confirm the set
        raise ConnectionError("raster_lookup_failed") from None
    finally:
        await conn.close()
    if [(r["id"], r["row_version"]) for r in rows] != [
        layer["_catalogue_version"] for layer, _ in reads
    ]:
        raise ConnectionError("raster_publication_changed")


async def fetch_latest_asset(
    field_id: str,
    index_name: str,
    date: str | None = None,
    tenant_id: str | None = None,
    asset_id: int | None = None,
    *,
    unreadable_signed_uri: str | None = None,
    confirm_absence: bool = False,
    required: bool = False,
) -> dict | None:
    """يقرأ أحدث COG مُخزَّن لحقل+مؤشّر من raster_assets (لإعادة ترطيب الذاكرة).

    هذا يسدّ ثغرة «persistence مكتوب لكن غير مقروء»: بعد إعادة تشغيل الخدمة أو
    على worker آخر، فهرس الطبقات في الذاكرة فارغ؛ نستعيد cog_uri + الحدود من
    القاعدة فيعمل عرض الشبكة/البلاطات على COG الموجود على القرص.

    يُرجِع dict {cog_url, index, acquisition_date, srid, bounds_4326} أو None.

    ``required``: كما في ``list_asset_dates``: قراءة لم تتمّ ترفع ``ConnectionError`` بدل None.
    """
    # asyncpg يستنتج نوع $3 كـdate من `$3::date` ⇒ يجب تمرير datetime.date لا نصّ
    # (نصّ ⇒ 'str' object has no attribute 'toordinal' ⇒ يُبتلَع ⇒ لا صفوف لتاريخ
    # تاريخيّ محدَّد ⇒ بلاطة شفّافة). 'latest'/فارغ ⇒ None (لا فلتر تاريخ ⇒ الأحدث).
    d = None if (date in (None, "", "latest")) else _iso_date_or_none(date)
    if d is None and date not in (None, "", "latest"):
        # T3 (acq-provenance): تاريخ صريح غير صالح كان يصير NULL في `$3::date IS NULL`
        # ⇒ يُختار **الأحدث** بدل التاريخ المطلوب. التاريخ الصريح صارم: لا أصل.
        logger.warning("raster_assets fetch: malformed explicit date rejected: %r", date)
        return None
    import observation_transaction
    from ndvi_revision import NoReadyNativeAsset, serveable_sql
    from raster_read_pool import connect as connect_read

    sql = """
        SELECT id, row_version, cog_uri, acquisition_date::text AS acq, srid, cloud_pct,
               valid_pixel_ratio, coverage_ratio, index_quality_flags::text AS quality_flags,
               provenance #>> '{stats,confidence}' AS confidence,
               provenance ->> 'data_available_at' AS data_available_at,
               provenance ->> 'spatial_sampling' AS spatial_sampling,
               CASE WHEN jsonb_typeof(provenance -> 'field_coverage') = 'object'
                    THEN provenance ->> 'field_coverage' END AS field_coverage,
               /* published_observation */ AS published_observation,
               provenance #>> '{stats,quality}' AS quality,
               provenance #> '{stats,cloud_mask_applied}' = 'true'::jsonb AS cloud_mask_applied,
               scene_id, field_geometry_hash, geometry_revision, asset_status, processing_job_id,
               quality_score, algorithm_version, qa_mask_version, created_at::text AS created_at,
               satellite = 'drone_orthomosaic' AS drone_image,
               ST_XMin(env) AS minx, ST_YMin(env) AS miny,
               ST_XMax(env) AS maxx, ST_YMax(env) AS maxy
        FROM (
            SELECT a.id, a.xmin::text AS row_version, cog_uri, acquisition_date, srid, cloud_pct,
                   valid_pixel_ratio, coverage_ratio, index_quality_flags,
                   provenance, scene_id, field_geometry_hash, geometry_revision, asset_status, processing_job_id,
                   quality_score, algorithm_version, qa_mask_version, created_at, satellite,
                   ST_Envelope(footprint) AS env
            FROM raster_assets a
            WHERE field_id = $1 AND index_name = $2
              AND ($3::date IS NULL OR acquisition_date = $3::date)
              AND ($5::bigint IS NULL OR id = $5)
              AND tenant_id = $4::uuid   -- فلتر مستأجِر صريح (دفاع عميق فوق RLS)؛ None ⇒ لا صفوف
              -- v9-F10/v11-F1: 'ready' حصراً — 'stale' (هندسة قديمة بعد تغيّر الحدود)
              -- لا يُقدَّم كصورة صالحة للخريطة. الاستعادة بإعادة معالجة تُنتج 'ready'.
              -- (يستفيد من idx_raster_assets_ready الجزئيّ WHERE asset_status='ready'.)
              AND NULLIF(cog_uri, '') IS NOT NULL
              AND /* applicable_ndvi_revision */
              AND asset_status = 'ready'
              AND (valid_pixel_ratio IS NULL OR valid_pixel_ratio > 0)
            -- أحدث تاريخ يفوز (دلالة latest)، ثمّ الأفضل جودةً (idx_raster_assets_quality_pick).
            ORDER BY acquisition_date DESC NULLS LAST,
                     quality_score DESC NULLS LAST,
                     CASE WHEN cloud_pct BETWEEN 0 AND 100 THEN cloud_pct END ASC NULLS LAST,
                     created_at DESC, id DESC
            LIMIT 1
        ) s
    """.replace(
        "/* applicable_ndvi_revision */",
        serveable_sql(pinned=True, exclude_missing=unreadable_signed_uri is not None),
    ).replace("/* published_observation */", observation_transaction.PUBLISHED_SQL)
    conn = await connect_read(DATABASE_URL, _connect)
    if conn is None:
        if required:
            raise ConnectionError("raster_store_unavailable")
        return None
    try:
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        args = [field_id, index_name, d, str(tenant_id) if tenant_id else None, asset_id]
        if unreadable_signed_uri is not None:
            args.append(unreadable_signed_uri)
        row = await conn.fetchrow(sql, *args)
        if not row or not row["cog_uri"]:
            if confirm_absence:
                raise NoReadyNativeAsset
            return None
        bounds = None
        if row["minx"] is not None:
            bounds = [row["minx"], row["miny"], row["maxx"], row["maxy"]]
        try:
            conf = float(row["confidence"]) if row["confidence"] is not None else None
        except (TypeError, ValueError):
            conf = None
        cloud_pct = float(row["cloud_pct"]) if row["cloud_pct"] is not None else None
        # v131 (v62.3-B): إشارات جودة الصور لمستهلكي المصب (v62.3-C).
        vpr = float(row["valid_pixel_ratio"]) if row["valid_pixel_ratio"] is not None else None
        cov = float(row["coverage_ratio"]) if row["coverage_ratio"] is not None else None
        flags = _parse_quality_flags(row["quality_flags"])
        spatial_sampling = _jsonish_text(row.get("spatial_sampling"))
        return {
            "cog_url": row["cog_uri"],
            "_catalogue_version": (row.get("id"), row.get("row_version")),
            "index": index_name,
            "acquisition_date": row["acq"],
            "srid": row["srid"],
            "bounds_4326": bounds,
            "cloud_pct": cloud_pct,
            # cloud_cover نسبة [0..1] (cloud_pct/100) كي يستهلكها المصب مباشرةً.
            "cloud_cover": (cloud_pct / 100.0) if cloud_pct is not None else None,
            "valid_pixel_ratio": vpr,
            "coverage_ratio": cov,
            "index_quality_flags": flags,
            "confidence": conf,
            "quality_score": row.get("quality_score"),
            "algorithm_version": row.get("algorithm_version"),
            # Old rows recorded the requested mask, not actual execution.
            "qa_mask_version": row.get("qa_mask_version") if row["cloud_mask_applied"] else None,
            "data_available_at": row.get("data_available_at"),
            "spatial_sampling": spatial_sampling if isinstance(spatial_sampling, dict) else None,
            "field_coverage": _jsonish_text(row.get("field_coverage")),
            "published_observation": observation_transaction.published(
                _jsonish_text(row.get("published_observation"))
            ),
            "drone_image": row.get("drone_image") is True,
            "created_at": row.get("created_at"),
            "quality": row["quality"],
            "cloud_mask_applied": row["cloud_mask_applied"],
            # v11-F4: نَسَب/هويّة الأصل — كي تحمل الطبقة المُعاد ترطيبها هذه الحقول
            # (field_id/geometry_revision/asset_status/scene_id/job) فيُميَّز ready/stale
            # ولا تعود شبكة بلا هويّة. field_id يُضيفه المُستدعي (معروف لديه).
            "scene_id": row["scene_id"],
            "geometry_revision": row["geometry_revision"],
            "field_geometry_hash": row.get("field_geometry_hash"),
            "asset_status": row["asset_status"],
            "processing_job_id": row["processing_job_id"],
        }
    except NoReadyNativeAsset:
        raise
    except Exception as e:  # noqa: BLE001 — غياب القاعدة/الجدول لا يُفشل القراءة
        if required:
            raise ConnectionError("raster_lookup_failed") from e
        logger.warning("raster_assets fetch skipped: %s", e)
        return None
    finally:
        await conn.close()


async def list_asset_dates(
    field_id: str,
    index_name: str,
    tenant_id: str | None = None,
    limit: int = 800,
    *,
    required: bool = False,
    since: str = "",
    before: str = "",
) -> list[str]:
    """List available acquisition dates for a field/index from raster_assets.

    ``since``/``before`` (ISO days, half open) narrow the archive before ``limit`` counts:
    counted first, the newest images of a long archive would push out the very days asked
    about, and a stored measurement would read as an image that does not exist.

    ``required``: a lookup that could not be made raises ``ConnectionError``. Without it the
    answer is an empty list, which a caller cannot tell from a field that has no imagery.

    Used by /v1/fields/{id}/timeseries when in-memory _field_layers is empty after
    restart. Returns ISO YYYY-MM-DD strings (ascending), tenant-filtered explicitly.

    السقف الافتراضيّ 800: سلسلة Sentinel-2 لسنتين ≈ 146 مروراً، ولـ3 سنوات ≈ 219،
    و5 سنوات ≈ 365 (قبل رفض الغيوم) — والحقل قد يحمل عدّة مؤشّرات. سقف 100 السابق كان
    يبتر أيّ backfill لسنتين+. والأهمّ: نأخذ الأحدث (DESC + LIMIT) لا الأقدم، لأنّ
    ASC+LIMIT كان يُبقي أقدم 100 تاريخ ويُسقط الأحدث — عكس المطلوب في شريط زمنيّ.
    نُرجِع النتيجة مفروزةً تصاعديّاً (يعتمد المُستدعي ترتيباً زمنيّاً).
    """
    # DESC + LIMIT ⇒ نحتفظ بأحدث `limit` تاريخاً؛ ثمّ نعكس للترتيب التصاعديّ.
    from ndvi_revision import serveable_sql

    sql = """
        SELECT acq FROM (
            SELECT DISTINCT acquisition_date::text AS acq, acquisition_date AS ad
            FROM raster_assets a
            WHERE field_id = $1 AND index_name = $2
              AND /* applicable_ndvi_revision */
              AND acquisition_date IS NOT NULL
              AND tenant_id = $3::uuid
              AND asset_status = 'ready'  -- v11-F1: الشريط الزمنيّ يعرض الجاهز فقط (لا stale)
              AND (valid_pixel_ratio IS NULL OR valid_pixel_ratio > 0)
              AND acquisition_date >= COALESCE(NULLIF($5::text, '')::date, '-infinity')
              AND acquisition_date < COALESCE(NULLIF($6::text, '')::date, 'infinity')
            ORDER BY ad DESC
            LIMIT $4
        ) recent
        ORDER BY ad ASC
    """.replace("/* applicable_ndvi_revision */", serveable_sql())
    from raster_read_pool import connect as connect_read

    conn = await connect_read(DATABASE_URL, _connect)
    if conn is None:
        if required:
            raise ConnectionError("raster_store_unavailable")
        return []
    try:
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        rows = await conn.fetch(
            sql,
            field_id,
            index_name,
            str(tenant_id) if tenant_id else None,
            int(limit),
            since,
            before,
        )
        return [str(r["acq"])[:10] for r in rows if r["acq"]]
    except Exception as e:  # noqa: BLE001 — absence of DB/table should not break maps
        if required:
            raise ConnectionError("raster_lookup_failed") from e
        logger.warning("raster_assets date list skipped: %s", e)
        return []
    finally:
        await conn.close()


async def has_unpublished_asset(
    field_id: str, index_name: str, *, tenant_id: str, since: str = "", before: str = ""
) -> bool:
    """Is an image with pixels waiting for its publication, or did that fail? Processing an image
    again writes over its ready row, so until it is published it reads as if there were none."""
    conn = await _connect()
    if conn is None:
        raise ConnectionError("raster_store_unavailable")
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant_id))
        return await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM raster_assets
                WHERE field_id = $1 AND index_name = $2 AND tenant_id = $3::uuid
                  AND asset_status IN ('pending', 'failed') AND cog_uri IS NOT NULL
                  AND (valid_pixel_ratio IS NULL OR valid_pixel_ratio > 0)
                  AND acquisition_date >= COALESCE(NULLIF($4::text, '')::date, '-infinity')
                  AND acquisition_date < COALESCE(NULLIF($5::text, '')::date, 'infinity'))
            """,
            field_id,
            index_name,
            str(tenant_id),
            since,
            before,
        )
    except Exception as e:
        raise ConnectionError("raster_lookup_failed") from e
    finally:
        await conn.close()


async def list_available_asset_dates(
    field_id: str,
    tenant_id: str | None = None,
    indices: list[str] | None = None,
    limit: int = 100,
    *,
    required: bool = False,
) -> list[dict]:
    """List distinct persisted COG dates for a field, optionally restricted by indices.

    Returns rows with date, index_name, cloud_pct, scene_id and has_cog. This is
    deliberately tenant-filtered both by explicit WHERE and by app.current_tenant.
    With required=True an unavailable catalogue must never look like an empty one.
    """
    conn = await _connect()
    if conn is None:
        if required:
            raise ConnectionError("raster_store_unavailable")
        return []
    # الحدّ يُطبَّق على التواريخ المميَّزة (CTE) لا على صفوف (تاريخ×مؤشّر): مع N مؤشّرات
    # كان LIMIT على الصفوف يعيد ~limit/N تاريخاً فيبتر خطّ السنتين (v3-Finding-1).
    # ثمّ DISTINCT ON ينتقي صفّاً واحداً متماسكاً لكلّ (تاريخ، مؤشّر) بدل خلط
    # MIN(cloud_pct) مع MIN(scene_id) من صفَّين مختلفَين (v3-Finding-4): نفضّل صفّاً
    # يملك COG (has_cog محفوظ) ثمّ الأفضل جودةً — فيعود scene_id/cloud_pct/has_cog من نفس السطر.
    from ndvi_revision import serveable_sql

    sql = """
        WITH recent_dates AS (
            SELECT DISTINCT acquisition_date
            FROM raster_assets a
            WHERE field_id = $1
              AND tenant_id = $2::uuid
              AND /* applicable_ndvi_revision */
              AND acquisition_date IS NOT NULL
              AND asset_status = 'ready'  -- v11-F1: التواريخ المتاحة = الجاهزة فقط (لا stale)
              AND (valid_pixel_ratio IS NULL OR valid_pixel_ratio > 0)
              AND ($3::text[] IS NULL OR index_name = ANY($3::text[]))
            ORDER BY acquisition_date DESC
            LIMIT $4
        )
        SELECT DISTINCT ON (a.acquisition_date, a.index_name)
               a.acquisition_date::text AS date,
               a.index_name,
               a.cloud_pct,  -- scene-level (توافق قديم موثّق)
               a.aoi_cloud_pct,  -- سحابة فوق الحقل؛ NULL=«لم يُحسب» لا 0%
               a.scene_id,
               -- وقت الالتقاط الحقيقيّ من كتالوج STAC (timestamptz) حين يتوفّر — لا نلفّق
               -- ساعة من DATE (acquisition_date تاريخ فقط بلا وقت). NULL ⇒ الواجهة تعرض
               -- التاريخ وحده بصدق (لا وقت مُختلَق).
               COALESCE(
                   CASE WHEN a.provenance #>> '{verified_stac_capture,scene_id}' = a.scene_id
                         AND a.provenance ->> 'current_cog_uri' = a.cog_uri
                         AND a.provenance #>> '{verified_stac_capture,datetime}'
                             LIKE a.acquisition_date::text || 'T__:__:__%Z'
                        THEN a.provenance #>> '{verified_stac_capture,datetime}' END,
                   -- The native receipt comes from the one actual contributor to
                   -- valid pixels. A catalogue selection or date window cannot prove it.
                   CASE WHEN a.provenance ->> 'provider' = 'cdse'
                         AND a.provenance ->> 'current_cog_uri' = a.cog_uri
                         AND a.scene_id ~ '^cdse:sh:[0-9]+$'
                         AND native.qa ->> 'scene_id' = a.scene_id
                         AND native.qa ->> 'qa_mask_version' = a.qa_mask_version
                         AND native.qa ->> 'algorithm_version' = a.algorithm_version
                         AND native.qa ->> 'input_checksum' ~ '^[0-9a-f]{64}$'
                         AND native.qa ->> 'native_valid_pixels' ~ '^[1-9][0-9]*$'
                         AND left(native.qa ->> 'acquisition_datetime', 10) = a.acquisition_date::text
                         AND native.qa ->> 'acquisition_datetime'
                             ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]+)?(Z|[+]00:00)$'
                        THEN replace(native.qa ->> 'acquisition_datetime', '+00:00', 'Z') END,
                   CASE WHEN a.provenance ->> 'provider' IS DISTINCT FROM 'cdse'
                         AND a.scene_id NOT LIKE 'cdse:%'
                         AND (si.captured_at AT TIME ZONE 'UTC')::date = a.acquisition_date
                         AND COALESCE(si.raw_item->>'datetime', '') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
                        THEN (to_json(si.captured_at AT TIME ZONE 'UTC') #>> '{}') || 'Z' END
               ) AS acquisition_datetime,
               (a.cog_uri IS NOT NULL AND a.cog_uri <> '') AS has_cog
        FROM raster_assets a
        CROSS JOIN LATERAL (SELECT a.provenance #> '{stats,cdse_native_qa}' AS qa) native
        JOIN recent_dates rd ON rd.acquisition_date = a.acquisition_date
        LEFT JOIN stac_item_registry si
               ON si.tenant_id = a.tenant_id AND si.scene_id = a.scene_id
        WHERE /* applicable_ndvi_revision */
          AND a.field_id = $1
          AND a.tenant_id = $2::uuid
          AND a.asset_status = 'ready'  -- v11-F1: صفوف جاهزة فقط (لا stale/pending)
          AND (a.valid_pixel_ratio IS NULL OR a.valid_pixel_ratio > 0)
          AND ($3::text[] IS NULL OR a.index_name = ANY($3::text[]))
        ORDER BY a.acquisition_date DESC, a.index_name,
                 (a.cog_uri IS NOT NULL AND a.cog_uri <> '') DESC,
                 a.quality_score DESC NULLS LAST,
                 CASE WHEN a.cloud_pct BETWEEN 0 AND 100 THEN a.cloud_pct END ASC NULLS LAST,
                 a.created_at DESC, a.id DESC  -- the same scene as the map of that day
    """.replace("/* applicable_ndvi_revision */", serveable_sql())
    try:
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        rows = await conn.fetch(
            sql,
            field_id,
            str(tenant_id) if tenant_id else None,
            list(indices) if indices else None,
            int(limit),
        )
        return [dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        if required:
            raise ConnectionError("raster_lookup_failed") from None
        logger.warning("raster_assets available date list skipped: %s", type(e).__name__)
        return []
    finally:
        await conn.close()


class OwnerLookupUnavailable(Exception):
    """تعذّر إثبات ملكيّة الحقل رغم أنّ القاعدة **مُهيّأة** (DATABASE_URL مضبوط) —
    اتّصال/استعلام فاشل أو الدالّة غائبة. يُميَّز عن «وضع بلا قاعدة» (DATABASE_URL
    غير مضبوط) كي تستطيع المسارات المكشوفة fail-closed عند تعذّر الإثبات فقط، دون
    كسر التشغيل المقصود بلا قاعدة."""


async def field_owner_tenant(field_id: str) -> str | None:
    """مالك الحقل (tenant_id نصّاً) من المصدر الموثوق: جدول fields.

    تفويض ملكيّة الحقل: المسارات المكشوفة للمتصفّح تُنادى بالـfield_id فقط، ففحص
    الذاكرة (_field_layers) وحده يضعف بعد إعادة التشغيل/بلا طبقة مخبّأة. هنا نستعلم
    المالك الحقيقيّ عبر الدالّة SECURITY DEFINER `sahool_field_owner_tenant` (تتجاوز
    RLS/FORCE على fields فتقرأ المالك عبر المستأجرين، وتُعيد المعرّف فقط لا بيانات
    الحقل). field_id مفتاح أساسيّ ⇒ مالك واحد عالميّاً.

    تعاقُد الإرجاع:
    - نصّ المالك إن وُجد الحقل في fields.
    - None إن: (أ) DATABASE_URL غير مضبوط (وضع بلا قاعدة مقصود) أو (ب) الحقل غير
      موجود فعلاً (استعلام نجح بلا صفّ) — الحالتان لا تُوجبان الحجب.
    - يرفع OwnerLookupUnavailable إن كان DATABASE_URL **مضبوطاً** لكن تعذّر الاتّصال/
      الاستعلام/الدالّة غائبة ⇒ لا يمكن إثبات الملكيّة ⇒ يقرّر المنادي fail-closed."""
    if not DATABASE_URL:
        return None  # وضع بلا قاعدة مقصود — لا مصدر ملكيّة (يبقى فحص الذاكرة فقط)
    from raster_read_pool import connect as connect_read

    conn = await connect_read(DATABASE_URL, _connect)
    if conn is None:
        # DATABASE_URL مضبوط لكنّ الاتّصال فشل ⇒ الإثبات غير متاح (لا fail-safe صامت)
        raise OwnerLookupUnavailable(f"connect failed for field {field_id}")
    try:
        owner = await conn.fetchval("SELECT sahool_field_owner_tenant($1)", field_id)
        return str(owner) if owner else None  # مالك، أو None = غير موجود فعلاً
    except Exception as e:  # noqa: BLE001 — DB مُهيّأة لكن الاستعلام/الدالّة تعذّرا
        logger.warning("field_owner_tenant unavailable (%s): %s", field_id, type(e).__name__)
        raise OwnerLookupUnavailable(str(e)) from e
    finally:
        await conn.close()


async def layer_owner_tenant(layer_id: str) -> str | None:
    """مالك طبقة راستر persisted من raster_assets.

    fallback دفاعي لمسارات /v1/tiles/{layer_id} بعد إعادة التشغيل عندما لا تكون
    _layers محمّلة في الذاكرة. لا يعيد بيانات الطبقة؛ فقط tenant_id.
    """
    if not DATABASE_URL:
        return None
    conn = await _connect()
    if conn is None:
        raise OwnerLookupUnavailable(f"connect failed for layer {layer_id}")
    sql = """
        SELECT tenant_id::text AS tenant_id
        FROM raster_assets
        WHERE processing_job_id = $1
           OR cog_uri ILIKE '%' || $1 || '%'
        ORDER BY created_at DESC
        LIMIT 1
    """
    try:
        owner = await conn.fetchval(sql, layer_id)
        return str(owner) if owner else None
    except Exception as e:  # noqa: BLE001
        logger.warning("layer_owner_tenant unavailable (%s): %s", layer_id, type(e).__name__)
        raise OwnerLookupUnavailable(str(e)) from e
    finally:
        await conn.close()


async def insert_field_geometry_version(
    *,
    field_id: str,
    tenant_id: str | None,
    geometry: dict,
    valid_from: str | None = None,
    reason: str | None = None,
) -> str | None:
    """Persist a versioned field geometry snapshot (best-effort).

    Historical imagery must be reproducible against the geometry that was valid at
    the time of analysis. This table is created by the enterprise imagery migration;
    absence of DB/table returns None instead of breaking raster flows.
    """
    conn = await _connect()
    if conn is None:
        return None
    geom_json = json.dumps(geometry)
    sql = """
        INSERT INTO field_geometry_versions (field_id, tenant_id, geometry, valid_from, reason)
        VALUES (
          $1, $2::uuid,
          ST_SetSRID(ST_GeomFromGeoJSON($3), 4326),
          COALESCE($4::timestamptz, now()),
          $5
        )
        RETURNING id::text
    """
    try:
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        return await conn.fetchval(
            sql, field_id, str(tenant_id) if tenant_id else None, geom_json, valid_from, reason
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("field_geometry_versions insert skipped: %s", e)
        return None
    finally:
        await conn.close()


class AnalyticsExportUnavailable(Exception):
    """The database is configured but the export query failed.

    Kept apart from the no-database mode (DATABASE_URL unset, which returns ``[]``) so the
    export route can refuse instead of reporting an empty export as a success."""


async def fetch_field_analytics_for_export(
    *,
    tenant_id: str | None,
    field_ids: list[str] | None = None,
    limit: int = 10000,
    include_raster_assets: bool = True,
) -> list[dict]:
    """Fetch field/raster rows for GeoParquet export.

    ``[]`` without a configured database; raises ``AnalyticsExportUnavailable`` when the
    database is configured but the connection or query fails."""
    if not DATABASE_URL:
        return []
    conn = await _connect()
    if conn is None:
        raise AnalyticsExportUnavailable("database connection failed")
    # `fields` has no `id` column (the key is `field_id`), and `geom` (PostGIS) and `geometry`
    # (GeoJSON jsonb) are different types, so COALESCE must run on GeoJSON. Both errors made
    # PostgreSQL reject the query and the export report success with zero rows.
    sql = """
        SELECT
          f.field_id::text AS field_id,
          f.tenant_id::text AS tenant_id,
          COALESCE(ST_AsGeoJSON(f.geom)::jsonb, f.geometry) AS geometry,
          ra.index_name,
          ra.acquisition_date::text AS acquisition_date,
          ra.cloud_pct,
          ra.cog_uri
        FROM fields f
        LEFT JOIN raster_assets ra ON ra.field_id = f.field_id AND ra.tenant_id = f.tenant_id
        WHERE f.tenant_id = $1::uuid
          AND ($2::text[] IS NULL OR f.field_id = ANY($2::text[]))
        ORDER BY f.field_id, ra.acquisition_date DESC NULLS LAST
        LIMIT $3
    """
    if not include_raster_assets:
        # One row per field, geometry only (the request's include_raster_assets=false).
        sql = """
        SELECT
          f.field_id::text AS field_id,
          f.tenant_id::text AS tenant_id,
          COALESCE(ST_AsGeoJSON(f.geom)::jsonb, f.geometry) AS geometry
        FROM fields f
        WHERE f.tenant_id = $1::uuid
          AND ($2::text[] IS NULL OR f.field_id = ANY($2::text[]))
        ORDER BY f.field_id
        LIMIT $3
    """
    try:
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        rows = await conn.fetch(sql, str(tenant_id) if tenant_id else None, field_ids, int(limit))
        out = []
        for r in rows:
            row = dict(r)
            # asyncpg returns jsonb as text unless a codec is set; the exporter needs a mapping.
            if isinstance(row.get("geometry"), str):
                row["geometry"] = json.loads(row["geometry"])
            out.append(row)
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("field analytics export query failed: %s", e)
        raise AnalyticsExportUnavailable("export query failed") from e
    finally:
        await conn.close()


# ── إعادة دمج توحيد main↔cert: قراءة هندسة الحقل لقصّ CDSE poly ──
# (cert تفرّع قبل عمل CDSE في main؛ يحتاجها routers/cdse_tiles.py عبر _db.fetch_field_geometry)
async def fetch_field_geometry(field_id: str, tenant_id: str | None = None) -> dict | None:
    """يجلب geometry (JSONB) للحقل من جدول fields. يُرجع None إن تعذّر أو الحقل غير موجود.

    ⚠ **حرج (سبب جذريّ لفشل قصّ المضلّع):** جدول ``fields`` محميّ بـRLS/FORCE. بلا ضبط
    ``app.current_tenant`` لا يُرجِع الاستعلامُ أيَّ صفّ ⇒ ``geometry=None`` ⇒ تُمرَّر
    ``geometry=None`` إلى Sentinel Hub ⇒ بلاطات bbox مستطيلة بلا قصّ على المضلّع.
    لذا نحلّ المستأجِر المالك عبر الدالّة ``sahool_field_owner_tenant`` (SECURITY DEFINER —
    تتجاوز RLS) إن لم يُمرَّر ``tenant_id``، ثمّ نضبط السياق قبل القراءة (كبقيّة دوالّ هذا الملفّ).
    """
    conn = await _connect()
    if conn is None:
        return None
    try:
        if tenant_id is None:
            # المالك الموثوق دون كشف بيانات (يتجاوز RLS/FORCE على fields).
            tenant_id = await conn.fetchval("SELECT sahool_field_owner_tenant($1)", field_id)
        # is_local=false (جلسة) لا true (معاملة): asyncpg بلا معاملة صريحة = autocommit،
        # فـset_config(...,true) يضيع فور تنفيذه ⇒ يُفقَد سياق المستأجِر قبل fetchrow التالي
        # ⇒ RLS يعيد صفراً ⇒ geometry=None ⇒ بلاطة bbox بلا قصّ على المضلّع (العلّة الموصوفة
        # أعلاه). آمن: _connect() اتّصال جديد قصير العمر لكلّ عمليّة (لا pool، يُغلق في finally)
        # فلا تسرّب سياق. متّسق مع بقيّة دوالّ الملفّ (كلّها is_local=false).
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        row = await conn.fetchrow("SELECT geometry FROM fields WHERE field_id = $1", field_id)
        if not row or row["geometry"] is None:
            return None
        geom = row["geometry"]
        if isinstance(geom, str):
            import json

            geom = json.loads(geom)
        return geom
    except Exception as e:  # noqa: BLE001
        logger.warning("fetch_field_geometry failed (%s): %s", field_id, e)
        return None
    finally:
        await conn.close()


async def fetch_field_geometry_with_revision(
    field_id: str, tenant_id: str | None = None
) -> dict | None:
    """هندسة الحقل الحاليّة **ومراجعتها** من جملة واحدة (لقطة واحدة): ``{"geometry", "revision"}``.

    مراجعة PR #1324: كان process-cdse يقرأ الهندسة وحدها ويُبقي ``geometry_revision`` من
    جسم الطلب، فتُختَم المراجعة N على أصلٍ قُصّ بهندسة N+1. هنا تُقرأ الهندسة ومراجعتها معاً:
    ``revision`` أحدث صفّ في ``field_geometry_history`` هندستُه تساوي ``fields.geometry``
    الحاليّة (تعريف ``follow_up_runtime.geometry_snapshot`` نفسه) — المنصّة تكتب الصفّين في
    معاملة واحدة، فالجملة الواحدة لا ترى أحدهما دون الآخر. لا صفّ مطابق ⇒ ``revision=None``
    (لا اختلاق نَسَب). الحقل/الهندسة غائبان أو تعذّرت القراءة ⇒ ``None`` (كـ``fetch_field_geometry``).
    سياق المستأجر بنطاق الجلسة (``false``) لنفس سبب ``fetch_field_geometry`` أعلاه.
    """
    conn = await _connect()
    if conn is None:
        return None
    try:
        if tenant_id is None:
            tenant_id = await conn.fetchval("SELECT sahool_field_owner_tenant($1)", field_id)
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)",
            str(tenant_id) if tenant_id else "",
        )
        row = await conn.fetchrow(
            """
            SELECT f.geometry,
                   (SELECT h.revision FROM field_geometry_history h
                     WHERE h.tenant_id = f.tenant_id AND h.field_id = f.field_id
                       AND h.geometry = f.geometry::jsonb
                     ORDER BY h.revision DESC LIMIT 1) AS revision
              FROM fields f
             WHERE f.field_id = $1 AND f.tenant_id = $2::uuid
            """,
            field_id,
            tenant_id,
        )
        if not row or row["geometry"] is None:
            return None
        geom = row["geometry"]
        if isinstance(geom, str):
            import json

            geom = json.loads(geom)
        revision = row["revision"]
        return {"geometry": geom, "revision": int(revision) if revision is not None else None}
    except Exception as e:  # noqa: BLE001
        logger.warning("fetch_field_geometry_with_revision failed (%s): %s", field_id, e)
        return None
    finally:
        await conn.close()


async def _submit_backfill_run(conn, sql, *args):
    from bootstrap_admission import BootstrapRefusal, recent_quota_refusal

    tenant, field, preset, start, end = args[:5]
    if not preset or not preset.startswith("bootstrap:"):
        return await conn.fetchval(sql, *args)
    async with conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"{tenant}/{field}/{preset}"
        )
        prior = await conn.fetchrow(
            """SELECT id,from_date::text AS first_day,to_date::text AS last_day,geometry_revision
               FROM backfill_runs WHERE tenant_id=$1::uuid AND field_id=$2 AND preset=$3
               ORDER BY id LIMIT 1""",
            tenant,
            field,
            preset,
        )
        if prior:
            if (prior["first_day"], prior["last_day"], prior["geometry_revision"]) != (
                start,
                end,
                args[8],
            ):
                raise BootstrapRefusal(409, "bootstrap_request_conflict")
            return prior["id"]
        # A previous CDSE explicit credit refusal is evidence; absence of one
        # is NOT evidence that the account has a particular remaining balance.
        if await recent_quota_refusal(conn, tenant):
            raise BootstrapRefusal(429, "cdse_quota_exhausted", headers={"Retry-After": "3600"})
        return await conn.fetchval(sql, *args)
