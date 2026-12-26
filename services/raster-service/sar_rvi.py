"""
sar_rvi.py — مؤشّر الغطاء الراداري (Radar Vegetation Index) من Sentinel-1 VV/VH.

يُكمل مقاومة السحاب: fuse_health يرفع وزن العائلة "sar" عند السحاب، لكنّه يحتاج
قيمة رادارية مُطبَّعة [0,1] (لا backscatter خام بـdB لا يُدمَج مع NDVI). هذا
الملفّ يحسب RVI ثنائي الاستقطاب فعليّاً من Sentinel-1 GRD المُعايَر.

الصيغة (dual-pol RVI):
    RVI = 4 · σ°_VH / (σ°_VV + σ°_VH)        [بقدرة خطّيّة linear power]

  • تشتّت سطحي (تربة عارية): VH ≪ VV ⇒ RVI → 0
  • تشتّت حجمي (غطاء كثيف): VH ≈ VV ⇒ RVI يقترب من 2
نقصّه إلى [0,1] لاستخدامه كبديل غطاء نباتيّ قابل للدمج مع NDVI (الكثيف يتشبّع
عند 1). إن كانت المدخلات بـdB (شائع بعد المعايرة) تُحوَّل للخطّي أوّلاً:
    linear = 10^(dB/10)

نقيّ (numpy فقط، لا I/O) وحتميّ. NaN/None و(VV+VH ≤ 0) ⇒ NaN (لا تُفبرَك قيمة).
"""

from __future__ import annotations


def _to_arr(grid):
    import numpy as np

    if hasattr(grid, "shape"):
        return np.asarray(grid, dtype="float64")
    return np.array(
        [[float("nan") if v is None else float(v) for v in row] for row in grid],
        dtype="float64",
    )


def rvi_from_vv_vh(vv, vh, *, in_db: bool = False):
    """يحسب مصفوفة RVI ثنائيّة من VV/VH (numpy). يقصّ إلى [0,1] كبديل غطاء.

    in_db: إن كانت القيم بالديسيبل تُحوَّل للقدرة الخطّيّة قبل النسبة.
    يرفع ValueError إن اختلفت أبعاد VV/VH.
    """
    import numpy as np

    a_vv = _to_arr(vv)
    a_vh = _to_arr(vh)
    if a_vv.shape != a_vh.shape:
        raise ValueError(f"شكل VV/VH مختلف: vv={a_vv.shape} vh={a_vh.shape}")
    # Mask before conversion: -inf dB would otherwise become zero power.
    valid = np.isfinite(a_vv) & np.isfinite(a_vh)
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        if in_db:
            a_vv = np.power(10.0, a_vv / 10.0)
            a_vh = np.power(10.0, a_vh / 10.0)
        denom = a_vv + a_vh
        valid &= (a_vv >= 0) & (a_vh >= 0) & np.isfinite(denom) & (denom > 0)
        rvi = np.where(valid, 4.0 * (a_vh / denom), np.nan)
    return np.clip(rvi, 0.0, 1.0)


def compute_rvi(vv_grid, vh_grid, *, in_db: bool = False) -> dict:
    """يحسب شبكة RVI + المتوسّط + التغطية من شبكتي VV/VH (نفس الأبعاد).

    Returns dict: rvi_grid (None للفجوات) + rvi_mean (None بلا بكسلات صالحة) + التغطية +
    note عند غيابها. rvi_mean جاهز للتمرير كإشارة source="rvi" (family="sar").
    """
    import numpy as np

    rvi = rvi_from_vv_vh(vv_grid, vh_grid, in_db=in_db)
    if rvi.ndim != 2:
        raise ValueError("VV/VH يجب أن تكونا شبكتين ثنائيّتي الأبعاد")
    rows, cols = (int(rvi.shape[0]), int(rvi.shape[1])) if rvi.size else (0, 0)
    total = rows * cols
    finite = rvi[np.isfinite(rvi)]
    valid = int(finite.size)
    grid = [[None if not np.isfinite(v) else round(float(v), 4) for v in row] for row in rvi]
    return {
        "rvi_grid": grid,
        # No valid pixel ⇒ no mean (None), never 0.0 — a 0.0 reads as "bare soil" downstream.
        "rvi_mean": round(float(finite.mean()), 4) if valid else None,
        "rows": rows,
        "cols": cols,
        "valid_pixels": valid,
        "total_pixels": total,
        "coverage_pct": round(100.0 * valid / total, 2) if total else 0.0,
        "in_db": in_db,
        "note": None if valid else "لا بكسلات صالحة (قدرة VV/VH غير صالحة أو VV+VH ≤ 0)",
    }


def read_rvi(src, window=None):
    """The RVI of each pixel of an open VV/VH file, NaN where it gives none; None if unusable.

    The field's mean and the share of its valid pixels both come from here, so they count the
    same pixels. The unit must be declared (band unit type, else a "units" tag): assuming linear
    power turned dB files into "no valid pixels" or worse.
    """
    import numpy as np

    if src.count != 2:
        return None
    tags = [src.tags(i) for i in (1, 2)]
    in_db = declared_in_db(
        [u or t.get("units") or t.get("unit") for u, t in zip(src.units, tags, strict=True)]
    )
    if in_db is None:
        return None
    vv, vh = src.read(window=window, masked=True).astype("float64").filled(np.nan)
    return rvi_from_vv_vh(vv, vh, in_db=in_db)


# Declared backscatter units accepted from a SAR COG (band unit type or a units tag).
LINEAR_UNITS = frozenset({"linear", "linear_power", "power", "intensity", "sigma0_linear"})
DB_UNITS = frozenset({"db", "decibel", "decibels", "sigma0_db"})


def declared_in_db(units) -> bool | None:
    """``False`` for declared linear power, ``True`` for declared dB, ``None`` if undeclared.

    Every band must declare the same unit. dB values read as linear make VV+VH negative
    and leave no valid pixel; linear read as dB is silently wrong. Without a declaration
    the unit is unknown and the caller must refuse rather than assume.
    """
    kinds = set()
    for unit in units:
        u = str(unit or "").strip().lower()
        if u in LINEAR_UNITS:
            kinds.add(False)
        elif u in DB_UNITS:
            kinds.add(True)
        else:
            return None
    return kinds.pop() if len(kinds) == 1 else None
