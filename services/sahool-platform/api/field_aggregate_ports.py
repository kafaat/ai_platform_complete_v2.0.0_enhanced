"""api/field_aggregate_ports.py — منافذ الحقل الحيّة (الجسر بين الـAggregate والقاعدة).

`FieldAggregate` (api/field_aggregate.py) نواةٌ نقيّة لا I/O؛ تحتاج منافذ مُحقَنة
لتعمل على قاعدة حقيقيّة:

  • `load_state(conn, field_id)` — يقرأ لقطة حالة الحقل من القاعدة (وجوده، موسمه
    النشط، مرحلته في دورة الحياة) ويبنيها كـ`FieldState` — مدخل النواة.
  • منفذ التطبيق الذرّيّ (`ApplyPort`) — يكتب الحالة ويُصدِر الأحداث في **معاملة
    واحدة**؛ يبقى مسؤوليّة كلّ endpoint (جسمه المُثبَت هو المنفذ) ويُوصَل تدريجيّاً
    عند توجيهه عبر الـaggregate (POST_DEPLOYMENT_ROADMAP — المرحلة ٣، خطوة ٣).

هذا الملفّ يُنفّذ **النصف القرائيّ** (`load_state`) — منفذ حتميّ يأخذ اتّصالاً
مُهيّأً (داخل `tenant_connection`/RLS) ولا يفتح اتّصاله بنفسه، فيكون قابلاً للاختبار
باتّصال وهميّ offline وبقاعدة حقيقيّة في CI. لا يغيّر أيّ سلوك endpoint قائم (لا
يستعمله مسار حيّ بعد) — تمهيدٌ أمين للتوجيه دون تراجع.

صدق: القراءة **مطابِقة لما تفحصه endpoints الإنتاج فعليّاً** (مصدر الحقيقة
`api/routers/fields.py`):
  • الوجود: `SELECT 1 FROM fields WHERE field_id=$1` — يطابق `_assert_field_in_tenant`.
  • الموسم النشط: `…FROM seasons WHERE field_id=$1 AND status='active'` — يطابق فحص
    create_season/delete_field. أوّل صفّ (LIMIT 1) — العقد القاعديّ يضمن واحداً نشطاً.
RLS مُطبَّق عبر الاتّصال المُمرَّر (لا فلترة tenant_id صريحة هنا — العقد نفسه الذي
تعتمده الـendpoints؛ صفّ خارج المستأجِر لا يُرى أصلاً).

تقرأ النواة وجود الحقل والموسم النشط فقط. معرّف الحقل نصّيّ منذ v18
ومعرّف الموسم نصّيّ منذ v347. يبقى `lifecycle_state` اختياريًا إلى أن تحتاجه
إحدى قواعد النواة.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from api.field_aggregate import FieldState


async def load_state(conn: Any, field_id: str) -> FieldState:
    """يقرأ لقطة حالة الحقل من القاعدة عبر اتّصال مُهيّأ (RLS) — منفذ `StateLoader`.

    لا يفتح اتّصالاً (يأخذه من المُنادي ضمن `tenant_connection`) فيكون ذرّيّاً مع بقيّة
    عمليّة الأمر وقابلاً للاختبار باتّصال وهميّ. حقلٌ غير مرئيّ للمستأجِر (RLS) ⇒
    `exists=False` (نفس دلالة 404 في الـendpoints). لا يرفع استثناءً للغياب — النواة
    (FieldAggregate) هي مَن يقرّر الـinvariant بناءً على اللقطة.
    """
    exists = bool(await conn.fetchval("SELECT 1 FROM fields WHERE field_id = $1", field_id))
    if not exists:
        # حقل غير موجود/خارج المستأجِر — لقطة "غير موجود" (النواة تترجمها 404 عند اللزوم).
        return FieldState(field_id=field_id, exists=False)

    active = await conn.fetchrow(
        "SELECT season_id FROM seasons WHERE field_id = $1 AND status = 'active' LIMIT 1",
        field_id,
    )
    return FieldState(
        field_id=field_id,
        exists=True,
        has_active_season=active is not None,
        active_season_id=(active["season_id"] if active is not None else None),
    )


# ────────────────────────────────────────────────────────────────────────────
# In-process commands shipped from field-management-service.
#
# Use the caller's transaction and RLS role throughout. Splitting field mutation,
# revision, event and idempotency receipt across network calls would lose atomicity.
# ────────────────────────────────────────────────────────────────────────────

_owner = import_module("services.field-management-service.field_commands")
fields = _owner.fields
boundaries = _owner.boundaries
editing = _owner.editing
lifecycle = _owner.lifecycle
measurements = _owner.measurements
projection = _owner.projection
