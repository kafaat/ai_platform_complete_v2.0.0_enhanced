"""
terrain_analysis.py — تحليل التضاريس من DEM (سدّ فجوة: لا انحدار/صرف).

المراجعات أشارت لغياب DEM. الآن مع Copernicus DEM (30م)، تحسب هذه الوحدة:
الانحدار (slope) والاتّجاه (aspect) من نموذج الارتفاع — أساس تخطيط حصاد
المياه، اتّجاه الجريان، ومواقع السدود الترابيّة في زراعة اليمن المُدرّجة.

⚠ الحساب الفعلي يتطلّب numpy/rasterio في بيئة التشغيل. هنا منطق الانحدار
(صحيح رياضيّاً) + إبلاغ صادق عند غياب المكتبات.
"""

from __future__ import annotations

import math
import os
import re


def _finite_ring(raw) -> list[list[float]] | None:
    """حلقة GeoJSON صالحة ⇒ ``[[lon,lat]…]``؛ شاذّة ⇒ ``None`` (لا اختزال صامت).

    صالحة = ٤ إحداثيّات على الأقلّ (حلقة GeoJSON المغلقة الدنيا: مثلّث + إغلاق) وكلّ
    إحداثيّة رقمان منتهيان. نقطة ناقصة/غير رقميّة/NaN/Inf تُسقِط الحلقة كلّها لا النقطة
    وحدها — إسقاط نقطة بصمت يغيّر شكل الحقل ثمّ يُحسَب كأنّه الحقل.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    ring: list[list[float]] = []
    for p in raw:
        if not isinstance(p, (list, tuple)) or len(p) < 2:
            return None
        try:
            lon, lat = float(p[0]), float(p[1])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(lon) and math.isfinite(lat)):
            return None
        ring.append([lon, lat])
    return ring


def _field_polygons(geom: dict | None) -> list[list[list[list[float]]]] | None:
    """أجزاء الحقل ``[[خارجيّة, ثقب…], …]`` لكلّ أجزاء Polygon/MultiPolygon، أو ``None``.

    تُحفَظ الحلقات الداخليّة (الثقوب): إسقاطها كان يعدّ الثقب مساحةَ حقل. أيّ حلقة شاذّة
    (خارجيّة أو داخليّة) أو جزء فارغ ⇒ ``None`` للهندسة كلّها — رفض لا اختزال.
    """
    if not isinstance(geom, dict):
        return None
    g = geom.get("geometry") if geom.get("type") == "Feature" else geom
    if not isinstance(g, dict):
        return None
    coords = g.get("coordinates")
    if g.get("type") == "Polygon":
        raw_parts = [coords]
    elif g.get("type") == "MultiPolygon":
        raw_parts = coords
    else:
        return None
    if not isinstance(raw_parts, (list, tuple)) or not raw_parts:
        return None
    polygons: list[list[list[list[float]]]] = []
    for part in raw_parts:
        if not isinstance(part, (list, tuple)) or not part:
            return None
        rings = [_finite_ring(r) for r in part]
        if any(r is None for r in rings):
            return None
        polygons.append(rings)  # type: ignore[arg-type]
    return polygons


def field_terrain_extent(geom: dict | None) -> tuple[list[float] | None, list | None]:
    """يستخرج (bbox, الحدّ) من GeoJSON حقل — للقصّ الدقيق على المضلّع.

    يدعم Polygon/MultiPolygon/Feature. شكل الحدّ (يفهمه ``tile_render.mask_array_by_polygon``):
      • بلا ثقوب: حلقة خارجيّة واحدة ``[[lon,lat]…]`` لجزء واحد، أو **قائمة الحلقات الخارجيّة
        لكلّ الأجزاء** لـMultiPolygon متعدّد الأجزاء (الشكلان الموروثان كما هما).
      • بثقب واحد على الأقلّ: **قائمة مضلّعات** ``[[خارجيّة, ثقب…], …]`` (حتّى لجزء واحد، كي لا
        يلتبس الثقب بجزءٍ ثانٍ) فيُقنَّع الثقب خارج الحقل لا داخله.
    الـbbox يُحسَب على **كلّ** الحلقات الخارجيّة لكلّ الأجزاء. صدق: هندسة غائبة/شاذّة (حلقة دون
    ٤ إحداثيّات، إحداثيّة غير منتهية، جزء فارغ) ⇒ ``(None, None)`` فيُرجِع الحساب
    ``computed=false`` — لا نختزلها بصمت ولا نلفّق مربّعاً إقليميّاً.
    """
    polygons = _field_polygons(geom)
    if not polygons:
        return None, None
    lons = [p[0] for poly in polygons for p in poly[0]]
    lats = [p[1] for poly in polygons for p in poly[0]]
    bbox = [min(lons), min(lats), max(lons), max(lats)]
    if any(len(poly) > 1 for poly in polygons):
        return bbox, polygons
    exteriors = [poly[0] for poly in polygons]
    return bbox, (exteriors[0] if len(exteriors) == 1 else exteriors)


def _boundary_is_valid(poly) -> bool:
    """يتحقّق من حدٍّ بأيّ شكل يقبله ``mask_array_by_polygon`` (حلقة/حلقات/مضلّعات)."""
    depth = 0
    node = poly
    while isinstance(node, (list, tuple)) and node:
        depth += 1
        node = node[0]
    if depth == 2:
        polygons = [[poly]]
    elif depth == 3:
        polygons = [[ring] for ring in poly]
    elif depth == 4:
        polygons = poly
    else:
        return False
    return all(
        isinstance(part, (list, tuple)) and part and all(_finite_ring(r) is not None for r in part)
        for part in polygons
    )


def _no_gradient_support_envelope() -> dict:
    """رفض صريح حين لا يدعم الـDEM تدرّجاً: محور دون خليّتين (``np.gradient`` يرفع)، أو لا
    خليّة انحدار منتهية (كلّ جار NaN). كان الفرع يُرجِع ``computed: True`` بانحدار 0.0 —
    أي «أرض مستوية» مُخترَعة تُغذّي توصية الريّ السطحيّ. الانحدار الصفريّ **المَقيس** على أرض
    مستوية يبقى ``computed: True``؛ هذا الرفض لغياب القياس لا لقيمته."""
    return {
        "computed": False,
        "source": "dem-insufficient-gradient-support",
        "reason": (
            "نافذة الارتفاع لا تكفي لحساب الانحدار: يلزم خليّتان متجاورتان صالحتان على كلّ "
            "محور — لا يُعرَض انحدار صفريّ لم يُقَس"
        ),
    }


# A nominal size is accepted this close to the file's own: one arc second is told as 30 m.
_NOMINAL_PIXEL_TOLERANCE = 0.1


# "m", "metres", "m a.s.l.", "metres above sea level", "m (EGM2008)": the datum may follow the unit,
# and nothing else may: "m (feet)" and "m (x0.1)" are not metres.
_METRES = re.compile(
    r"m(et(er|re)s?)?([\s,()]+(above|the|mean|sea|level|asl|amsl|msl|(egm|navd|wgs)\s?\d{2,4}"
    r"|geoid|ellipsoid|ellipsoidal|orthometric|height))*[\s)]*"
)
_NOT_DECLARED = {"unknown", "undefined", "none", "n/a", "-"}


def dem_calibration(src, dem):
    """``(metres, declared unit)``, or a refusal, from the elevation band's own metadata.

    The horizontal CRS says nothing about the vertical unit, and rasterio masks nodata but
    leaves the band's scale and offset to the reader.
    """
    keys = {"vertical_unit", "vertical_units", "elevation_unit", "elevation_units"}
    units = [src.units[0]]
    for tags, names in ((src.tags(), keys), (src.tags(1), keys | {"unit", "units", "unittype"})):
        units.extend(value for key, value in tags.items() if key.lower() in names)
    declared = {unit.strip().lower() for unit in units if unit and unit.strip()} - _NOT_DECLARED
    if not all(_METRES.fullmatch(unit.replace(".", "")) for unit in declared):
        return {
            "computed": False,
            "source": "dem-vertical-unit-unsupported",
            "reason": "وحدة الارتفاع المعلنة في النموذج ليست المتر أو متضاربة، فلا تُعرَض أرقامه أمتاراً",
        }
    gain, offset = src.scales[0], src.offsets[0]
    if not (math.isfinite(gain) and gain and math.isfinite(offset)):
        return {
            "computed": False,
            "source": "dem-calibration-invalid",
            "reason": "معامل قياس الارتفاع أو إزاحته في النموذج غير صالح",
        }
    if (gain, offset) != (1, 0):
        dem = dem.astype("float64") * gain + offset
    return dem, "m" if declared else None


def compute_slope_aspect(dem_path: str, pixel_size_m: float | None = None) -> dict:
    """يحسب إحصاءات الانحدار (درجات) لملفّ DEM كامل بالفروق المركزيّة، لتخطيط حصاد المياه.

    حجم البكسل من الملفّ نفسه (نظام إحداثيّاته + تحويله)، لكلّ محور على حدة، ولا يُفترَض
    أبداً: افتراض ٣٠م كان يُرجِع 5.7° بدل 16.7° لملفّ بدقّة ١٠م. ``pixel_size_m`` تصريحٌ
    يُقارَن بالملفّ ولا يحلّ محلّه؛ مخالفته أو تعذّر الاشتقاق ⇒ ``computed: False``.
    """
    try:
        import numpy as np
        import rasterio
        from raster_pixel_processing import _ground_pixel_size_m
        from tile_render import read_measured
    except ImportError:
        return {"computed": False, "reason": "numpy/rasterio غير متوفّر — يُحسب في التشغيل"}

    # صدق: DEM مفقود/غير مقروء ⇒ مظروف «غير محسوب» صريح لا استثناء (تدقيق 2026-07-05).
    # الـdocstring يعِد بـ«يُبلّغ»؛ فتح ملفّ مفقود مباشرةً كان يرفع RasterioIOError.
    if not dem_path or not os.path.isfile(dem_path):
        return {"computed": False, "reason": f"مصدر DEM غير موجود: {dem_path or '—'}"}
    try:
        with rasterio.open(dem_path) as src:
            # masked=True يحترم nodata من بيانات DEM الوصفيّة (مثل -32768/-9999): بدونه
            # يُعامَل الحارس كارتفاعٍ حقيقيّ (isfinite لا يمسكه) فيفسد الإحصاء ويخترع تدرّجاً.
            dem = read_measured(src)
            calibrated = dem_calibration(src, dem)
            if isinstance(calibrated, dict):
                return calibrated
            dem, _unit = calibrated
            spacing = _ground_pixel_size_m(src.crs, src.transform, src.shape)
    except rasterio.errors.RasterioIOError as e:
        return {"computed": False, "reason": f"تعذّر قراءة DEM: {type(e).__name__}"}

    if spacing is None:
        return {
            "computed": False,
            "source": "dem-resolution-unavailable",
            "reason": "لا يُعرَف حجم البكسل بالأمتار من ملفّ DEM — لا يُحسَب انحدار بدقّة مفترَضة",
        }
    size = {"x": round(spacing[0], 3), "y": round(spacing[1], 3)}
    low, high = min(spacing), max(spacing)
    if pixel_size_m is not None and not (
        low * (1 - _NOMINAL_PIXEL_TOLERANCE)
        <= pixel_size_m
        <= high * (1 + _NOMINAL_PIXEL_TOLERANCE)
    ):
        return {
            "computed": False,
            "source": "dem-pixel-size-mismatch",
            "pixel_size_m": size,
            "reason": "حجم البكسل المُرسَل يخالف حجمه في ملفّ DEM",
        }

    if dem.ndim != 2 or min(dem.shape) < 2:
        return _no_gradient_support_envelope()
    dzdx = np.gradient(dem, spacing[0], axis=1)
    dzdy = np.gradient(dem, spacing[1], axis=0)
    slope_deg = np.degrees(np.arctan(np.sqrt(dzdx**2 + dzdy**2)))

    sv = slope_deg[np.isfinite(dem) & np.isfinite(slope_deg)]
    if not sv.size:
        return _no_gradient_support_envelope()
    return {
        "computed": True,
        "pixel_size_m": size,
        "slope_deg": {
            "min": float(np.min(sv)),
            "max": float(np.max(sv)),
            "mean": float(np.mean(sv)),
        },
        "flat_pct": float((sv < 2).sum() / sv.size * 100),
        "steep_pct": float((sv > 15).sum() / sv.size * 100),
        "note": "الانحدار<2° مناسب للريّ السطحي؛ >15° يحتاج مدرّجات/حصاد مياه",
    }


def _preview_surface(dem, dx, dy):
    """Bound the preview, retaining holes. No inference across invalid source cells."""
    import numpy as np

    if not all(math.isfinite(v) and v > 0 for v in (dx, dy)):
        return None
    h, w = dem.shape
    sy, sx = math.ceil(h / 48), math.ceil(w / 48)
    rows, cols = h // sy, w // sx
    if min(rows, cols) < 2:
        return None
    blocks = dem[: rows * sy, : cols * sx].reshape(rows, sy, cols, sx)
    valid = np.isfinite(blocks).all(axis=(1, 3))
    # Never triangulate a block touching an unmeasured cell.
    if not (valid[1:, 1:] & valid[1:, :-1] & valid[:-1, 1:] & valid[:-1, :-1]).any():
        return None
    means = np.where(valid[:, None, :, None], blocks, 0).mean(axis=(1, 3), dtype="float64")
    return {
        "dx_m": dx * sx,
        "dy_m": dy * sy,
        # Cells averaged into one point, and whole cells left out at the south and east edges.
        "block": [sy, sx],
        "left_out": [h - rows * sy, w - cols * sx],
        "rows_m": [
            [round(float(z), 3) if ok else None for z, ok in zip(line, mask, strict=True)]
            for line, mask in zip(means, valid, strict=True)
        ],
    }


def _lonlat_grid(affine, crs, surface: dict) -> dict:
    """Where the drawn points stand on the earth: the first one and one step east and south.

    A projected model is not a grid of degrees. The steps are kept only if they put every corner
    and the middle within a tenth of a step of where the model has them.
    """
    import numpy as np
    from rasterio.errors import RasterioError
    from rasterio.warp import transform

    sy, sx = surface["block"]
    h, w = len(surface["rows_m"]), len(surface["rows_m"][0])
    at = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1), ((w - 1) / 2, (h - 1) / 2)]
    xs, ys = zip(*(affine * ((i + 0.5) * sx, (j + 0.5) * sy) for i, j in at), strict=True)
    try:
        places = np.column_stack(transform(crs, "EPSG:4326", list(xs), list(ys))[:2])
        first = places[0]
        steps = np.array([(places[1] - first) / (w - 1), (places[2] - first) / (h - 1)])
        off = np.linalg.solve(steps.T, (places - first).T).T - at
        if not np.isfinite(off).all() or np.abs(off).max() > 0.1:
            return {}
    except (ValueError, ArithmeticError, np.linalg.LinAlgError, RasterioError):
        return {}
    return {
        "lonlat": {"first": first.tolist(), "east": steps[0].tolist(), "south": steps[1].tolist()}
    }


def compute_field_terrain(
    dem_path: str | None,
    bbox: list[float] | None = None,
    pixel_size_m: float = 30.0,
    poly: list | None = None,
    include_surface: bool = False,
) -> dict:
    """يحسب إحصاءات تضاريس حقل (ارتفاع + انحدار/اتّجاه) من DEM مقصوصٍ على bbox الحقل.

    الأساس الصادق لعرض التضاريس: يقصّ نموذج الارتفاع على مربّع إحاطة الحقل
    (lon/lat, EPSG:4326) ثمّ يحسب إحصاءات الارتفاع والانحدار بالفروق المركزيّة. لا تلفيق:
      • لا DEM مُهيّأ/موجود ⇒ ``{computed: false, source: 'dem-not-configured'}``.
      • لا bbox للحقل ⇒ ``{computed: false, source: 'field-bbox-unavailable'}`` (لا
        نحسب إحصاءات إقليميّة ونلصقها بالحقل).
      • numpy/rasterio غير متوفّرة ⇒ يُبلّغ (تُحسب في التشغيل).
    """
    try:
        import numpy as np
        import rasterio
        from raster_pixel_processing import _ground_pixel_size_m
        from tile_render import read_field_window
    except ImportError:
        return {
            "computed": False,
            "source": "runtime-libs-missing",
            "reason": "numpy/rasterio غير متوفّر — يُحسب في التشغيل",
        }

    if not dem_path or not os.path.isfile(dem_path):
        return {
            "computed": False,
            "source": "dem-not-configured",
            "reason": f"مصدر DEM غير مُهيّأ/موجود: {dem_path or '—'}",
        }
    if not bbox or len(bbox) != 4:
        return {
            "computed": False,
            "source": "field-bbox-unavailable",
            "reason": "مربّع إحاطة الحقل غير متاح — لا نحسب تضاريس إقليميّة كأنّها للحقل",
        }
    if poly is not None and not _boundary_is_valid(poly):
        # حدّ شاذّ (حلقة دون ٤ إحداثيّات/إحداثيّة غير منتهية) ⇒ رفض لا قصّ مُختزَل: القناع
        # كان يُسقِط الحلقة الشاذّة بصمت فيُحسَب الحقل بلا قصّ (أو بلا ثقبه) كأنّه الحقل.
        return {
            "computed": False,
            "source": "field-geometry-invalid",
            "reason": "حدّ الحقل غير صالح (حلقة دون ٤ إحداثيّات أو إحداثيّة غير منتهية)",
        }

    min_lon, min_lat, max_lon, max_lat = (float(v) for v in bbox)
    # قيمة ابتدائيّة فقط. لم تعد «احتياطيّاً عند تعذّر الاشتقاق»: تعذّر اشتقاق الدقّة
    # صار يُرجِع computed=False (dem-resolution-unavailable) بدل المضيّ بانحدار خاطئ.
    px_x_m = px_y_m = float(pixel_size_m)
    try:
        # A thinned read would take the file's own overviews, whose averages may hold its value for
        # "no data" (one such cell among heights of 100 m gave -2425 m).
        with rasterio.open(dem_path, OVERVIEW_LEVEL="NONE") as src:
            # قراءة موحَّدة: تصحيح CRS (bbox lon/lat ⇒ src.crs قبل النافذة) + سقف حجم.
            # masked=True يحترم nodata (‑32768/‑9999…): بدونه يُحسَب الحارس كارتفاع حقيقيّ
            # فيفسد min/max/mean ويخترع تدرّجاً هائلاً عند حوافّ الفجوات ⇒ انحدار خاطئ.
            box = (min_lon, min_lat, max_lon, max_lat)
            read = read_field_window(src, box, poly_lonlat=poly, cells=True)
            if read is None:
                return {
                    "computed": False,
                    "source": "field-outside-dem",
                    "reason": "الحقل خارج تغطية DEM أو نافذة فارغة",
                }
            dem, scale_x, scale_y, affine = read
            calibrated = dem_calibration(src, dem)
            if isinstance(calibrated, dict):
                return calibrated
            dem, vertical_unit = calibrated
            crs = src.crs
            preview_allowed = (
                include_surface
                and scale_x == scale_y == 1  # a thinned read holds samples, not the model's cells
                and bool(poly)
                and src.crs
                and (
                    src.crs.to_epsg() == 4326
                    or (src.crs.is_projected and src.crs.linear_units in ("metre", "meter"))
                )
                and src.transform.b == src.transform.d == 0
            )
            # صحّة CRS: لا نحسب الانحدار من درجات lat/lon مباشرة. حجم البكسل على الأرض
            # بالأمتار لكلّ محور: DEM مُسقَط (أمتار) ⇒ src.res مباشرةً؛ DEM جغرافيّ (درجات)
            # ⇒ y = res·111320، x = res·111320·cos(lat) (البكسل الأفقيّ أقصر بـcos(lat)).
            # scale_* يضبط الحجم عند تخفيض العيّنة (نافذة كبيرة): البكسل الأرضيّ يكبر بالعامل.
            try:
                xres, yres = (abs(v) for v in src.res)
                if src.crs and src.crs.is_geographic:
                    lat_c = math.radians((min_lat + max_lat) / 2.0)
                    px_x_m = xres * 111320.0 * math.cos(lat_c) * scale_x
                    px_y_m = yres * 111320.0 * scale_y
                else:
                    # Mercator metres are stretched and feet are not metres: measured on the
                    # ground at the field, not at the centre of the whole model.
                    from rasterio.warp import transform

                    lon, lat = (min_lon + max_lon) / 2, (min_lat + max_lat) / 2
                    (x,), (y,) = transform("EPSG:4326", src.crs, [lon], [lat])
                    at_field = src.transform * rasterio.Affine.translation(
                        *(~src.transform * (x, y))
                    )
                    ground = _ground_pixel_size_m(src.crs, at_field, (1, 1))
                    if ground is None:
                        raise ValueError("ground size unknown")
                    px_x_m, px_y_m = ground[0] * scale_x, ground[1] * scale_y
            except (TypeError, ValueError, AttributeError) as e:
                # SILENT-EXCEPTION-HANDLERS-11-01 — أخطر المواضع الأحد عشر: هذا الفرع
                # هو **تصحيح CRS** الذي يقول التعليق أعلاه إنّه إلزاميّ («لا نحسب
                # الانحدار من درجات lat/lon مباشرة»). وابتلاعه كان يُسقِط الحساب إلى
                # `pixel_size_m` القادم من المُستدعي، ثمّ يمضي فيُرجِع `computed: True`
                # بانحدار **خاطئ يبدو معقولاً**.
                #
                # وهذا يناقض عقد الدالّة نفسها: كلّ إخفاق شقيق (runtime-libs-missing ·
                # dem-not-configured · field-bbox-unavailable · field-outside-dem ·
                # dem-read-failed) يُرجِع `computed: False` بسبب صريح. هذا المسار وحده
                # كان يُرجِع جواباً خاطئاً بزيّ جواب صحيح — تناقض عقد لا قرار منتج.
                #
                # fail-closed: لا رقم أفضل من رقم كاذب. و`AttributeError` تبقى ملتقَطة
                # عمداً (غياب `src.res`/`src.crs` عطب بنيويّ في الـDEM) لكنّها تُصنَّف
                # الآن صراحةً بدل أن تتحوّل انحداراً مخترَعاً.
                return {
                    "computed": False,
                    "source": "dem-resolution-unavailable",
                    "reason": (
                        "تعذّر اشتقاق دقّة البكسل الأرضيّة من الـDEM "
                        f"({type(e).__name__}) — لا يُحسَب انحدار بدقّة غير مُثبَتة"
                    ),
                }
    except rasterio.errors.RasterioIOError as e:
        return {
            "computed": False,
            "source": "dem-read-failed",
            "reason": f"تعذّر قراءة DEM: {type(e).__name__}",
        }

    if dem.size == 0:
        return {
            "computed": False,
            "source": "field-outside-dem",
            "reason": "مربّع إحاطة الحقل خارج تغطية DEM",
        }

    finite = np.isfinite(dem)
    ev = dem[finite]
    if not ev.size:
        return {
            "computed": False,
            "source": "dem-no-valid-pixels",
            "reason": "لا توجد قياسات ارتفاع صالحة داخل نطاق الحقل",
        }
    if dem.ndim != 2 or min(dem.shape) < 2:
        return _no_gradient_support_envelope()
    dzdx = np.gradient(dem, max(px_x_m, 1e-6), axis=1)
    dzdy = np.gradient(dem, max(px_y_m, 1e-6), axis=0)
    slope_deg = np.degrees(np.arctan(np.sqrt(dzdx**2 + dzdy**2)))
    aspect = np.degrees(np.arctan2(dzdy, -dzdx))
    aspect = np.where(
        aspect < 0, 90.0 - aspect, np.where(aspect > 90.0, 360.0 - aspect + 90.0, 90.0 - aspect)
    )
    sv = slope_deg[np.isfinite(dem) & np.isfinite(slope_deg)]
    if not sv.size:
        # ارتفاعات صالحة لكن معزولة (لا جار صالح على أحد المحورين) ⇒ لا انحدار مَقيس.
        return _no_gradient_support_envelope()

    # الاتّجاه الغالب (8 جهات) للجريان السطحيّ.
    dirs = ["شمال", "شمال شرق", "شرق", "جنوب شرق", "جنوب", "جنوب غرب", "غرب", "شمال غرب"]
    av = aspect[np.isfinite(dem) & np.isfinite(slope_deg) & np.isfinite(aspect)]
    dominant_aspect = None
    if av.size:
        # متوسّط دائريّ (الاتّجاه كمّيّة زاويّة): المتوسّط الخطّيّ لزوايا حول 0/360 يعطي
        # عكس الاتّجاه (350° و10° ⇒ خطّيّ=180°=جنوب، والصحيح=0°=شمال). atan2(mean sin, mean cos).
        ar = np.radians(av)
        mean_ang = np.degrees(np.arctan2(np.mean(np.sin(ar)), np.mean(np.cos(ar)))) % 360
        idx = int((mean_ang + 22.5) // 45) % 8
        dominant_aspect = dirs[idx]

    surface = _preview_surface(dem, px_x_m, px_y_m) if preview_allowed else None
    return {
        "computed": True,
        "source": "dem",
        **(
            {
                "surface": surface
                | {"vertical_unit": vertical_unit}
                | _lonlat_grid(affine, crs, surface)
            }
            if surface
            else {}
        ),
        "elevation_m": {
            "min": float(np.min(ev)) if ev.size else None,
            "max": float(np.max(ev)) if ev.size else None,
            "mean": float(np.mean(ev)) if ev.size else None,
        },
        "slope_deg": {
            "min": float(np.min(sv)),
            "max": float(np.max(sv)),
            "mean": float(np.mean(sv)),
        },
        "flat_pct": float((sv < 2).sum() / sv.size * 100),
        "steep_pct": float((sv > 15).sum() / sv.size * 100),
        "dominant_aspect": dominant_aspect,
        "note": "الانحدار<2° مناسب للريّ السطحي؛ >15° يحتاج مدرّجات/حصاد مياه",
    }


def classify_water_harvesting(slope_deg_mean: float) -> dict:
    """يصنّف ملاءمة حصاد المياه حسب الانحدار (إرشادي زراعي).

    صدق: عتبات إرشاديّة من أدبيّات حصاد المياه؛ القرار النهائي ميداني.
    """
    if slope_deg_mean < 2:
        technique = "أحواض مستوية (basin) — انحدار منخفض"
        suitability = "ممتاز للريّ السطحي"
    elif slope_deg_mean < 8:
        technique = "مصاطب كنتوريّة (contour) + خطوط جريان"
        suitability = "جيّد لحصاد المياه الكنتوري"
    elif slope_deg_mean < 15:
        technique = "مدرّجات (terraces) — تقليديّ يمني"
        suitability = "يحتاج مدرّجات لمنع الانجراف"
    else:
        technique = "مدرّجات حجريّة + سدود ترابيّة صغيرة"
        suitability = "حادّ — حصاد مياه مكثّف ضروري"
    return {
        "slope_deg_mean": round(slope_deg_mean, 1),
        "recommended_technique": technique,
        "suitability": suitability,
        "note": "إرشادي من أدبيّات حصاد المياه — تحقّق ميداني مطلوب",
    }


def interpret_terrain_for_agronomy(terrain: dict) -> dict | None:
    """يربط إحصاءات التضاريس بقرارات زراعيّة إرشاديّة (خطر تعرية/سيولة/إجراءات).

    من إحصاء ``compute_field_terrain`` المحسوب (slope_deg + dominant_aspect). لا يُنتِج
    شيئاً إن لم يُحسَب التضاريس (``computed:false``) — لا تلفيق قرار بلا بيانات. العتبات
    من أدبيّات تعرية التربة/ملاءمة الآليّات (٪ ميل)؛ القرار النهائيّ ميدانيّ (إرشاديّ).
    """
    if not terrain or not terrain.get("computed"):
        return None
    mean_deg = float((terrain.get("slope_deg") or {}).get("mean") or 0.0)
    max_deg = float((terrain.get("slope_deg") or {}).get("max") or 0.0)
    mean_pct = round(math.tan(math.radians(mean_deg)) * 100.0, 1)
    max_pct = round(math.tan(math.radians(max_deg)) * 100.0, 1)
    aspect = terrain.get("dominant_aspect")

    # خطر التعرية (٪ ميل — عتبات أدبيّات حفظ التربة).
    if mean_pct < 2:
        erosion = "very_low"
    elif mean_pct < 5:
        erosion = "low"
    elif mean_pct < 10:
        erosion = "medium"
    elif mean_pct < 15:
        erosion = "high"
    else:
        erosion = "severe"

    # ملاءمة مرور الآليّات (الحرث/الحصاد): ميل عالٍ ⇒ خطر انقلاب/انزلاق.
    if mean_pct < 8:
        traffic = "low"
    elif mean_pct < 15:
        traffic = "medium"
    else:
        traffic = "high"

    actions: list[str] = []
    if mean_pct >= 5:
        actions.append("فضّل الريّ الكنتوريّ/بالتنقيط على الغمر السطحيّ (ينجرف على المنحدر).")
    if mean_pct >= 10:
        actions.append("أنشئ مصاطب/خطوط كنتور لكسر طول المنحدر وتقليل التعرية.")
    if max_pct >= 20:
        actions.append("ضع نقاط عيّنات تربة إضافيّة في مناطق الميل الأعلى (تربة أرقّ محتملة).")
    if traffic == "high":
        actions.append("قيّد مرور الآليّات الثقيلة في المناطق الحادّة (خطر انزلاق/انضغاط).")
    if aspect in ("جنوب", "جنوب غرب", "جنوب شرق"):
        actions.append("الجهات الجنوبيّة أكثر تبخّراً — راجع جدولة الريّ فيها.")
    if not actions:
        actions.append("التضاريس شبه مستوية — لا قيود انحدار خاصّة؛ تابع الممارسة المعتادة.")

    return {
        "mean_slope_pct": mean_pct,
        "max_slope_pct": max_pct,
        "dominant_aspect": aspect,
        "erosion_risk": erosion,
        "trafficability_risk": traffic,
        "recommended_actions": actions,
        "note": "إرشاديّ من أدبيّات حفظ التربة/ملاءمة الآليّات — لا يُغني عن الفحص الميدانيّ.",
    }
