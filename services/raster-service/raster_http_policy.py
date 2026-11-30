"""raster_http_policy.py — سياسة HTTP المشتركة لمسارات بلاطات/مصغّرات الحقل.

مساعد واحد تستدعيه الراوترات بدل تكرار الفحص في كلّ مسار:

* ``validate_xyz`` — حدود XYZ قبل أيّ تفويض/ذاكرة مؤقّتة/CDSE/تصيير (422 عند البطلان).
  الحدود نفسها التي يفرضها ``shared/gis/cog_tile_proxy.fetch_registered_cog_tile``
  (``0 ≤ z ≤ 22``، ``0 ≤ x,y < 2**z``) — و``z`` يُفحَص أوّلاً فلا يُحسَب ``2**z`` لِـz ضخم.
* ``TENANT_PRIVATE_IMAGE_HEADERS`` — بلاطة الحقل بيانات مستأجِر تُفوَّض بالجلسة، ورابطها
  لا يحمل المستأجِر دائماً؛ فلا يُسمَح لمخزن مشترك (CDN/وسيط) بتخزينها (``private``)،
  ويُعلَن ``Vary`` على ترويسات الهويّة كي لا يُعاد تقديم استجابة جلسة لجلسة أخرى.
* ``requested_dates`` — تواريخ ``/timeseries`` الصريحة: إزالة التكرار مع حفظ الترتيب،
  وسقف لعددها (كلّ تاريخ قراءة شبكة COG) يُرفَض تجاوزه بـ422 صريح.
"""

from __future__ import annotations

import os
from datetime import date as _date

from fastapi import HTTPException

MAX_TILE_ZOOM = 22

# ترويسات تُحدِّد هويّة الطالب: Bearer · كوكي الجلسة (auth_request في nginx) · رأس
# المستأجِر الموثوق من البوّابة. ``tid`` في الاستعلام جزء من الرابط فهو في مفتاح التخزين أصلاً.
TENANT_PRIVATE_IMAGE_HEADERS: dict[str, str] = {
    "Cache-Control": "private, max-age=3600",
    "Vary": "Authorization, Cookie, X-Tenant-Id",
}

# سقف تواريخ /timeseries الصريحة: سنة يوميّة كاملة (366) تتجاوز أيّ تواتر Sentinel-2/Landsat.
TIMESERIES_MAX_DATES = int(os.getenv("RASTER_TIMESERIES_MAX_DATES", "366"))


def validate_xyz(z: int, x: int, y: int) -> None:
    """يرفض إحداثيّات XYZ خارج شبكة Web Mercator بـ422 قبل أيّ عمل."""
    if not 0 <= z <= MAX_TILE_ZOOM or not (0 <= x < 2**z and 0 <= y < 2**z):
        raise HTTPException(422, "invalid_tile_coordinates")


def requested_dates(raw: str) -> list[str]:
    """تواريخ مفصولة بفواصل → قائمة فريدة بترتيبها؛ تجاوز السقف ⇒ 422 ``too_many_dates``."""
    dates = list(dict.fromkeys(d.strip() for d in raw.split(",") if d.strip()))
    if len(dates) > TIMESERIES_MAX_DATES:
        raise HTTPException(
            422,
            f"too_many_dates: {len(dates)} > {TIMESERIES_MAX_DATES} — قسّم الطلب أو اترك "
            "dates فارغاً لكلّ التواريخ المتاحة",
        )
    return dates


def bound_discovered(dates, since: str = "") -> list[str]:
    """Discovered asset dates, oldest first, from ``since`` on, capped at the newest maximum.

    PERF-02: the cap applied to explicit ``dates`` only; a field with a long archive made the
    route read every scene. ``since`` (YYYY-MM-DD) lets a caller that wants a recent window
    say so instead of filtering the answer.
    """
    if since:
        try:
            since = _date.fromisoformat(since).isoformat()
        except ValueError:
            raise HTTPException(422, "invalid_since: expected YYYY-MM-DD") from None
    return sorted(d for d in dates if d >= since)[-TIMESERIES_MAX_DATES:]


async def latest_points(dates: list[str], read_point, latest: int | None) -> list[dict]:
    """One point per readable date, oldest first; with ``latest``, only the newest N readable.

    Reads newest-first and stops at N, so an unreadable newest scene still falls back to the
    one before it, as reading every date and taking the last would.
    """
    points: list[dict] = []
    for day in reversed(dates) if latest else dates:
        point = await read_point(day)
        if point is not None:
            points.append(point)
            if latest and len(points) >= latest:
                break
    return points[::-1] if latest else points


def no_series(field_id: str, index: str, dates: list[str], archived: int) -> dict:
    """The honest empty answer. ``imagery_outside_window`` tells a caller that asked for a
    recent window that scenes exist but none is recent, which is not "never processed"."""
    return {
        "field_id": field_id,
        "index": index,
        "available": False,
        "real_data": False,
        "points": [],
        "requested_dates": dates,
        "imagery_outside_window": archived > 0 and not dates,
        "note": "لا COG مقصوص للحقل في التواريخ المطلوبة — شغّل /process (لا قيم مؤشّر مخترعة)",
    }
