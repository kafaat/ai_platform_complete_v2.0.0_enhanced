"""market_db_authz.py — تفويض ملكيّة الموارد لخادم Market MCP (fail-closed).

يغلق فجوتَي IDOR في أدوات الكتابة:
  • `tool_create_procurement`: ربط `field_id` لمستأجِر آخر بأمر شراء.
  • `tool_create_sales_listing`: ربط `batch_id` لمستأجِر آخر بعرض بيع.

نمط التعاقُد مطابق لـ`services/raster-service/db_persist.py`:
  - بلا `DATABASE_URL` (وضع بلا قاعدة/CI مقصود) ⇒ يُعيد None ⇒ لا حجب
    (لا مصدر ملكيّة؛ نُبقي CI أخضر ولا نبدأ بحجبٍ قاسٍ).
  - `DATABASE_URL` **مضبوط** لكن تعذّر الاتّصال/الاستعلام ⇒ يرفع
    `OwnerLookupUnavailable` ⇒ يقرّر المنادي fail-closed (لا نخدم بلا إثبات).
  - وُجد المصدر ⇒ يُعيد قيمة الملكيّة الحقيقيّة.

اتّصال قصير العمر لكلّ فحص (لا pool مُخزَّن) تفادياً لكسر الحلقات عبر event loops
(نفس مبرّر raster db_persist) — الفحص نادر (مرّة لكلّ كتابة).
"""

from __future__ import annotations

import logging
import os
import uuid

logger = logging.getLogger("market-mcp.authz")

DATABASE_URL = os.getenv("DATABASE_URL", "")


# Both buyer search and the dashboard must apply this predicate *before*
# pagination or aggregation. A legacy offer may still be active after a failed
# inspection followed by transport. The custody owner keeps the failure final,
# even if a later check passed. Match quality_check_failed on structured values.
# A missing/invisible linked lot must not behave like an unlinked offer.
SALE_VISIBLE_SQL = """
    sale.status = 'active'
    AND (to_jsonb(sale)->>'brand_entitlement_id' IS NULL
         OR CURRENT_DATE BETWEEN sale.available_from AND sale.available_until)
    AND (
        sale.harvest_lot_id IS NULL OR EXISTS (
            SELECT 1 FROM harvest_lots lot
            WHERE lot.harvest_lot_id = sale.harvest_lot_id
              AND lot.tenant_id = sale.tenant_id
              AND lot.status NOT IN ('rejected', 'sold', 'processed')
              AND lot.quality_grade IS DISTINCT FROM 'reject'
              AND NOT EXISTS (
                  SELECT 1 FROM custody_chain_events check_event
                  WHERE check_event.harvest_lot_id = lot.harvest_lot_id
                    AND check_event.tenant_id = lot.tenant_id
                    AND check_event.event_type = 'quality_check'
                    AND (
                        check_event.event_details->'passed' = 'false'::jsonb
                        OR lower(btrim(check_event.event_details->>'result', E' \t\n\r\f\v'))
                           IN ('fail','failed','reject','rejected')
                        OR lower(btrim(check_event.event_details->>'grade', E' \t\n\r\f\v')) = 'reject'
                        OR lower(btrim(check_event.event_details->>'quality_grade', E' \t\n\r\f\v')) = 'reject'
                    )
              )
        )
    )
"""


class OwnerLookupUnavailable(Exception):
    """تعذّر إثبات الملكيّة رغم أنّ القاعدة **مُهيّأة** (DATABASE_URL مضبوط) —
    اتّصال/استعلام فاشل أو الدالّة/الجدول غائب. يُميَّز عن «وضع بلا قاعدة»
    (DATABASE_URL غير مضبوط) كي تستطيع أدوات الكتابة fail-closed عند تعذّر الإثبات
    فقط، دون كسر التشغيل المقصود بلا قاعدة (CI)."""


class BatchIdNotLinkable(ValueError):
    """`batch_id` ليس UUID — عمود `market_sales_listings.batch_id` من نوع UUID، فقيمة كهذه
    كانت تعبر فحص الملكيّة ثمّ تُسقِط الإدراج بـ500 من تحويل `::uuid`. يُترجَم إلى 422.

    حدّ صدق: عروض البيع **غير قابلة للربط بعدُ بدفعات الحصاد** (`hl_…` في harvest_lots)
    ولا بدفعات المخزون (`bat_…` في inventory_batches) — كلاهما ليس UUID. فـbatch_id هنا
    مرجع UUID فقط، وأيّ معرّف آخر يُرفَض صراحةً بدل أن يُخزَّن أو يُفشِل الطلب بـ500."""


def require_uuid_batch_id(batch_id: object) -> str:
    """يُعيد batch_id بصيغة UUID القانونيّة أو يرفع BatchIdNotLinkable (fail-closed)."""
    try:
        return str(uuid.UUID(str(batch_id).strip()))
    except (ValueError, AttributeError, TypeError) as e:
        raise BatchIdNotLinkable(
            "batch_id يجب أن يكون UUID — عروض البيع لا تُربط بعدُ بدفعات الحصاد/المخزون"
        ) from e


async def _connect():
    """يفتح اتّصالاً جديداً قصير العمر. None ⇒ بلا قاعدة (DATABASE_URL غير مضبوط)."""
    if not DATABASE_URL:
        return None
    try:
        import asyncpg
    except ImportError:
        return None
    # DATABASE_URL مضبوط: فشل الاتّصال يُرفَع (لا fail-safe صامت) — يقرّره المنادي.
    return await asyncpg.connect(DATABASE_URL, statement_cache_size=0)


async def field_owner_tenant(field_id: str) -> str | None:
    """مالك الحقل (tenant_id نصّاً) عبر دالّة SECURITY DEFINER الموثوقة
    `sahool_field_owner_tenant` (تتجاوز RLS على fields، تُعيد المعرّف فقط).

    تعاقُد الإرجاع (مطابق لـraster db_persist):
    - نصّ المالك إن وُجد الحقل.
    - None إن: (أ) DATABASE_URL غير مضبوط (بلا قاعدة) أو (ب) الحقل غير موجود فعلاً.
    - يرفع OwnerLookupUnavailable إن كان DATABASE_URL مضبوطاً لكن تعذّر الإثبات."""
    if not DATABASE_URL:
        return None  # وضع بلا قاعدة مقصود — لا مصدر ملكيّة
    try:
        conn = await _connect()
    except Exception as e:  # noqa: BLE001 — DB مُهيّأة لكنّ الاتّصال فشل
        raise OwnerLookupUnavailable(f"connect failed for field {field_id}: {e}") from e
    if conn is None:
        raise OwnerLookupUnavailable(f"connect failed for field {field_id}")
    try:
        owner = await conn.fetchval("SELECT sahool_field_owner_tenant($1)", field_id)
        return str(owner) if owner else None  # مالك، أو None = غير موجود فعلاً
    except Exception as e:  # noqa: BLE001 — DB مُهيّأة لكن الاستعلام/الدالّة تعذّرا
        logger.warning("field_owner_tenant unavailable (%s): %s", field_id, type(e).__name__)
        raise OwnerLookupUnavailable(str(e)) from e
    finally:
        await conn.close()


async def batch_visible_under_tenant(batch_id: str, tenant_id: str | None) -> bool | None:
    """هل الدفعة `batch_id` مرئيّة/مملوكة تحت سياق RLS لمستأجِر `tenant_id`؟

    مصدر الملكيّة: جدول `inventory_batches` (يحمل tenant_id وعليه عزل RLS لكلّ
    مستأجِر، v22). نضبط `app.current_tenant` ثمّ نستعلم الدفعة؛ إن لم يُعِد RLS صفّاً
    فهي غير مرئيّة للمستأجِر ⇒ يرفض المنادي (دفعة مستأجِر آخر أو غير موجودة).

    تعاقُد الإرجاع:
    - True  ⇒ الدفعة مرئيّة تحت RLS لهذا المستأجِر (مسموح).
    - False ⇒ القاعدة مُهيّأة والاستعلام نجح لكن لا صفّ تحت RLS (ارفض fail-closed).
    - None  ⇒ DATABASE_URL غير مضبوط (بلا قاعدة) ⇒ لا حجب (CI أخضر).
    - يرفع OwnerLookupUnavailable إن كان DATABASE_URL مضبوطاً لكن تعذّر الإثبات.
    - يرفع BatchIdNotLinkable إن لم يكن batch_id UUID (القاعدة مُهيّأة): لا نُثبت ملكيّة
      معرّفٍ سيرفضه عمود UUID في عرض البيع."""
    if not DATABASE_URL:
        return None  # وضع بلا قاعدة مقصود — لا مصدر ملكيّة
    batch_id = require_uuid_batch_id(batch_id)
    try:
        conn = await _connect()
    except Exception as e:  # noqa: BLE001 — DB مُهيّأة لكنّ الاتّصال فشل
        raise OwnerLookupUnavailable(f"connect failed for batch {batch_id}: {e}") from e
    if conn is None:
        raise OwnerLookupUnavailable(f"connect failed for batch {batch_id}")
    try:
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('app.current_tenant', $1, true)",
                str(tenant_id) if tenant_id else "",
            )
            # RLS يقصر الرؤية على دفعات المستأجِر الحاليّ ⇒ صفّ مرئيّ = ملكيّة مُثبَتة.
            row = await conn.fetchval(
                "SELECT 1 FROM inventory_batches WHERE batch_id = $1 LIMIT 1",
                str(batch_id),
            )
        return row is not None
    except Exception as e:  # noqa: BLE001 — DB مُهيّأة لكن الاستعلام/الجدول تعذّرا
        logger.warning(
            "batch_visible_under_tenant unavailable (%s): %s", batch_id, type(e).__name__
        )
        raise OwnerLookupUnavailable(str(e)) from e
    finally:
        await conn.close()
