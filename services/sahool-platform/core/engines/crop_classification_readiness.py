"""core/engines/crop_classification_readiness.py — جاهزيّة تصنيف المحاصيل بالأقمار.

السؤال (المستخدم): هل يتعرّف سهول على المحاصيل بالأقمار لتوقّع فجوة السوق؟
الجواب الصادق: ليس الآن — يستخرج مؤشّرات (NDVI/LAI) لا نوع المحصول. المحصول
من إدخال المزارع. تصنيف المحاصيل **ممكن** (دراسات: RF/U-Net دقّة 91-95% على
Sentinel-2) لكن يتطلّب **بيانات تدريب أرضيّة** (ground truth) غير كافية بعد.

هذا المكوّن (البوّابة الصادقة، لا تصنيف وهمي):
  • يقيس كم عيّنة تدريب حقيقيّة تراكمت (حقول المنصّة: crop معروف + GPS + سلسلة)
  • يقرّر متى تصبح كافية للتصنيف (عتبات من الأدبيّات)
  • يربط الحلقة: حقول المنصّة → ground truth → تصنيف → فجوة سوق إقليميّة أدقّ
  • قبل الجاهزيّة: يُعلن بصدق أنّ التصنيف غير متاح (لا يخترع)

⚠ المبدأ (اتّساقاً مع learning_activation + confidence_engine + market_analyzer):
  • مدفوع بالبيانات: العتبة شرط موضوعي (عيّنات/محصول + سلسلة زمنيّة + GPS)
  • صدق: قبل الكفاية، التصنيف "غير متاح" لا "تقديري ضعيف"
  • حتمي: عدّ + عتبات صريحة، لا نموذج يُدرَّب على فراغ
  • لكلّ منطقة مناخيّة (التواقيع الطيفيّة تختلف بالإقليم)

⚠ عتبات الجاهزيّة من الأدبيّات (تقريبيّة، تُضبط ميدانيّاً):
  IARI الهند ~100 حقل؛ Shiyang الصين 268 حقل/16k بكسل؛ بيئة جافّة ~1870 عيّنة.
  نعتمد حدّاً أدنى عمليّاً: ≥30 حقل/محصول + ≥6 مشاهد زمنيّة + GPS دقيق.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum


class ClassificationReadiness(str, Enum):
    NOT_READY = "not_ready"  # عيّنات غير كافية — التصنيف غير متاح
    ACCUMULATING = "accumulating"  # تتراكم — يقترب من الكفاية
    READY = "ready"  # كافية — التصنيف ممكن بثقة معقولة


# عتبات من الأدبيّات (الحدّ الأدنى العملي لبيئة إقليميّة واحدة)
MIN_FIELDS_PER_CROP = 30  # حقول معروفة المحصول لكلّ صنف (ground truth)
MIN_TEMPORAL_SCENES = 6  # مشاهد زمنيّة (multi-temporal حاسم للتصنيف)
MIN_CROPS_FOR_USEFUL_MAP = 3  # أقلّ عدد محاصيل ليكون التصنيف مفيداً
ACCUMULATING_FLOOR = 10  # دون هذا/محصول = not_ready


@dataclass
class CropSampleInventory:
    """جرد عيّنات التدريب المتاحة لمنطقة (من حقول المنصّة)."""

    zone_key: str
    fields_with_crop_and_gps: dict[str, int]  # {crop_id: عدد الحقول بـcrop+GPS}
    avg_temporal_scenes: float  # متوسّط المشاهد الزمنيّة/حقل
    gps_quality_ok: bool  # هل الإحداثيّات دقيقة كفاية؟

    # Legacy aggregate-only inventories remain accepted for offline planning.
    qualified_fields_by_crop: dict[str, int] | None = None
    scan_complete: bool = True


def assess_classification_readiness(inv: CropSampleInventory) -> dict:
    """يقرّر جاهزيّة تصنيف المحاصيل بالأقمار لمنطقة (حتمي، صادق).

    قبل الكفاية: يُعلن أنّ التصنيف غير متاح + كم ينقص (لا تصنيف وهمي).
    """
    qualified = inv.qualified_fields_by_crop
    counts = {
        crop: n if qualified is None else min(n, qualified.get(crop, 0))
        for crop, n in inv.fields_with_crop_and_gps.items()
    }
    crops_ready = {crop: n for crop, n in counts.items() if n >= MIN_FIELDS_PER_CROP}
    crops_accumulating = {
        crop: n
        for crop, n in inv.fields_with_crop_and_gps.items()
        if ACCUMULATING_FLOOR <= n and crop not in crops_ready
    }
    total_crops = len(inv.fields_with_crop_and_gps)

    blockers = []
    if len(crops_ready) < MIN_CROPS_FOR_USEFUL_MAP:
        blockers.append(
            f"محاصيل جاهزة {len(crops_ready)} < {MIN_CROPS_FOR_USEFUL_MAP} "
            f"(كلّ محصول يحتاج ≥{MIN_FIELDS_PER_CROP} حقل بـGPS و≥{MIN_TEMPORAL_SCENES} مشاهد لكل حقل)"
        )
    if not inv.scan_complete:
        blockers.append("لم تكتمل قراءة السلاسل الزمنية من خدمة الراستر")
    if qualified is None and not inv.avg_temporal_scenes >= MIN_TEMPORAL_SCENES:
        blockers.append(
            f"مشاهد زمنيّة {inv.avg_temporal_scenes:.1f} < {MIN_TEMPORAL_SCENES} "
            "(التصنيف يحتاج سلسلة زمنيّة لالتقاط التطوّر الفينولوجي)"
        )
    if not inv.gps_quality_ok:
        blockers.append("دقّة GPS غير كافية لمطابقة البكسلات بالحقول")

    if not blockers:
        state = ClassificationReadiness.READY
    elif crops_accumulating or crops_ready:
        state = ClassificationReadiness.ACCUMULATING
    else:
        state = ClassificationReadiness.NOT_READY

    state_msg = {
        ClassificationReadiness.NOT_READY: (
            "غير متاح — عيّنات تدريب أرضيّة غير كافية. التصنيف بالأقمار يحتاج "
            "حقولاً معروفة المحصول كـground truth (لا نخترع تصنيفاً)."
        ),
        ClassificationReadiness.ACCUMULATING: (
            "تتراكم — عيّنات حقول المنصّة تنمو. كلّما سُجّلت حقول أكثر بمحاصيلها "
            "ومواقعها، اقترب التصنيف من الجاهزيّة."
        ),
        ClassificationReadiness.READY: (
            "جاهز — عيّنات كافية لتدريب مصنّف (RF/U-Net) على هذه المنطقة. "
            "يلزم تقييم المصنّف ميدانيّاً قبل استخدامه."
        ),
    }[state]

    return {
        "zone_key": inv.zone_key,
        "state": state.value,
        "state_ar": state_msg,
        "crops_ready": list(crops_ready.keys()),
        "crops_accumulating": list(crops_accumulating.keys()),
        "total_crops_tracked": total_crops,
        "avg_temporal_scenes": round(inv.avg_temporal_scenes, 1),
        "blockers": blockers,
        "can_classify": state == ClassificationReadiness.READY,
        "honesty_note_ar": (
            "تصنيف المحاصيل بالأقمار ممكن علميّاً (دقّة 91-95% بـRF/U-Net على "
            "Sentinel-2) لكنّه يتطلّب بيانات تدريب أرضيّة. سهول يجمعها تدريجيّاً "
            "من حقول المنصّة (محصول معروف + GPS). قبل الكفاية: لا تصنيف (لا اختراع)."
        ),
        "link_to_market_gap_ar": (
            "عند الجاهزيّة: التصنيف يوسّع crop_market_gap من 'حقول المنصّة' إلى "
            "'كلّ المنطقة' (يشمل غير المشتركين) → فجوة سوق أدقّ وأشمل."
        ),
    }


def _between(value, lo, hi):
    return type(value) in (float, int) and lo <= value <= hi


def qualified_days(points, revision, start, end):
    """Count distinct observed UTC dates. Missing QA or mismatched lineage never count."""
    days = set()
    for point in points:
        if not (
            type(point.get("geometry_revision")) is int
            and point["geometry_revision"] == revision
            and _between(point.get("mean"), -1, 1)
            and _between(point.get("cloud_pct"), 0, 30)
            and _between(point.get("valid_pixel_ratio"), 0.7, 1)
            and _between(point.get("coverage_ratio"), 0.7, 1)
        ):
            continue
        try:
            day = date.fromisoformat(point["datetime"])
        except (KeyError, TypeError, ValueError):
            continue
        if start <= day <= end:
            days.add(day)
    return len(days)


async def measure_coverage(zone, tenant, rows, read_points, resolve_crop):
    """Summarise the raster service's recent window. Never pool scenes across fields."""
    today = datetime.now(UTC).date()
    eligible = Counter()
    candidates = Counter()
    counts = []
    pending = iter(rows)

    async def worker():
        for row in pending:
            crop = resolve_crop(row["crop"])
            end = min(row["season_end"] or today, today)
            if not crop or end < row["sowing_date"]:
                continue
            candidates[crop] += 1
            points = await read_points(
                row["field_id"], tenant_id=tenant, index="ndvi", timeout_s=5.0
            )
            if points is None:
                continue
            n = qualified_days(points, row["revision"], row["sowing_date"], end)
            counts.append(n)
            if n >= MIN_TEMPORAL_SCENES:
                eligible[crop] += 1

    # No per-field task fan-out or unlimited request time.
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.gather(*(worker() for _ in range(4))), timeout=20)
    except TimeoutError:
        timed_out = True
    complete = not timed_out and len(counts) == sum(candidates.values())
    inv = CropSampleInventory(
        zone_key=zone,
        fields_with_crop_and_gps=dict(candidates),
        avg_temporal_scenes=sum(counts) / len(counts) if counts else 0.0,
        gps_quality_ok=bool(rows),
        qualified_fields_by_crop=dict(eligible),
        scan_complete=complete,
    )
    result = assess_classification_readiness(inv)
    result.update(
        has_sample_data=bool(candidates),
        scan_complete=complete,
        candidate_fields_by_crop=dict(candidates),
        qualified_fields_by_crop=dict(eligible),
        fields_scanned=len(counts),
        data_ready=result["can_classify"],
        model_ready=False,
        can_classify=False,
        data_source_note_ar=(
            "آخر موسم مزروع أحادي المحصول وفق السجل. تُحسب تواريخ NDVI الصالحة "
            "ضمن نافذة خدمة الراستر لنفس نسخة الحدود. ثقة الحدود تقدير هندسي. "
            "جاهزية بيانات التدريب لا تعني اعتماد نموذج للتصنيف."
        ),
    )
    return result


def readiness_roadmap(inventories: list[CropSampleInventory]) -> dict:
    """خارطة جاهزيّة التصنيف عبر المناطق — أين نقترب، أين نحتاج عيّنات."""
    assessed = [assess_classification_readiness(inv) for inv in inventories]
    ready_zones = [a for a in assessed if a["can_classify"]]
    return {
        "total_zones": len(inventories),
        "ready_zones": len(ready_zones),
        "per_zone": assessed,
        "strategic_note_ar": (
            "الطريق لتوقّع فجوة السوق بالأقمار: (١) سجّل حقولاً بمحاصيلها+GPS، "
            "(٢) راكم سلاسل زمنيّة، (٣) عند الكفاية درّب مصنّفاً للمنطقة، "
            "(٤) صنّف كلّ المنطقة، (٥) اكشف التشبّع/الفجوة على مستوى الإقليم. "
            "كلّ خطوة مدفوعة بالبيانات — لا قفز فوق ما لا نملكه."
        ),
    }
