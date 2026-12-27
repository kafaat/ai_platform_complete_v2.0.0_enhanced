"""تلخيص التغيّر الزمنيّ لمؤشّر حقل — منطق نقيّ (بلا إطار/شبكة).

يُستهلَك من أداة MCP ``analyze_field_change`` (المسار 1: MCP فوق CDSE). الأداة
تقرأ السلسلة الزمنيّة الحقيقيّة من raster-service (النقطة القانونيّة
``GET /v1/fields/{id}/timeseries``) ثمّ تُمرّر نقاطها هنا للمقارنة.

صدق صارم — يطابق فلسفة سهول:
  * لا يحسب طيفيّاً ولا يخترع قيمة؛ يقارن فقط ما جاء من raster-service.
  * النقاط بلا ``mean`` أو بسحاب مقيس > 30% (أو غير مقيس) تُستبعَد — كقاعدة
    المُركِّب القانونيّة (طبقة بلا سحاب مقيس ⇒ غير مؤهّلة، لا سحاب مختلَق).
  * أقلّ من مشاهدتَين مؤهّلتَين ⇒ ``InsufficientObservations`` (تُترجَم إلى 424
    عند الحافّة) — لا مقارنة مُلفّقة.
  * ``delta`` قياسٌ لا تفسير؛ التفسير الزراعيّ مسؤوليّة decision-service، لا هنا.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

# عتبة NDVI صغيرة تفصل «تحسّن/تراجع» عن «مستقرّ» (تغيّر أقلّ منها ضِمن الضجيج).
STABLE_BAND = 0.02
# حدّ السحاب المقيس للمشاهدة المؤهّلة (نفس قاعدة المُركِّب القانونيّة).
MAX_CLOUD_PCT = 30.0


class InsufficientObservations(ValueError):
    """أقلّ من مشاهدتَين حقيقيّتَين مؤهّلتَين للمقارنة."""


def _qualified(
    points: list[dict[str, Any]], since: str | None, index: str = "ndvi"
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in points:
        if not isinstance(p, dict) or p.get("quality_gate_passed") is False:
            continue  # راستر يعرضها للتشخيص فقط
        if p.get("drone_image"):
            continue  # ADR-0061: لا يُقاس تغيّرٌ بين كاميرا الدرون وصور القمر
        mean, cloud = p.get("mean"), p.get("cloud_pct")
        if isinstance(mean, bool) or isinstance(cloud, bool):
            continue
        try:
            mean, cloud = float(mean), float(cloud)
            day = date.fromisoformat(str(p.get("datetime") or p.get("date") or "")[:10]).isoformat()
        except (ValueError, TypeError, OverflowError):
            continue
        if not math.isfinite(mean) or not 0 <= cloud <= MAX_CLOUD_PCT:
            continue
        if index.strip().lower() == "ndvi" and not -1 <= mean <= 1:
            continue
        if since and day < str(since)[:10]:
            continue
        out.append({"date": day, "mean": mean})
    out.sort(key=lambda r: r["date"])
    return out


def summarize_field_change(
    points: list[dict[str, Any]],
    *,
    field_id: str,
    tenant_id: str,
    index: str = "ndvi",
    since: str | None = None,
) -> dict[str, Any]:
    """يقارن أوّل وآخر مشاهدة مؤهّلة ويعيد ملخّص التغيّر. يرفع
    ``InsufficientObservations`` إن قلّت المشاهدات المؤهّلة عن اثنتين."""
    real = _qualified(points, since, index)
    if len(real) < 2:
        raise InsufficientObservations(
            f"insufficient authoritative observations for {field_id}/{index} "
            f"(qualified={len(real)}, since={since or 'all'})"
        )
    first, last = real[0], real[-1]
    delta = round(last["mean"] - first["mean"], 4)
    if not math.isfinite(delta):
        raise InsufficientObservations("nonfinite change")
    if delta > STABLE_BAND:
        direction = "improving"
    elif delta < -STABLE_BAND:
        direction = "declining"
    else:
        direction = "stable"
    return {
        "field_id": field_id,
        "tenant_id": tenant_id,
        "index": index,
        "from": first,
        "to": last,
        "delta": delta,
        "direction": direction,
        "observations_used": len(real),
        "source": "raster-service",
        "real_data": True,
        # لا تفسير زراعيّ هنا — delta قياسٌ فقط؛ التفسير في decision-service.
    }


def mapped_ndvi_evidence(summary: dict, change: dict) -> dict:
    """Attach the aligned raster grid, never coordinates inferred from a field bbox.

    Transform and cell centres use native CRS, not necessarily longitude/latitude.
    Percentages describe common valid cells only, never the entire field area.
    """
    unavailable = InsufficientObservations("unverified or unavailable spatial comparison")
    start, end = summary["from"]["date"], summary["to"]["date"]
    if (
        not isinstance(change, dict)
        or change.get("field_id") != summary["field_id"]
        or change.get("tenant_id", summary["tenant_id"]) != summary["tenant_id"]
        or change.get("index") != summary["index"]
        or summary["index"] != "ndvi"
        or change.get("date_a") != start
        or change.get("date_b") != end
        or date.fromisoformat(start) >= date.fromisoformat(end)
        or change.get("status") != "assessed"
        or change.get("available") is not True
        or change.get("real_data") is not True
        or change.get("verdict_withheld") is not False
        or change.get("direction") != "lower_is_worse"
        or change.get("cloud_warning") is not False
    ):
        raise unavailable

    identity = change.get("grid_identity")
    if not isinstance(identity, dict):
        raise unavailable
    crs, transform = identity.get("crs"), identity.get("transform")
    revision, rows, cols = (identity.get(k) for k in ("geometry_revision", "rows", "cols"))

    def finite(x: object) -> bool:
        return type(x) in (float, int) and math.isfinite(x)

    if (
        not isinstance(crs, str)
        or not crs.strip()
        or type(revision) is not int
        or revision < 0
        or not all(type(n) is int and 1 <= n <= 16 for n in (rows, cols))
        or not isinstance(transform, list)
        or len(transform) != 6
        or not all(finite(x) for x in transform)
    ):
        raise unavailable
    a, b, c, d, e, f = transform
    if not finite(a * e - b * d) or a * e == b * d:
        raise unavailable
    codes, deltas = change.get("change_grid"), change.get("delta_grid")
    for grid in (codes, deltas):
        if (
            not isinstance(grid, list)
            or len(grid) != rows
            or not all(isinstance(row, list) and len(row) == cols for row in grid)
        ):
            raise unavailable

    valid = 0
    declines = []
    for row in range(rows):
        for col in range(cols):
            code, delta = codes[row][col], deltas[row][col]
            if code is None and delta is None:
                continue
            if type(code) is not int or code not in (-2, -1, 0, 1) or not finite(delta):
                raise unavailable
            valid += 1
            if code < 0:
                x = a * (col + 0.5) + b * (row + 0.5) + c
                y = d * (col + 0.5) + e * (row + 0.5) + f
                if delta >= 0 or not finite(x) or not finite(y):
                    raise unavailable
                declines.append({"row": row, "col": col, "xy": [x, y], "delta": delta})
    if not valid or valid != change.get("valid_pixels") or valid * 2 < rows * cols:
        raise unavailable
    return {
        "source": "raster-service/field-change",
        "evidence_type": "DERIVED",
        "scope": "observation_only",
        "cause_established": False,
        "date_a": start,
        "date_b": end,
        "grid_identity": {
            "crs": crs,
            "transform": transform,
            "geometry_revision": revision,
            "rows": rows,
            "cols": cols,
        },
        "change_grid": codes,
        "legend": {"-2": "severe_decline", "-1": "decline", "0": "stable", "1": "increase"},
        "common_valid_cells": valid,
        "declining_cells": len(declines),
        "inspection_points": sorted(declines, key=lambda p: p["delta"])[:5],
        "note_ar": (
            f"رُصد تراجع NDVI في {len(declines)} من {valid} خلية مشتركة صالحة. "
            "الإحداثيات بمسقط الشبكة. يتطلب تحديد السبب معاينة ميدانية."
        ),
    }
