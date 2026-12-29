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
* ``JsonSafeValidationRoute`` — صنف مسار يُبقي ردّ 422 قابلاً للترميز JSON حين يحمل
  الجسم NaN/Infinity (الردّ الافتراضيّ يُعيد ``input`` فيصير 500).
"""

from __future__ import annotations

import os
from datetime import date as _date

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

MAX_TILE_ZOOM = 22

# ترويسات تُحدِّد هويّة الطالب: Bearer · كوكي الجلسة (auth_request في nginx) · رأس
# المستأجِر الموثوق من البوّابة. ``tid`` في الاستعلام جزء من الرابط فهو في مفتاح التخزين أصلاً.
TENANT_PRIVATE_IMAGE_HEADERS: dict[str, str] = {
    "Cache-Control": "private, max-age=3600",
    "Vary": "Authorization, Cookie, X-Tenant-Id",
}

# سقف تواريخ /timeseries الصريحة: سنة يوميّة كاملة (366) تتجاوز أيّ تواتر Sentinel-2/Landsat.
# ودون 800 دائماً: قائمةُ الأرشيف (db_persist.list_asset_dates) تقف عندها، فسقفٌ يبلغها لا يرى
# أنّ وراء الصفحة صوراً أقدم، فتبدو الصفحةُ الأولى كلَّ الأرشيف.
TIMESERIES_MAX_DATES = min(int(os.getenv("RASTER_TIMESERIES_MAX_DATES", "366")), 799)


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
    return discovered_window(dates, since)[0]


def _iso_day(value: str, name: str) -> str:
    if not value:
        return ""
    try:
        return _date.fromisoformat(value).isoformat()
    except ValueError:
        raise HTTPException(422, f"invalid_{name}: expected YYYY-MM-DD") from None


def asked_days(since: str, before: str) -> dict[str, str]:
    """The asked window for the store's own lookup, refused (422) before it is sent there."""
    return {"since": _iso_day(since, "since"), "before": _iso_day(before, "before")}


def discovered_window(dates, since: str = "", before: str = "") -> tuple[list[str], dict]:
    """The bounded slice of discovered dates and a description of what was left out.

    The cap keeps the newest ``TIMESERIES_MAX_DATES`` dates in ``[since, before)``. The
    description says so instead of leaving a capped answer looking like the whole archive:
    ``truncated`` is true when older dates in the range were dropped, and ``next_before`` is
    the value to send as ``before`` to read the preceding slice. ``archived_dates`` counts the
    days that were found: those of the range, and when it holds none, whether there are others.
    """
    since, before = _iso_day(since, "since"), _iso_day(before, "before")
    in_range = sorted(d for d in dates if d >= since and (not before or d < before))
    selected = in_range[-TIMESERIES_MAX_DATES:]
    truncated = len(in_range) > len(selected)
    return selected, {
        "archived_dates": len(set(dates)),
        "dates_in_range": len(in_range),
        "dates_selected": len(selected),
        "from": selected[0] if selected else None,
        "to": selected[-1] if selected else None,
        "truncated": truncated,
        "next_before": selected[0] if truncated else None,
    }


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


def no_series(
    field_id: str,
    index: str,
    dates: list[str],
    window: dict | None,
    rejected: int = 0,
    confirmed: bool = False,
    gaps: dict | None = None,
) -> dict:
    """The honest empty answer. ``imagery_outside_window`` tells a caller that asked for a
    recent window that scenes exist but none is recent, which is not "never processed"; ``rejected`` counts the
    observations read and refused as a current NDVI. ``absence_confirmed``: the store and every image
    were read, and none waits for its publication, so a caller may withdraw a value it keeps; without it this answer proves nothing."""
    return {
        "field_id": field_id,
        "index": index,
        "available": False,
        "real_data": False,
        "points": [],
        "requested_dates": dates,
        "absence_confirmed": bool(confirmed),
        "imagery_outside_window": bool(window and window["archived_dates"]) and not dates,
        # None of the newest days could be read: the older slice may still hold the answer.
        **({"window": window} if window is not None else {}),
        "note": "لا COG مقصوص للحقل في التواريخ المطلوبة — شغّل /process (لا قيم مؤشّر مخترعة)",
        **(
            {
                "reason": "NO_VALIDATED_NDVI_ASSET",
                "note": "لم يجتز أي رصد متاح شروط الجودة ونسب المشهد",
            }
            if rejected
            else {}
        ),
        # Images that exist and could not be read: asking for them to be made again helps nobody.
        **({**gaps, "note": "صورٌ موجودة تعذّرت قراءتها، فلا قيم منها"} if gaps else {}),
    }


class JsonSafeValidationRoute(APIRoute):
    """Keep validation errors JSON-safe even when input contains NaN/Infinity."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def validated_handler(request: Request):
            try:
                return await handle(request)
            except RequestValidationError as exc:
                # FastAPI's default error body echoes the offending input. A raw
                # JSON NaN/Infinity then makes the *error response* fail to encode.
                # Preserve the useful diagnostics without echoing raw values/context.
                detail = [
                    {key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()
                ]
                raise HTTPException(status_code=422, detail=detail) from None

        return validated_handler
