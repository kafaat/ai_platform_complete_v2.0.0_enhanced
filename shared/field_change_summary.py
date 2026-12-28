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

import hashlib
import json
import math
import re
from datetime import date
from typing import Any

# عتبة NDVI صغيرة تفصل «تحسّن/تراجع» عن «مستقرّ» (تغيّر أقلّ منها ضِمن الضجيج).
STABLE_BAND = 0.02
# حدّ السحاب المقيس للمشاهدة المؤهّلة (نفس قاعدة المُركِّب القانونيّة).
MAX_CLOUD_PCT = 30.0


# اتّجاه المؤشّر — ثلاثة أصناف صريحة، **مصدر واحد** لخريطة التغيّر في raster (``change_detection``)
# ولهذا الملخّص، الذي كان يسمّي كلّ ارتفاع «تحسّناً» ولو كان إجهاداً مائيّاً أو ملوحة. واسمٌ خارجها
# يُرفض ValueError ⇒ 422 على حدود الخريطة (S3-b):
#
# • القيمة الأعلى = أسوأ: الملوحة (salinity/ndsi)، و**مؤشّرات الإجهاد المائيّ بتعريفها**:
#   MSI = SWIR/NIR (B11/B08) يرتفع بنقص ماء الورقة؛ CWSI = مؤشّر إجهاد مائيّ للمحصول
#   (0 = بلا إجهاد، 1 = إجهاد أقصى)؛ TVDI = مؤشّر جفاف حرارة–نبات (0 رطب، 1 جاف). كانت
#   الثلاثة في «الأدنى أسوأ» فيُوسَم تفاقم الإجهاد «تحسّناً» — حُسِم بتعريفاتها (لا تخمين)،
#   ويطابق tile_render._INDEX_DOMAIN (invert=True لـmsi/cwsi/tvdi) الذي تشتقّ منه شدّة
#   indicator_grid.
# • الاتّجاه يتبع السياق (لا حكم عامّ تحسّن/تدهور): تربة عارية/سطوع/حراثة (bsi/bi/bi2/dbsi/
#   ndti) — ارتفاعها قد يكون تدهور غطاء أو حراثة/حصاد مقصودين؛ وLST — ارتفاعها إجهاد حراريّ
#   في الصيف وقد يكون موسميّاً محضاً؛ وNDWI (GREEN−NIR) — ينخفض كلّما كثُف النبات ويرتفع
#   بالماء السطحيّ وبذهاب الغطاء، فلا هو صحّة ولا رطوبة غطاء (ذلك NDMI). يُحفَظ فرق البكسل
#   وإحصاؤه ويُحجَب وسم التحسّن/التدهور مع سبب صريح (index_direction_context_dependent). بقي مفتوحاً: ربط اتّجاهها بالموسم/مرحلة
#   المحصول، واتّجاه sipi (ما زال على الافتراض الموروث «الأدنى أسوأ»).
# • القيمة الأدنى = أسوأ: الغطاء النباتيّ/اليخضور/الرطوبة وTCI/VHI (عالٍ = صحّيّ).
#
# truecolor/et_inputs ليست مؤشّراً قياسيّاً بقيمة واحدة فلا اتّجاه لها. نسخة الحدود
# raster_api_models.canonical_change_index تطابق canonical_index (مفروض باختبار).
HIGHER_IS_WORSE = frozenset({"salinity", "ndsi", "msi", "cwsi", "tvdi"})
CONTEXT_DEPENDENT = frozenset({"bsi", "bi", "bi2", "dbsi", "ndti", "lst", "ndwi"})
LOWER_IS_WORSE = frozenset(
    "ndvi evi savi ndmi gndvi fapar vari gli tgi ndre reci gci arvi sipi nbr ccci msavi"
    " moisture satvi tci vhi".split()
)
INDEX_ALIASES = {
    "salt": "salinity",
    "soil_salinity": "salinity",
    "ndvu": "ndvi",
    "vegetation": "ndvi",
}


def canonical_index(index: str | None) -> str:
    """يطبّع اسم المؤشّر (حالة الأحرف/مسافات/شرطات/أسماء بديلة) ويتحقّق منه.

    يرفع ValueError («unknown_change_index») لاسم خارج القائمة المعروفة.
    """
    key = str(index or "").strip().lower().replace(" ", "_").replace("-", "_")
    key = INDEX_ALIASES.get(key, key)
    if key not in HIGHER_IS_WORSE | LOWER_IS_WORSE | CONTEXT_DEPENDENT:
        raise ValueError(f"unknown_change_index: {index!r}")
    return key


def mean_direction(delta: float, index: str | None) -> str:
    """improving | declining | stable، أو context_dependent لمؤشّر لا حكم عامّ على اتّجاهه."""
    try:
        key = canonical_index(index)
    except ValueError:
        return "context_dependent"  # e.g. radar: no known meaning of more or less
    if key in CONTEXT_DEPENDENT:
        return "context_dependent"
    if abs(delta) <= STABLE_BAND:
        return "stable"
    return "declining" if (delta > 0) == (key in HIGHER_IS_WORSE) else "improving"


class InsufficientObservations(ValueError):
    """أقلّ من مشاهدتَين حقيقيّتَين مؤهّلتَين للمقارنة."""


def image_identity(point: dict[str, Any]) -> str | None:
    """Which image a figure was read from: its scene, the field boundary it was cut to, its file
    and the mean it gave. None when the producer names no scene or file.

    The summary and the map are read by two requests. One day may hold another image by the
    second one (reprocessed, or cut to a new boundary), and the day alone does not show it.
    """
    scene, uri, mean = (point.get(k) for k in ("scene_id", "source_uri", "mean"))
    if not scene or not uri or not _finite(mean):
        return None
    named = [str(scene), point.get("geometry_revision"), str(uri), float(mean)]
    return hashlib.sha256(json.dumps(named).encode()).hexdigest()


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
        identity = image_identity({**p, "mean": mean})
        out.append({"date": day, "mean": mean, **({"image_sha256": identity} if identity else {})})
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
    return {
        "field_id": field_id,
        "tenant_id": tenant_id,
        "index": index,
        "from": first,
        "to": last,
        "delta": delta,
        "direction": mean_direction(delta, index),
        "temporal_scope": "difference_of_observation_means",
        "temporal_stable_band": STABLE_BAND,
        "observations_used": len(real),
        "source": "raster-service",
        "real_data": True,
        # لا تفسير زراعيّ هنا — delta قياسٌ فقط؛ التفسير في decision-service.
    }


def _finite(x: object) -> bool:
    try:
        return type(x) in (float, int) and math.isfinite(x)
    except OverflowError:
        return False


def _map_context(change: dict, fraction: float) -> tuple[dict | None, dict]:
    """Keep the raster owner's screening separate from causal interpretation."""
    invalid = InsufficientObservations("inconsistent spatial comparison metadata")
    thresholds = change.get("thresholds")
    if thresholds is not None:
        if not isinstance(thresholds, dict):
            raise invalid
        low, high = thresholds.get("slight"), thresholds.get("severe")
        if not _finite(low) or not _finite(high) or not 0 < low <= high:
            raise invalid
        thresholds = {"slight": low, "severe": high}

    pct = change.get("coverage_pct", round(100 * fraction, 2))
    if not _finite(pct) or pct != round(100 * fraction, 2):
        raise invalid
    screen = change.get("comparison")
    if screen is None:  # Older raster responses cannot establish comparability.
        return thresholds, {
            "status": "observation_only",
            "reason_codes": ["comparison_evidence_missing"],
            "common_valid_fraction": fraction,
        }
    if not isinstance(screen, dict):
        raise invalid
    status, reasons = screen.get("status"), screen.get("reason_codes")
    reported = screen.get("reported_evidence")
    ratio = screen.get("common_valid_fraction")
    if (
        status not in ("observation_only", "reported_comparable")
        or not isinstance(reasons, list)
        or len(reasons) > 16
        or not all(isinstance(s, str) and re.fullmatch(r"[a-z0-9_]{1,64}", s) for s in reasons)
        or bool(reasons) != (status == "observation_only")
        or not _finite(ratio)
        or ratio != fraction
        or screen.get("cause_established") is not False
        or (reported is not None and not isinstance(reported, dict))
    ):
        raise invalid
    context = {"status": status, "reason_codes": reasons, "common_valid_fraction": fraction}
    digest = screen.get("pair_sha256")
    if digest is not None:
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise invalid
        context["pair_sha256"] = digest
    # No raw metadata, URLs or commentary from the upstream payload.
    ref = (reported or {}).get("evidence_id")
    rmse = (reported or {}).get("registration_rmse_px")
    if isinstance(ref, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", ref):
        context["evidence_id"] = ref
    if _finite(rmse) and rmse >= 0:
        context["registration_rmse_px"] = rmse
    if status == "reported_comparable":
        # Reject inconsistent positive screens at the MCP boundary. These checks
        # mirror the raster owner's _comparison_screen; they never upgrade a map.
        if (
            "evidence_id" not in context
            or "registration_rmse_px" not in context
            or rmse >= 0.5
            or fraction < 0.6
            or reported.get("phenology_comparable") is not True
        ):
            raise invalid
        for key in ("evidence_id", "sensor", "baseline", "processing_level"):
            before = ref if key == "evidence_id" else reported.get(f"{key}_before")
            if not isinstance(before, str) or before.strip().lower() in {
                "",
                "unknown",
                "none",
                "n/a",
                "unavailable",
                "null",
            }:
                raise invalid
            if key != "evidence_id" and before != reported.get(f"{key}_after"):
                raise invalid
    return thresholds, context


def _map_note(
    delta: float, thresholds: dict | None, comparable: bool, count: int, valid: int
) -> str:
    mean = f"تغيّر متوسط NDVI بمقدار {delta:+.4f} ضمن نطاق الاستقرار"
    if abs(delta) > STABLE_BAND:
        trend = "انخفض" if delta < 0 else "ارتفع"
        mean = f"{trend} متوسط NDVI بمقدار {abs(delta):g}"
    unit = f"من {valid} خلية صالحة في التاريخين"
    if thresholds is None:
        cells = f"صُنّفت {count} {unit} في فئة التراجع، وعتبة الخلية غير متاحة."
    else:
        limit = thresholds["slight"]
        cells = (
            f"بلغت {count} {unit} عتبة التراجع المكاني ({limit:g}) أو تجاوزتها."
            if count
            else f"لم تبلغ أي خلية {unit} عتبة التراجع المكاني ({limit:g})."
        )
    warning = "" if comparable else "قابلية المقارنة غير مؤكدة. "
    return (
        f"{mean} (عتبة المتوسط ±{STABLE_BAND:g}). {cells} {warning}"
        "الإحداثيات بمسقط الشبكة. يتطلب تحديد السبب معاينة ميدانية."
    )


def mapped_ndvi_evidence(summary: dict, change: dict) -> dict:
    """Attach the aligned raster grid, never coordinates inferred from a field bbox.

    Transform and cell centres use native CRS, not necessarily longitude/latitude.
    Percentages describe common valid cells only, never the entire field area.
    A map of other images than the summary's is refused; one that does not name its images stays
    an observation.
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

    images = [summary[side].get("image_sha256") for side in ("from", "to")]
    drawn = change.get("image_sha256")
    named = all(images) and drawn is not None
    if named and drawn != images:
        raise InsufficientObservations(
            "the field's images changed between the summary and the map; ask again"
        )

    identity = change.get("grid_identity")
    if not isinstance(identity, dict):
        raise unavailable
    crs, transform = identity.get("crs"), identity.get("transform")
    revision, rows, cols = (identity.get(k) for k in ("geometry_revision", "rows", "cols"))

    if (
        not isinstance(crs, str)
        or not crs.strip()
        or type(revision) is not int
        or revision < 0
        or not all(type(n) is int and 1 <= n <= 16 for n in (rows, cols))
        or not isinstance(transform, list)
        or len(transform) != 6
        or not all(_finite(x) for x in transform)
    ):
        raise unavailable
    a, b, c, d, e, f = transform
    if not _finite(a * e - b * d) or a * e == b * d:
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
            if type(code) is not int or code not in (-2, -1, 0, 1) or not _finite(delta):
                raise unavailable
            valid += 1
            if code < 0:
                x = a * (col + 0.5) + b * (row + 0.5) + c
                y = d * (col + 0.5) + e * (row + 0.5) + f
                if delta >= 0 or not _finite(x) or not _finite(y):
                    raise unavailable
                declines.append({"row": row, "col": col, "xy": [x, y], "delta": delta})
    if (
        not valid
        or type(change.get("valid_pixels")) is not int
        or valid != change["valid_pixels"]
        or valid * 2 < rows * cols
    ):
        raise unavailable
    fraction = valid / (rows * cols)
    thresholds, comparison = _map_context(change, fraction)
    if not named:
        comparison["status"] = "observation_only"
        comparison["reason_codes"] = [*comparison["reason_codes"], "image_identity_missing"]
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
        "coverage_pct": round(fraction * 100, 2),
        "thresholds": thresholds,
        "comparison": comparison,
        "declining_cells": len(declines),
        "inspection_points": sorted(declines, key=lambda p: p["delta"])[:5],
        "note_ar": _map_note(
            summary["delta"],
            thresholds,
            comparison["status"] == "reported_comparable",
            len(declines),
            valid,
        ),
    }
