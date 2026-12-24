"""shared/actuation_duration.py — مدّة الفتح الإلزاميّة لأوامر الصمّام (ACTUATOR-OPEN-WITHOUT-DURATION-01).

القاعدة (ADR-0048): أمرٌ يفتح الماء لا يُقبَل إلّا بمدّةٍ محدودة في الحقل الكنسيّ ``duration_sec``:
رقمٌ JSON (لا نصّ ولا bool)، منتهٍ، موجب، **عددٌ صحيح من الثواني**، ولا يتجاوز سقف البرنامج الثابت.
والإغلاق لا تمسّه هذه القاعدة أبداً: هو الحالة الآمنة.

السقف رقمٌ واحد لا رقمٌ ثانٍ: ``MAX_OPEN_DURATION_SEC`` يطابق ``VALVE_MAX_OPEN_MS`` في
``firmware/esp32_mesh_gateway/esp32_mesh_gateway.ino`` (1800000 ms = 30 دقيقة)، ويحرس التطابقَ
اختبار. مدّةٌ أطول كان الجهاز سيقصّها بصمت عند السقف، فتُرفض هنا بدل أن يُوعَد بها.

مستهلكان: ``actuator-service`` (كلّ مسارات النشر) و``decision-service`` (إنشاء طلب التنفيذ،
قبل أن يُصَفّ أو يُطالَب به). نقيّ بلا I/O.
"""

from __future__ import annotations

import math
from typing import Any

#: سقف البرنامج الثابت بالثواني (VALVE_MAX_OPEN_MS / 1000) — المصدر الوحيد لهذا الرقم في الخادم.
MAX_OPEN_DURATION_SEC = 1800

#: رموز الرفض (ثابتة: تُقرأ في الإيصالات وسجلّ الأوامر واستجابة 422).
OPEN_REQUIRES_DURATION = "open_command_requires_duration_sec"
INVALID_DURATION = "invalid_duration_sec"
DURATION_NOT_WHOLE_SECONDS = "duration_sec_not_whole_seconds"
DURATION_EXCEEDS_MAX = "duration_exceeds_device_max"


def open_duration_refusal(duration: Any) -> str | None:
    """نقيّ: سببُ رفض مدّة أمر **فتح**، أو ``None`` إن كانت مقبولة.

    ``None`` (غائبة) ⇒ ``open_command_requires_duration_sec``؛ غير رقم/bool/NaN/inf/≤0 ⇒
    ``invalid_duration_sec``؛ كسرٌ من الثانية ⇒ ``duration_sec_not_whole_seconds``؛ فوق السقف ⇒
    ``duration_exceeds_device_max``. ``600.0`` مقبولة (قيمة صحيحة بتمثيلٍ عشريّ).
    """
    if duration is None:
        return OPEN_REQUIRES_DURATION
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        return INVALID_DURATION
    if isinstance(duration, int):
        # عددٌ صحيح بلا تحويل: ``float(10**400)`` يرمي OverflowError بدل أن يُرفَض.
        if duration <= 0:
            return INVALID_DURATION
        return DURATION_EXCEEDS_MAX if duration > MAX_OPEN_DURATION_SEC else None
    seconds = float(duration)
    if not math.isfinite(seconds) or seconds <= 0:
        return INVALID_DURATION
    if not seconds.is_integer():
        return DURATION_NOT_WHOLE_SECONDS
    if seconds > MAX_OPEN_DURATION_SEC:
        return DURATION_EXCEEDS_MAX
    return None
