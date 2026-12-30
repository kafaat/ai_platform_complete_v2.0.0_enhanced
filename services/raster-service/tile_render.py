"""
tile_render.py — تصيير بلاطات XYZ ديناميكيّة (TiTiler-style) من COG مقصوص.

يحسب حدود بلاطة slippy-map (z/x/y) في Web-Mercator (EPSG:3857)، يقرأ/يعيد
إسقاط COG المؤشّر إلى مصفوفة 256×256 لتلك البقعة، يطبّق خريطة ألوان (RGBA
lookup يدويّ — بلا matplotlib)، ويُرجِع بايتات PNG. البكسلات بلا بيانات
(NaN / خارج الحقل المقصوص) تصبح شفّافة تماماً (alpha=0).

لا يدّعي بيانات غير متوفّرة: عند تعذّر القراءة/التصيير يُرجِع None، والمسار
في main يخدم بلاطة شفّافة (لا 500).
"""

from __future__ import annotations

import math
import struct
import zlib

from object_store import StoreUnavailable, open_image

TILE_SIZE = 256
WEB_MERCATOR_R = 6378137.0
# نصف محيط الأرض بالمتر (حدّ Web-Mercator على ±)
_ORIGIN_SHIFT = math.pi * WEB_MERCATOR_R

# سقف افتراضيّ لأبعاد نافذة القراءة (بكسل/محور): يمنع تحميل نافذة ضخمة (ذاكرة/زمن) عند
# bbox كبير أو raster عالي الدقّة — يُخفَّض بالعيّنة عند القراءة عبر out_shape.
MAX_READ_DIM = int(__import__("os").getenv("RASTER_MAX_READ_DIM", "2048"))


def _boundary_polygons(poly_lonlat) -> list[list]:
    """يطبّع الحدّ إلى ``[[خارجيّة, ثقب…], …]`` حسب عمق التداخل.

    عمق 2 = حلقة واحدة · عمق 3 = حلقات خارجيّة لأجزاء (اتّحاد، الشكل الموروث) · عمق 4 =
    مضلّعات بثقوب (``terrain_analysis.field_terrain_extent`` حين في الحقل ثقب). غير ذلك ⇒ [].
    """
    depth, node = 0, poly_lonlat
    while isinstance(node, (list, tuple)) and node:
        depth += 1
        node = node[0]
    if depth == 2:
        return [[poly_lonlat]]
    if depth == 3:
        return [[ring] for ring in poly_lonlat]
    if depth == 4:
        return [list(part) for part in poly_lonlat]
    return []


def mask_array_by_polygon(arr, transform, src_crs, poly_lonlat):
    """يقنّع مصفوفة: خارج **مضلّع الحقل** ⇒ ``NaN`` (قصّ على حدّ الحقل لا مربّع الإحاطة).

    ``poly_lonlat``: حلقة [lng,lat] بـEPSG:4326، أو **قائمة حلقات** لحقل متعدّد الأجزاء
    (MultiPolygon: الحلقات الخارجيّة لكلّ جزء؛ الداخل = اتّحادها)، أو **قائمة مضلّعات**
    ``[[خارجيّة, ثقب…], …]`` فيُقنَّع الثقب (الداخل = الخارجيّة ناقص ثقوبها، ثمّ اتّحاد الأجزاء).
    ``transform``: أفين المصفوفة في ``src_crs``. يُعاد إسقاط كلّ حلقة إلى ``src_crs`` ثمّ
    ``geometry_mask``. حلقة دون ٣ نقاط بلا مساحة فتُهمَل (لا تغيّر القناع)؛ التحقّق من صحّة
    الهندسة مسؤوليّة المُستدعي (``terrain_analysis`` يرفضها ``computed=false``). صدق: فشل القناع ⇒
    ``ValueError`` (fail-closed؛ لا تُعاد المصفوفة غير المقصوصة كأنّها إحصاء الحقل). يُعيد نسخة مقنّعة."""
    if not poly_lonlat:
        return arr
    parts = []
    for part in _boundary_polygons(poly_lonlat):
        rings = [r for r in part if r and len(r) >= 3]
        if rings and rings[0] is part[0]:  # خارجيّة بلا مساحة ⇒ الجزء كلّه بلا مساحة
            parts.append(rings)
    if not parts:
        return arr
    try:
        import numpy as np
        from rasterio.features import geometry_mask

        def _ring_in_src(raw):
            ring = [[float(p[0]), float(p[1])] for p in raw]
            if ring[0] != ring[-1]:
                ring.append(ring[0])  # GeoJSON يتطلّب حلقة مغلقة
            if src_crs is not None and src_crs.to_epsg() != 4326:
                from rasterio.warp import transform as _wt

                xs = [p[0] for p in ring]
                ys = [p[1] for p in ring]
                rx, ry = _wt("EPSG:4326", src_crs, xs, ys)
                ring = [[rx[i], ry[i]] for i in range(len(rx))]
            return ring

        geoms = [
            {"type": "Polygon", "coordinates": [_ring_in_src(r) for r in rings]} for rings in parts
        ]
        # invert=False ⇒ True خارج كلّ المضلّعات (والثقوب خارجها)؛ نملأ الخارج بـNaN.
        outside = geometry_mask(geoms, out_shape=arr.shape, transform=transform, invert=False)
        out = arr.copy()
        out[outside] = np.nan
        return out
    except Exception as exc:  # noqa: BLE001 — fail closed: never the unclipped array
        # Returning ``arr`` here published whole-window statistics (pixels outside the
        # field) as field statistics. Every caller already turns a read failure into an
        # honest "not computed" outcome.
        raise ValueError(f"polygon_mask_failed: {type(exc).__name__}") from exc


def whole_cells(window):
    """``window`` grown to whole cells: one that starts inside a cell makes GDAL repeat one cell
    and skip another, which reads as a flat step on an even slope."""
    from rasterio.windows import Window

    col, row = math.floor(window.col_off + 1e-6), math.floor(window.row_off + 1e-6)
    right = math.ceil(window.col_off + window.width - 1e-6)
    bottom = math.ceil(window.row_off + window.height - 1e-6)
    return Window(col, row, right - col, bottom - row)


def read_measured(src, **read):
    """Heights as float32, ``NaN`` where nothing was measured: outside the file's mask, and where
    the value is no number or the one declared for "no data". A file's own mask silences that declaration, so a
    cell of -9999 it calls valid would be a height."""
    import numpy as np

    band = src.read(1, masked=True, **read)
    values = band.astype("float32").filled(np.nan)
    if src.nodata is not None:
        values[band.data == src.nodata] = np.nan
    values[~np.isfinite(values)] = np.nan
    return values


def _read_valid(src, **read):
    """Band 1 as float32, ``NaN`` outside the file's mask."""
    import numpy as np

    return src.read(1, masked=True, **read).astype("float32").filled(np.nan)


def read_field_window(
    src, lonlat_bbox, *, max_dim: int = MAX_READ_DIM, poly_lonlat=None, cells: bool = False
):
    """يقرأ نافذة الحقل من raster مفتوح مع **تصحيح CRS** و**سقف حجم** و**قصّ اختياريّ على
    مضلّع الحقل** — مسار القراءة الموحَّد لكلّ الإحصاءات المتجهيّة (تضاريس/تربة/مناطق).

    - يُعيد إسقاط ``lonlat_bbox`` (EPSG:4326) إلى ``src.crs`` قبل ``from_bounds`` حين لا
      يكون المصدر بـEPSG:4326 (وإلّا نافذة خاطئة على raster مُسقَط: UTM/Homolosine…).
    - ``cells``: خلايا المصدر كما هي (للتضاريس، حيث يُحسَب الفرق بين خليّة وجارتها). أمّا مصدرٌ
      خليّتُه أوسع من الحقل (تربة 250م) فقد لا يقع مركزُ خليّةٍ داخل الحقل، فيبقى بلا هذا القيد.
    - يسقف أبعاد القراءة عند ``max_dim`` (تخفيض عيّنة عند القراءة) لتفادي نافذة ضخمة.
    - إن مُرِّر ``poly_lonlat`` (حلقة/حلقات/مضلّعات بثقوب، انظر ``mask_array_by_polygon``) قصّ
      خارج المضلّع وداخل ثقوبه إلى ``NaN`` (حدّ الحقل لا bbox).
    - يُعيد ``(arr, scale_x, scale_y)``: arr float32 بـ``NaN`` للـnodata، وscale = أبعاد
      النافذة ÷ أبعاد المخرَج (عامل التخفيض؛ 1.0 بلا تخفيض) كي يضبط المُستدعي حجم البكسل.
      يُعيد ``None`` عند فشل القراءة أو نافذة فارغة (لا تلفيق).
      ومع ``cells`` عنصرٌ رابع: أفينُ المصفوفة المُعادة نفسها في ``src.crs``.
    """
    import numpy as np
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import Window, from_bounds

    minx, miny, maxx, maxy = (float(v) for v in lonlat_bbox)
    # Bounds are EPSG:4326, never coordinates in an unidentified raster CRS.
    if src.crs is None:
        return None
    try:
        if src.crs.to_epsg() != 4326:
            minx, miny, maxx, maxy = transform_bounds("EPSG:4326", src.crs, minx, miny, maxx, maxy)
    except Exception:  # noqa: BLE001 — no fallback across coordinate systems
        return None
    try:
        window = from_bounds(minx, miny, maxx, maxy, transform=src.transform)
        # Rasterio clips non-boundless reads to the dataset. Clip before computing
        # the affine and scale so the mask describes the pixels actually read.
        asked, window = window, window.intersection(Window(0, 0, src.width, src.height))
        if cells:
            asked, window = whole_cells(asked), whole_cells(window)
        win_w, win_h = float(window.width), float(window.height)
        if win_w <= 0 or win_h <= 0:
            return None
        wt = src.window_transform(window)  # أفين النافذة في src.crs
        read = read_measured if cells else _read_valid
        if win_w <= max_dim and win_h <= max_dim:
            arr = read(src, window=window)
            sx = sy = 1.0
            eff_t = wt
            if cells and poly_lonlat and max(asked.width, asked.height) <= max_dim:
                # The part of the field beyond the model is a gap, not a smaller field.
                above, left = window.row_off - asked.row_off, window.col_off - asked.col_off
                below, right = asked.height - above - win_h, asked.width - left - win_w
                sides = ((int(above), int(below)), (int(left), int(right)))
                arr = np.pad(arr, sides, constant_values=np.nan)
                eff_t = src.window_transform(asked)
        else:
            out_w = int(min(max_dim, math.ceil(win_w)))
            out_h = int(min(max_dim, math.ceil(win_h)))
            arr = read(src, window=window, out_shape=(out_h, out_w))
            sx, sy = win_w / out_w, win_h / out_h
            eff_t = wt * rasterio.Affine.scale(sx, sy)  # أفين المصفوفة المُخفَّضة
        if poly_lonlat:
            arr = mask_array_by_polygon(arr, eff_t, src.crs, poly_lonlat)
            if cells:
                # Edge cells whose centre is outside the field are no neighbours to measure
                # against. By the boundary alone: unmeasured ground inside it stays a gap.
                field = np.zeros(arr.shape, dtype="float32")
                field = np.isfinite(mask_array_by_polygon(field, eff_t, src.crs, poly_lonlat))
                if field.any():
                    rows, cols = np.flatnonzero(field.any(1)), np.flatnonzero(field.any(0))
                    arr = arr[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]
                    eff_t *= rasterio.Affine.translation(int(cols[0]), int(rows[0]))
        return (arr, sx, sy, eff_t) if cells else (arr, sx, sy)
    except Exception:  # noqa: BLE001
        return None


# ─── حسابات slippy-map (XYZ → حدود EPSG:3857) ──────────────────────
def tile_bounds_3857(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """حدود بلاطة XYZ في Web-Mercator (EPSG:3857) بالمتر.

    يُرجِع (minx, miny, maxx, maxy). يستخدم رياضيّات slippy-map القياسيّة:
    عدد البلاطات لكلّ محور = 2**z، والإحداثيّات من -ORIGIN_SHIFT إلى +ORIGIN_SHIFT.
    """
    n = 2**z
    tile_span = (2.0 * _ORIGIN_SHIFT) / n
    minx = -_ORIGIN_SHIFT + x * tile_span
    maxx = -_ORIGIN_SHIFT + (x + 1) * tile_span
    # محور y في XYZ يبدأ من الأعلى (الشمال) إلى الأسفل
    maxy = _ORIGIN_SHIFT - y * tile_span
    miny = _ORIGIN_SHIFT - (y + 1) * tile_span
    return minx, miny, maxx, maxy


def _lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    """يحوّل lon/lat إلى رقم بلاطة (x, y) عند تكبير z (slippy-map قياسي)."""
    n = 2**z
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(max(-85.05112878, min(85.05112878, lat)))
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


# ─── خرائط الألوان (RGBA lookup يدويّ — بلا matplotlib) ─────────────
# تدرّج NDVI: أحمر (نبات ضعيف) → أصفر → أخضر (نبات قويّ).
_NDVI_STOPS = [
    (0.00, (165, 0, 38)),  # أحمر داكن
    (0.20, (215, 48, 39)),  # أحمر
    (0.35, (244, 109, 67)),  # برتقالي
    (0.50, (253, 174, 97)),  # برتقالي فاتح
    (0.60, (254, 224, 139)),  # أصفر
    (0.70, (217, 239, 139)),  # أخضر مصفرّ
    (0.80, (166, 217, 106)),  # أخضر فاتح
    (0.90, (102, 189, 99)),  # أخضر
    (1.00, (26, 152, 80)),  # أخضر داكن
]


def _interp_stops(t: float, stops) -> tuple[int, int, int]:
    """يستيفي لوناً من قائمة محطّات (position[0..1], (r,g,b)) عند t∈[0,1]."""
    if t <= stops[0][0]:
        return stops[0][1]
    if t >= stops[-1][0]:
        return stops[-1][1]
    for i in range(1, len(stops)):
        p0, c0 = stops[i - 1]
        p1, c1 = stops[i]
        if t <= p1:
            f = (t - p0) / (p1 - p0) if p1 > p0 else 0.0
            return (
                int(round(c0[0] + (c1[0] - c0[0]) * f)),
                int(round(c0[1] + (c1[1] - c0[1]) * f)),
                int(round(c0[2] + (c1[2] - c0[2]) * f)),
            )
    return stops[-1][1]


# نطاق المؤشّر الافتراضي ومعكوسيّة التدرّج لكلّ مؤشّر.
# salinity/ndsi: قيمة عالية = أسوأ → نعكس التدرّج (عالٍ = أحمر).
_INDEX_DOMAIN = {
    "ndvi": (-0.2, 0.9, False),
    "evi": (-0.2, 0.9, False),
    "ndmi": (-0.3, 0.6, False),
    "ndwi": (-0.5, 0.5, False),
    "ndsi": (-0.1, 0.6, True),
    "salinity": (-0.1, 0.6, True),
    # المؤشّرات الموسّعة (Sprint 5b)
    "ndre": (-0.1, 0.6, False),  # red-edge — نطاق أضيق من NDVI
    "msavi": (-0.2, 0.9, False),  # مثل NDVI (تصحيح تربة)
    "moisture": (-0.3, 0.6, False),  # NDMI-style: عالٍ = رطب (أخضر)
    # مؤشّرات مُضافة للقائمة المنسدلة (نطاقات دقيقة بدل الافتراضيّ NDVI):
    "savi": (-0.2, 0.9, False),  # غطاء مُعدَّل للتربة — مثل NDVI
    "gndvi": (-0.2, 0.9, False),  # غطاء أخضر — مثل NDVI
    "msi": (0.4, 1.6, True),  # إجهاد مائيّ B11/B08: عالٍ = إجهاد (أحمر) ⇒ نعكس
    # ─ المؤشّرات المتقدّمة (top-20): نطاقات دقيقة بدل الافتراضيّ NDVI. بلا نطاق صحيح كانت
    # reci/gci (نِسَب 0..~5) تُقصَّر كلّها إلى قمّة المقياس فتظهر بلون مُشبَع واحد بلا معنًى.
    "reci": (0.0, 5.0, False),  # Chlorophyll Red-Edge = B08/B05−1 (~0..6): عالٍ = يخضور أعلى
    "gci": (0.0, 5.0, False),  # Green Chlorophyll = B08/B03−1 (~0..8): عالٍ = يخضور أعلى
    "arvi": (-0.2, 0.9, False),  # مقاوم للغلاف الجوّيّ — مدى NDVI (−1..1)
    "sipi": (0.0, 2.0, False),  # Structure Insensitive Pigment (~0.8..1.8 للنبات الصحّيّ)
    "nbr": (-0.5, 0.9, False),  # Normalized Burn Ratio (−1..1): نبات صحّيّ عالٍ (أخضر)
    "ccci": (0.0, 1.0, False),  # Canopy Chlorophyll = NDRE/NDVI (~0..1.5)
    "vari": (-0.2, 0.7, False),  # Visible ARI (−1..1): غطاء أخضر عالٍ
    "gli": (-0.2, 0.5, False),  # Green Leaf Index (−1..1): نبات موجب
    # Bare Soil Index: عالٍ = تربة عارية (سيّئ للغطاء) ⇒ نعكس (عالٍ = أحمر).
    "bsi": (-0.5, 0.5, True),
    # إجهاد مائيّ حراريّ (Landsat): CWSI وTVDI بتعريفهما 0..1، عالٍ = إجهاد/جفاف ⇒ نعكس —
    # مطابق لـfield_change_summary.HIGHER_IS_WORSE (msi/cwsi/tvdi).
    "cwsi": (0.0, 1.0, True),
    "tvdi": (0.0, 1.0, True),
}


def index_legend(index: str) -> dict:
    """Return honest rendering metadata for a raster index.

    The frontend uses this to keep the legend/range synchronized with the
    actual tile renderer. Unknown indices fall back to the renderer default.
    """
    vmin, vmax, invert = _INDEX_DOMAIN.get(index, (-0.2, 0.9, False))
    return {
        "index": index,
        "vmin": float(vmin),
        "vmax": float(vmax),
        "invert": bool(invert),
        "palette": "RdYlGn_reversed" if invert else "RdYlGn",
        "nodata_alpha": 0,
    }


def colorize(arr, index: str):
    """يحوّل مصفوفة مؤشّر (float، NaN=خارج الحقل) إلى مصفوفة RGBA uint8.

    NaN → (0,0,0,0) شفّاف. القيم الصالحة → تدرّج المؤشّر مع alpha=255.
    يُرجِع مصفوفة numpy بالشكل (H, W, 4).
    """
    import numpy as np

    vmin, vmax, invert = _INDEX_DOMAIN.get(index, (-0.2, 0.9, False))
    h, w = arr.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)

    finite = np.isfinite(arr)
    if not finite.any():
        return rgba  # كلّه شفّاف

    # طبّع إلى [0,1] ضمن النطاق
    norm = np.clip((arr - vmin) / (vmax - vmin), 0.0, 1.0)
    if invert:
        norm = 1.0 - norm

    # جدول lookup مسبق (256 درجة) لتسريع التلوين بلا حلقة لكلّ بكسل
    lut = np.zeros((256, 3), dtype=np.uint8)
    for i in range(256):
        lut[i] = _interp_stops(i / 255.0, _NDVI_STOPS)

    idx = np.zeros((h, w), dtype=np.uint8)
    idx[finite] = np.clip(np.round(norm[finite] * 255.0), 0, 255).astype(np.uint8)
    rgb = lut[idx]  # (H, W, 3)

    rgba[..., 0] = rgb[..., 0]
    rgba[..., 1] = rgb[..., 1]
    rgba[..., 2] = rgb[..., 2]
    rgba[..., 3] = np.where(finite, 255, 0).astype(np.uint8)
    return rgba


# ─── ترميز PNG (يدويّ بـzlib — بلا PIL في مسار التشغيل) ─────────────
def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def encode_png_rgba(rgba) -> bytes:
    """يرمّز مصفوفة RGBA uint8 (H, W, 4) إلى بايتات PNG (color type 6).

    ترميز يدويّ بـzlib — لا يحتاج PIL في مسار التشغيل. كلّ صفّ مسبوق بـ
    بايت filter=0 (None).
    """
    import numpy as np

    rgba = np.ascontiguousarray(rgba.astype(np.uint8))
    h, w = rgba.shape[0], rgba.shape[1]

    # افتراض filter 0 لكلّ صفّ
    raw = bytearray()
    row_bytes = rgba.reshape(h, w * 4)
    for r in range(h):
        raw.append(0)
        raw.extend(row_bytes[r].tobytes())

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)  # 8-bit, RGBA
    idat = zlib.compress(bytes(raw), 9)
    return sig + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _has_per_dataset_mask(src) -> bool:
    """True if the source declares a per-dataset (GDAL internal) mask band.

    When such a mask exists, passing ``src_nodata`` to ``reproject`` triggers a
    GDAL warning ("Source dataset has both a per-dataset mask band and the warper
    has been also configured with a source nodata value. Only taking into account
    the latter …") — emitted once per warp, flooding the logs. The mask is the
    authoritative validity signal here (we re-apply it via ``_reproject_dataset_mask``),
    so callers omit ``src_nodata`` when this returns True to keep GDAL quiet while
    preserving identical masking. COGs without a mask still rely on ``src_nodata``.
    """
    try:
        from rasterio.enums import MaskFlags

        return any(MaskFlags.per_dataset in flags for flags in src.mask_flag_enums)
    except Exception:  # noqa: BLE001 — probe failure ⇒ treat as no mask (keep src_nodata)
        return False


def _bounded_read_window(src, dst_bounds, dst_crs: str, *, max_dim: int | None = None):
    """نافذة المصدر التي تغطّي حدود الخرج ``dst_bounds`` (في ``dst_crs``) + أبعاد قراءة مسقوفة.

    ``P2-REN-2``: القناع والقيم كانا يُقرآن للمجموعة كلّها (``read_masks(1)``/``read(1)``)
    لبلاطة 256×256 تغطّي جزءاً صغيراً من المصدر. تُعاد ``(window, read_shape, read_transform)``
    كي يقرأ المُستدعي **القناع والقيم عبر النافذة نفسها** بالشكل نفسه:

    - النافذة = حدود الخرج مُعاداً إسقاطها (مُكثَّفة الحوافّ) إلى ``src.crs``، مقرَّبة للخارج
      مع هامش بكسلين لنواة إعادة العيّنة، ومقصوصة على المجموعة.
    - ``read_shape`` مسقوف بـ``MAX_READ_DIM`` لكلّ محور (تخفيض عند القراءة، نفس سقف
      ``read_field_window``)؛ ``read_transform`` أفين المصفوفة المقروءة.
    - تعذّر حساب النافذة (CRS بلا رمز/دوران/حدود غير منتهية) ⇒ المجموعة كلّها **لكن
      بالسقف نفسه** — لا قراءة غير محدودة في أيّ فرع.

    يُرجِع ``None`` حين لا تتقاطع حدود الخرج مع المصدر (لا بكسل يُقرأ).
    """
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import Window, from_bounds

    cap = max(1, int(max_dim if max_dim is not None else MAX_READ_DIM))
    pad = 2
    window = Window(0, 0, src.width, src.height)
    try:
        left, bottom, right, top = transform_bounds(dst_crs, src.crs, *dst_bounds, densify_pts=21)
        win = from_bounds(left, bottom, right, top, transform=src.transform)
        col0 = max(0, math.floor(win.col_off) - pad)
        row0 = max(0, math.floor(win.row_off) - pad)
        col1 = min(src.width, math.ceil(win.col_off + win.width) + pad)
        row1 = min(src.height, math.ceil(win.row_off + win.height) + pad)
        if col1 <= col0 or row1 <= row0:
            return None  # لا تقاطع
        window = Window(col0, row0, col1 - col0, row1 - row0)
    except Exception:  # noqa: BLE001 — تعذّر الحساب ⇒ المجموعة كلّها بالسقف أدناه
        pass
    scale = max(window.width / cap, window.height / cap, 1.0)
    out_h = max(1, int(math.ceil(window.height / scale)))
    out_w = max(1, int(math.ceil(window.width / scale)))
    read_transform = src.window_transform(window) @ rasterio.Affine.scale(
        window.width / out_w, window.height / out_h
    )
    return window, (out_h, out_w), read_transform


def _alpha_valid_extent(src, band: int = 4):
    """حدود البكسلات ذات ألفا>0 ``(row_min, row_max, col_min, col_max)`` (max حصريّ) أو ``None``.

    يمسح النطاق بقطع ``MAX_READ_DIM×MAX_READ_DIM`` بدل ``src.read(band)`` للمجموعة كلّها:
    ذاكرة محدودة مع إطار **دقيق** (تخفيض العيّنة قد يُسقط حقلاً صغيراً من حبيبة كاملة).
    """
    import numpy as np
    from rasterio.windows import Window

    step = max(1, int(MAX_READ_DIM))
    row_min = col_min = None
    row_max = col_max = 0
    for r0 in range(0, src.height, step):
        h = min(step, src.height - r0)
        for c0 in range(0, src.width, step):
            w = min(step, src.width - c0)
            valid = src.read(band, window=Window(c0, r0, w, h)) > 0
            rows = np.where(valid.any(axis=1))[0]
            if rows.size == 0:
                continue
            cols = np.where(valid.any(axis=0))[0]
            row_min = r0 + int(rows[0]) if row_min is None else min(row_min, r0 + int(rows[0]))
            col_min = c0 + int(cols[0]) if col_min is None else min(col_min, c0 + int(cols[0]))
            row_max = max(row_max, r0 + int(rows[-1]) + 1)
            col_max = max(col_max, c0 + int(cols[-1]) + 1)
    if row_min is None:
        return None
    return row_min, row_max, col_min, col_max


def _reproject_dataset_mask(src, *, dst_transform, dst_crs: str, out_shape: tuple[int, int], read):
    """Reproject GDAL internal/per-dataset mask to the render grid.

    Some GeoTIFFs contain finite values outside the AOI (for example 0.0) plus a
    valid mask band. Passing only ``src_nodata`` to ``reproject`` can make GDAL
    ignore the mask band, producing opaque dark stripes in tiles/thumbnails.
    Reproject the mask explicitly and apply it after the value warp.

    ``read`` is the ``_bounded_read_window`` result: the mask is read through the
    same bounded window/shape as the values, never the whole dataset (P2-REN-2).

    Fail-closed (P2-REN-1): a mask read/warp failure **propagates**. It used to be
    swallowed into ``None`` — and a 3-band RGB source, whose only validity signal is
    this mask, then kept its fabricated ``alpha=255`` everywhere (black opaque pixels
    outside the source). Undeterminable validity ⇒ the caller renders nothing.
    """
    import numpy as np
    from rasterio.warp import Resampling, reproject

    window, read_shape, read_transform = read
    src_mask = src.read_masks(1, window=window, out_shape=read_shape)
    dst_mask = np.zeros(out_shape, dtype="uint8")
    reproject(
        source=src_mask,
        destination=dst_mask,
        src_transform=read_transform,
        src_crs=src.crs,
        dst_transform=dst_transform,
        dst_crs=dst_crs,
        resampling=Resampling.nearest,
        src_nodata=0,
        dst_nodata=0,
    )
    return dst_mask


# ─── تصيير الصورة الخام (True Color): COG متعدّد النطاقات RGBA → بلاطة PNG ─────
def render_truecolor_tile_png(cog_path: str, z: int, x: int, y: int) -> bytes | None:
    """يصيّر بلاطة XYZ من COG صورة خام (RGBA UINT8، 3-4 نطاقات) — بلا خريطة ألوان.

    يعيد إسقاط نطاقات R/G/B وقناة ألفا بأقرب جار للحفاظ على حدود خلايا المنتج إلى
    مصفوفة 256×256 في EPSG:3857 ثمّ يرمّزها PNG مباشرةً. البكسلات خارج البيانات/القناع
    ⇒ ألفا 0 (شفّاف). يُرجِع None عند: لا rasterio / <3 نطاقات / لا تقاطع / لا بكسل مرئيّ.
    """
    try:
        import numpy as np
        import rasterio
        from rasterio.transform import from_bounds
        from rasterio.warp import Resampling, reproject, transform_bounds
    except Exception:  # noqa: BLE001 — rasterio غير متوفّر → fallback شفّاف
        return None

    minx, miny, maxx, maxy = tile_bounds_3857(z, x, y)
    dst_crs = "EPSG:3857"
    dst_transform = from_bounds(minx, miny, maxx, maxy, TILE_SIZE, TILE_SIZE)

    try:
        with open_image(cog_path) as src:
            if src.count < 3:
                return None  # ليست صورة RGB(A) — لا تصيير ألوان
            try:
                cb = transform_bounds(src.crs, dst_crs, *src.bounds)
                if cb[2] < minx or cb[0] > maxx or cb[3] < miny or cb[1] > maxy:
                    return None  # لا تقاطع → شفّاف
            except Exception:  # noqa: BLE001 — تعذّر الفحص → تابع
                pass
            read = _bounded_read_window(src, (minx, miny, maxx, maxy), dst_crs)
            if read is None:
                return None  # لا بكسل مصدر داخل البلاطة → شفّاف

            rgba = np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype="uint8")
            for bi in range(3):  # R,G,B من النطاقات 1..3
                band = np.zeros((TILE_SIZE, TILE_SIZE), dtype="uint8")
                reproject(
                    source=rasterio.band(src, bi + 1),
                    destination=band,
                    src_transform=src.transform,
                    src_crs=src.crs,
                    dst_transform=dst_transform,
                    dst_crs=dst_crs,
                    resampling=Resampling.nearest,
                    dst_nodata=0,
                )
                rgba[..., bi] = band

            if src.count >= 4:  # ألفا من النطاق الرابع (dataMask*255 من evalscript)
                alpha = np.zeros((TILE_SIZE, TILE_SIZE), dtype="uint8")
                reproject(
                    source=rasterio.band(src, 4),
                    destination=alpha,
                    src_transform=src.transform,
                    src_crs=src.crs,
                    dst_transform=dst_transform,
                    dst_crs=dst_crs,
                    resampling=Resampling.nearest,
                    src_nodata=0,
                    dst_nodata=0,
                )
            else:
                alpha = np.full((TILE_SIZE, TILE_SIZE), 255, dtype="uint8")

            # قناع مجموعة البيانات (per-dataset mask): يمنع حواف مُعاد إسقاطها معتمة.
            # فشله يرفع ⇒ None (fail-closed): لـRGB ثلاثيّ هو إشارة الصلاحيّة الوحيدة.
            dst_mask = _reproject_dataset_mask(
                src,
                dst_transform=dst_transform,
                dst_crs=dst_crs,
                out_shape=(TILE_SIZE, TILE_SIZE),
                read=read,
            )
            alpha = np.where(dst_mask == 0, 0, alpha).astype("uint8")
            rgba[..., 3] = alpha
    except StoreUnavailable:
        raise
    except Exception:  # noqa: BLE001 — قراءة/إسقاط فشل → fallback شفّاف
        return None

    if not (rgba[..., 3] > 0).any():
        return None  # لا بكسل مرئيّ داخل البلاطة → شفّاف
    try:
        return encode_png_rgba(rgba)
    except Exception:  # noqa: BLE001
        return None


# ─── التصيير الرئيسي: COG → بلاطة 256×256 PNG ──────────────────────
def render_tile_png(cog_path: str, z: int, x: int, y: int, index: str) -> bytes | None:
    """يصيّر بلاطة XYZ من COG مقصوص. يُرجِع بايتات PNG أو None عند التعذّر.

    الخطوات:
      1) احسب حدود البلاطة في EPSG:3857.
      2) أعد إسقاط COG (مصدره غالباً UTM) إلى مصفوفة 256×256 لتلك البقعة
         بـrasterio.warp.reproject (nearest — يحافظ على حدّة حواف الحقل).
      3) البكسلات بلا بيانات (NaN) → شفّافة. لوّن الباقي بتدرّج المؤشّر.
      4) رمّز PNG.

    None عند: غياب rasterio / ملفّ مفقود / لا تقاطع / فشل القراءة. المُستدعي
    يخدم بلاطة شفّافة عندها (لا 500).
    """
    # الصورة الخام (truecolor) متعدّدة النطاقات (RGBA UINT8) — لا تُلوَّن بتدرّج مؤشّر
    # بل تُمرَّر مباشرةً. مسار منفصل كي لا يمسّ منطق المؤشّر أحاديّ النطاق (أقلّ خطراً).
    if index == "truecolor":
        return render_truecolor_tile_png(cog_path, z, x, y)
    try:
        import numpy as np
        import rasterio
        from rasterio.transform import from_bounds
        from rasterio.warp import Resampling, reproject
    except Exception:  # noqa: BLE001 — rasterio غير متوفّر → fallback شفّاف
        return None

    minx, miny, maxx, maxy = tile_bounds_3857(z, x, y)
    dst_crs = "EPSG:3857"
    dst_transform = from_bounds(minx, miny, maxx, maxy, TILE_SIZE, TILE_SIZE)

    try:
        with open_image(cog_path) as src:
            if index.strip().lower() == "sar" or (index.strip().lower() == "rvi" and src.count > 1):
                return None  # Band 1 of a radar pair is VV power, not the index.
            src_nodata = src.nodata
            src_crs = src.crs
            if src_nodata is not None:
                try:
                    if math.isnan(float(src_nodata)):
                        src_nodata = None
                except Exception:  # noqa: BLE001 — nodata غير رقميّ/غير صالح يُتجاهَل بأمان
                    pass

            # سرعة: تخطَّ التصيير إذا لم تتقاطع البلاطة مع حدود الـCOG (بـ3857)
            try:
                from rasterio.warp import transform_bounds

                cb = transform_bounds(src_crs, dst_crs, *src.bounds)
                if cb[2] < minx or cb[0] > maxx or cb[3] < miny or cb[1] > maxy:
                    return None  # لا تقاطع → شفّاف
            except Exception:  # noqa: BLE001 — تعذّر التحقّق → تابع التصيير
                pass

            # قراءة جزئية للمصادر العادية؛ أمّا COGs ذات per-dataset mask فلا نمرّر
            # DatasetBand مباشرةً إلى reproject لأن GDAL قد يستنتج nodata من dataset
            # حتى عند src_nodata=None ثم يُطلق تحذير تعارض القناع/nodata. لذلك نحوّل
            # القناع إلى NaN في مصفوفة المصدر ونُسقط المصفوفة بلا src_nodata صريح.
            # القيم والقناع يُقرآن عبر **النافذة نفسها** المسقوفة (P2-REN-2) لا المجموعة كلّها.
            read = _bounded_read_window(src, (minx, miny, maxx, maxy), dst_crs)
            if read is None:
                return None  # لا بكسل مصدر داخل البلاطة → شفّاف
            window, read_shape, read_transform = read
            has_dataset_mask = _has_per_dataset_mask(src)
            dst = np.full((TILE_SIZE, TILE_SIZE), np.nan, dtype="float32")
            if has_dataset_mask:
                source = (
                    src.read(1, window=window, out_shape=read_shape, masked=True)
                    .astype("float32")
                    .filled(np.nan)
                )
                reproject(
                    source=source,
                    destination=dst,
                    src_transform=read_transform,
                    src_crs=src_crs,
                    dst_transform=dst_transform,
                    dst_crs=dst_crs,
                    resampling=Resampling.nearest,
                    dst_nodata=np.nan,
                )
            else:
                reproject(
                    source=rasterio.band(src, 1),
                    destination=dst,
                    src_transform=src.transform,
                    src_crs=src_crs,
                    dst_transform=dst_transform,
                    dst_crs=dst_crs,
                    resampling=Resampling.nearest,
                    src_nodata=src_nodata,
                    dst_nodata=np.nan,
                )
            dst_mask = _reproject_dataset_mask(
                src,
                dst_transform=dst_transform,
                dst_crs=dst_crs,
                out_shape=(TILE_SIZE, TILE_SIZE),
                read=read,
            )
            dst[dst_mask == 0] = np.nan
    except StoreUnavailable:
        raise
    except Exception:  # noqa: BLE001 — قراءة/إسقاط فشل → fallback شفّاف
        return None

    if not np.isfinite(dst).any():
        return None  # لا بيانات داخل البلاطة → شفّاف

    rgba = colorize(dst, index)
    try:
        return encode_png_rgba(rgba)
    except Exception:  # noqa: BLE001
        return None


def render_truecolor_thumbnail_png(cog_path: str, max_px: int = 160) -> bytes | None:
    """يصيّر مُصغَّرة **TrueColor RGB/RGBA** من COG الصورة الخام بلا colormap.

    هذا المسار مخصص لشريط thumbnails: يقرأ النطاقات 1/2/3 كـR/G/B، والنطاق 4 كألفا إن
    وُجد. لا يقرأ band 1 فقط ولا يطبّق تدرّج NDVI؛ لذلك لا تتحول المصغّرة الطبيعية إلى
    وردي/أحمر. خارج القناع يبقى شفافاً.
    """
    try:
        import numpy as np
        import rasterio
        from rasterio.transform import from_bounds
        from rasterio.warp import Resampling, reproject, transform_bounds
    except Exception:  # noqa: BLE001
        return None

    try:
        with open_image(cog_path) as src:
            if src.count < 3:
                return None
            src_crs = src.crs or "EPSG:4326"

            # Compute output extent from valid (non-zero alpha) pixel bounds rather than
            # full COG bounds. A COG may cover an entire Sentinel-2 granule (~55×115 km)
            # while the masked field occupies only hundreds of pixels. Using full bounds
            # causes all field pixels to collapse to zero pixels in a 160-px thumbnail,
            # yielding an all-transparent result and an HTTP 404 for every card.
            if src.count >= 4:
                # Scanned in bounded chunks (P2-REN-2), not one full-band ``read(4)``.
                extent = _alpha_valid_extent(src, 4)
                if extent is None:
                    return None  # genuinely empty — no field pixels in this COG
                row_min, row_max, col_min, col_max = extent  # max exclusive
                # transform * (col, row) → (x, y) in src CRS
                px_left, px_top = src.transform * (col_min, row_min)
                px_right, px_bottom = src.transform * (col_max, row_max)
                # px_left/px_top = NW corner, px_right/px_bottom = SE corner (north-up)
                minx, miny, maxx, maxy = transform_bounds(
                    src_crs, "EPSG:3857", px_left, px_bottom, px_right, px_top
                )
            else:
                minx, miny, maxx, maxy = transform_bounds(src_crs, "EPSG:3857", *src.bounds)

            span_x = max(1e-6, maxx - minx)
            span_y = max(1e-6, maxy - miny)
            if span_x >= span_y:
                out_w = max_px
                out_h = max(16, int(round(max_px * span_y / span_x)))
            else:
                out_h = max_px
                out_w = max(16, int(round(max_px * span_x / span_y)))
            dst_transform = from_bounds(minx, miny, maxx, maxy, out_w, out_h)
            read = _bounded_read_window(src, (minx, miny, maxx, maxy), "EPSG:3857")
            if read is None:
                return None
            rgba = np.zeros((out_h, out_w, 4), dtype="uint8")
            for bi in range(3):
                band = np.zeros((out_h, out_w), dtype="uint8")
                reproject(
                    source=rasterio.band(src, bi + 1),
                    destination=band,
                    src_transform=src.transform,
                    src_crs=src.crs,
                    dst_transform=dst_transform,
                    dst_crs="EPSG:3857",
                    resampling=Resampling.bilinear,
                    dst_nodata=0,
                )
                rgba[..., bi] = band
            if src.count >= 4:
                alpha = np.zeros((out_h, out_w), dtype="uint8")
                reproject(
                    source=rasterio.band(src, 4),
                    destination=alpha,
                    src_transform=src.transform,
                    src_crs=src.crs,
                    dst_transform=dst_transform,
                    dst_crs="EPSG:3857",
                    resampling=Resampling.nearest,
                    src_nodata=0,
                    dst_nodata=0,
                )
            else:
                alpha = np.full((out_h, out_w), 255, dtype="uint8")
            # فشل القناع يرفع ⇒ None (fail-closed، P2-REN-1) لا ألفا 255 مُصنَّعة.
            dst_mask = _reproject_dataset_mask(
                src,
                dst_transform=dst_transform,
                dst_crs="EPSG:3857",
                out_shape=(out_h, out_w),
                read=read,
            )
            alpha = np.where(dst_mask == 0, 0, alpha).astype("uint8")
            rgba[..., 3] = alpha
    except StoreUnavailable:
        raise
    except Exception:  # noqa: BLE001
        return None

    if not (rgba[..., 3] > 0).any():
        return None
    try:
        return encode_png_rgba(rgba)
    except Exception:  # noqa: BLE001
        return None


def task_preview_style(index: str) -> str:
    if index == "truecolor":
        return "rgb"
    if index == "et_inputs":
        return "inputs"
    return "fixed" if index in _INDEX_DOMAIN else "relative"


def render_cog_thumbnail_png(
    cog_path: str, index: str, max_px: int = 160, *, relative=False
) -> bytes | None:
    """يصيّر **مُصغَّرة** كاملة للحقل من COG مقصوص (لا بلاطة XYZ) — لشريط السجلّ الزمنيّ.

    يعيد إسقاط امتداد الـCOG كلّه (وهو أصلاً مقصوص على bbox الحقل + مُقنَّع بالمضلّع)
    إلى صورة صغيرة (أطول ضلع = ``max_px``) محافظاً على نسبة الأبعاد. المؤشّرات أحادية
    النطاق تُلوَّن بتدرّجها، أمّا ``truecolor`` فيُصيَّر RGB/RGBA حقيقياً بلا colormap.

    None عند: غياب rasterio / ملفّ مفقود / لا بيانات صالحة (مشهد مُقنَّع كلّيّاً).
    """
    if index == "truecolor":
        return render_truecolor_thumbnail_png(cog_path, max_px=max_px)
    try:
        import numpy as np
        import rasterio
        from rasterio.transform import from_bounds
        from rasterio.warp import Resampling, reproject, transform_bounds
    except Exception:  # noqa: BLE001 — rasterio غير متوفّر → لا مُصغَّرة
        return None

    try:
        with open_image(cog_path) as src:
            if (
                (relative and src.count != 1)
                or index.strip().lower() == "sar"
                or (index.strip().lower() == "rvi" and src.count > 1)
            ):
                return None  # Band 1 of a radar pair is VV power, not the index.
            src_nodata = src.nodata
            if src_nodata is not None:
                try:
                    if math.isnan(float(src_nodata)):
                        src_nodata = None
                except Exception:  # noqa: BLE001
                    pass
            # امتداد الـCOG في 3857 (مصدره غالباً UTM) — هو امتداد الحقل المقصوص.
            minx, miny, maxx, maxy = transform_bounds(
                "EPSG:4326" if not src.crs else src.crs, "EPSG:3857", *src.bounds
            )
            span_x = max(1e-6, maxx - minx)
            span_y = max(1e-6, maxy - miny)
            # حجم الخرج بنسبة أبعاد الحقل، أطول ضلع = max_px (الأصغر ≥ 16px).
            if span_x >= span_y:
                out_w = max_px
                out_h = max(16, int(round(max_px * span_y / span_x)))
            else:
                out_h = max_px
                out_w = max(16, int(round(max_px * span_x / span_y)))
            dst_transform = from_bounds(minx, miny, maxx, maxy, out_w, out_h)
            # المصغّرة تغطّي المصدر كلّه: النافذة ≈ المجموعة لكن القراءة مسقوفة بـMAX_READ_DIM.
            read = _bounded_read_window(src, (minx, miny, maxx, maxy), "EPSG:3857")
            if read is None:
                return None
            window, read_shape, read_transform = read
            has_dataset_mask = _has_per_dataset_mask(src)
            dst = np.full((out_h, out_w), np.nan, dtype="float32")
            if has_dataset_mask:
                source = (
                    src.read(1, window=window, out_shape=read_shape, masked=True)
                    .astype("float32")
                    .filled(np.nan)
                )
                reproject(
                    source=source,
                    destination=dst,
                    src_transform=read_transform,
                    src_crs=src.crs,
                    dst_transform=dst_transform,
                    dst_crs="EPSG:3857",
                    resampling=Resampling.nearest,
                    dst_nodata=np.nan,
                )
            else:
                reproject(
                    source=rasterio.band(src, 1),
                    destination=dst,
                    src_transform=src.transform,
                    src_crs=src.crs,
                    dst_transform=dst_transform,
                    dst_crs="EPSG:3857",
                    resampling=Resampling.nearest,
                    src_nodata=src_nodata,
                    dst_nodata=np.nan,
                )
            dst_mask = _reproject_dataset_mask(
                src,
                dst_transform=dst_transform,
                dst_crs="EPSG:3857",
                out_shape=(out_h, out_w),
                read=read,
            )
            dst[dst_mask == 0] = np.nan
    except StoreUnavailable:
        raise
    except Exception:  # noqa: BLE001 — قراءة/إسقاط فشل → لا مُصغَّرة
        return None

    if not np.isfinite(dst).any():
        return None  # لا بيانات صالحة (غيوم/خارج المضلّع) → لا مُصغَّرة

    if relative:
        valid = np.isfinite(dst)
        low, high = np.min(dst[valid]), np.max(dst[valid])
        rgba = np.zeros((*dst.shape, 4), dtype=np.uint8)
        gray = (
            255 * (dst[valid].astype("float64") - low) / (float(high) - low)
            if high > low
            else np.full(valid.sum(), 127)
        )
        rgba[valid, :3] = np.rint(gray).astype(np.uint8)[:, None]
        rgba[valid, 3] = 255
    else:
        rgba = colorize(dst, index)
    try:
        return encode_png_rgba(rgba)
    except Exception:  # noqa: BLE001
        return None


def raster_has_observable_content(cog_path: str) -> bool:
    """True إن حمل الراستر **مشاهدة حقيقيّة** واحدة على الأقلّ — لا مجرّد بنية سليمة.

    ``IMAGERY-BLANK-THUMBNAIL-01``. نجاح النقل ليس نجاحاً للمحتوى: تُعيد CDSE استجابة
    ٢٠٠ بـGeoTIFF **سليم البنية وفارغ البكسلات** حين لا يوجد مرور قمر داخل النافذة
    المطلوبة. تلك البايتات تُكتب وتنجح عليها عمليّة القناع، فتدخل الكاش ساعةً كاملة
    وتُعيد كلّ طلب لاحق نفس الفراغ بلا إعادة محاولة.

    الفحص (fail-closed — أيّ تعذّر قراءة ⇒ False، فلا يُخزَّن المجهول):
      * فكّ التشفير ينجح.
      * الأبعاد أكبر من ١×١ (استجابة ١×١ ليست صورة حقل).
      * بكسل صالح واحد على الأقلّ: ألفا > 0 للـRGBA، وغير NaN/nodata للمؤشّرات.

    القصد **قياس لا ترشيح**: تُستدعى قبل الكاش فقط، ولا تُعدِّل الملفّ ولا تحكم على
    الجودة — سلسلة كلّها NaN تعني «لا مشاهدة»، لا «مشاهدة رديئة».
    """
    observation = raster_content_observation(cog_path)
    return observation.get("field_shape_eligible", False) and bool(observation["observable_pixels"])


def _content_windows(src):
    """Exact bounded scans; storage blocks may be larger than these windows."""
    from rasterio.windows import Window

    step = max(1, min(512, int(MAX_READ_DIM)))
    for row in range(0, src.height, step):
        for col in range(0, src.width, step):
            yield Window(col, row, min(step, src.width - col), min(step, src.height - row))


def raster_content_observation(cog_path: str) -> dict:
    """Measure content without equating an unreadable raster with empty pixels.

    Shared by the cache guard and durable diagnostics; no pixels are retained.
    ``observable_pixels=None`` means the measurement failed, never a measured zero.
    """
    unavailable = {"readable": False, "observable_pixels": None}
    try:
        import numpy as np
        import rasterio
    except Exception:  # noqa: BLE001 — لا rasterio ⇒ لا تحقّق ⇒ لا تخزين
        return unavailable

    try:
        with rasterio.open(cog_path) as src:
            # Shape policy is separate from the measured pixel count: a 1x1
            # raster may contain a valid pixel while remaining cache-ineligible.
            shape = {"field_shape_eligible": src.width > 1 and src.height > 1}
            count = 0
            for window in _content_windows(src):
                if src.count >= 4 and str(src.dtypes[0]) == "uint8":
                    valid = (src.read(4, window=window) > 0) & (src.dataset_mask(window=window) > 0)
                else:
                    band = src.read(1, window=window, masked=True)
                    valid = ~np.ma.getmaskarray(band) & np.isfinite(band.data)
                count += int(np.count_nonzero(valid))
            return {"readable": True, "observable_pixels": count, **shape}
    except Exception:  # noqa: BLE001 — تالف/غير مقروء ⇒ لا يُخزَّن
        return unavailable


def _raster_metadata(src) -> dict:
    """يلتقط من راستر مفتوح ما **لا** يحمله ``src.profile`` (G-CLIP-1).

    إعادة الكتابة من الـprofile وحده كانت تُسقِط scale/offset (فتتغيّر القيم الفيزيائيّة
    المُفسَّرة)، والوسوم وأوصاف النطاقات والوحدات وتفسير الألوان، والأهرامات وتخطيط COG.

    وسوم النطاق ``STATISTICS_*`` (MINIMUM/MAXIMUM/MEAN/STDDEV/VALID_PERCENT/APPROXIMATE)
    **مُشتقّة من البيانات** لا وصفٌ لها: بعد القناع تصير كاذبة (متوسّط ونسبة صالح قبل
    القصّ) وQGIS/GDAL يمدّان العرض بها ⇒ لا تُنقل، ويُعيد GDAL حسابها عند الطلب.
    """
    return {
        "tags": src.tags(),
        "band_tags": [
            {k: v for k, v in src.tags(i).items() if not k.startswith("STATISTICS_")}
            for i in src.indexes
        ],
        "descriptions": src.descriptions,
        "scales": src.scales,
        "offsets": src.offsets,
        "units": src.units,
        "colorinterp": src.colorinterp,
        "overviews": src.overviews(1),
        "overview_tags": src.tags(ns="rio_overview"),
        "cog_layout": src.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") == "COG",
    }


def _rewrite_preserving_metadata(cog_path: str, write_pixels, profile: dict, meta: dict) -> None:
    """Write windows and rebuild overviews before atomically publishing one TIFF.

    Keep the source untouched on read/write/COG conversion failure. The private
    sibling directory keeps intermediate files on the destination filesystem.
    """
    import os
    import stat
    import tempfile
    from pathlib import Path

    import rasterio
    import rasterio.shutil
    from rasterio.enums import Resampling

    destination = Path(cog_path)
    mode = stat.S_IMODE(destination.stat().st_mode)
    with tempfile.TemporaryDirectory(prefix=".polygon-mask-", dir=destination.parent) as directory:
        target = str(Path(directory) / "masked.tif")
        with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True):
            with rasterio.open(target, "w", **profile) as dst:
                write_pixels(dst)
                dst.update_tags(**meta["tags"])
                for band, tags in zip(dst.indexes, meta["band_tags"], strict=True):
                    dst.update_tags(band, **tags)
                    if meta["descriptions"][band - 1]:
                        dst.set_band_description(band, meta["descriptions"][band - 1])
                dst.scales = meta["scales"]
                dst.offsets = meta["offsets"]
                dst.units = tuple(u or "" for u in meta["units"])
                dst.colorinterp = meta["colorinterp"]
                if meta["overviews"]:
                    # GDAL يكتبها بأيّ حالة أحرف («AVERAGE»)؛ أعضاء Resampling بالصغيرة.
                    resampling = meta["overview_tags"].get("resampling", "nearest").lower()
                    dst.build_overviews(meta["overviews"], Resampling[resampling])
                    dst.update_tags(ns="rio_overview", resampling=resampling)
            if meta["cog_layout"]:
                cog = str(Path(directory) / "cog.tif")
                options = {"COMPRESS": str(profile.get("compress") or "NONE").upper()}
                if profile.get("blockxsize"):
                    options["BLOCKSIZE"] = profile["blockxsize"]
                rasterio.shutil.copy(target, cog, driver="COG", **options)
                target = cog
        os.chmod(target, mode)
        os.replace(target, destination)


def apply_polygon_mask(cog_path: str, geom_4326: dict) -> int:
    """يطبّق قناع مضلّع **بكسليّ دقيق** على COG في مكانه: خارج المضلّع → nodata.

    ``geom_4326``: GeoJSON (Polygon/MultiPolygon) بـEPSG:4326. يُعاد إسقاطه إلى CRS
    الراستر ثمّ يُملأ الخارج (ومعه nodata المصدر داخله) بـnodata — قصّ مستقلّ عن قصّ
    المزوّد (Sentinel Hub) ومطابق لحافّة الحقل (مصدر الحقيقة للقصّ). يُعيد الكتابة في
    نفس الملفّ **محافظاً** على scale/offset/الوسوم/الأوصاف ومُعيداً بناء الأهرامات
    وتخطيط COG (G-CLIP-1).

    nodata (G-CLIP-2): العائم ⇒ NaN؛ الصحيح ⇒ nodata المُعلَن في المصدر (NaN لا يُخزَّن
    فيه)؛ صحيح بلا nodata مُعلَن ⇒ ``ValueError`` **قبل** أيّ كتابة (لا نخترع قيمة
    حارسة قد تصطدم بقياس حقيقيّ).

    يُعيد عدد البكسلات داخل المضلّع؛ ``0`` = لا تقاطع (الراستر كلّه nodata). عدم التقاطع
    **لا** يرفع عمداً: رفض المنتج الفارغ سلطةُ فحص المحتوى عند المُستدعي، وعليه يُبنى
    إسناد ``polygon_mask_removed_observations``. يرفع عند الفشل (لا rasterio/نوع صحيح
    بلا nodata/كتابة فاشلة) فيعالجه المُستدعي fail-closed.

    (إعادة دمج توحيد main↔cert: ميزة قصّ CDSE poly من main فوق tile_render الخاصّ بـcert.)"""
    import numpy as np
    import raster_security_context
    import raster_settings
    import rasterio
    from rasterio.features import geometry_mask
    from rasterio.warp import transform_geom

    with rasterio.open(cog_path) as src:
        # Keep the total work admission limit even though pixel reads are windowed.
        raster_security_context.assert_readable_size(
            src,
            what="scalar polygon mask",
            ceiling=raster_settings.RASTER_MAX_READ_BAND_PIXELS,
        )
        if np.issubdtype(np.dtype(src.dtypes[0]), np.floating):
            nodata = float("nan")
        elif src.nodata is not None:
            nodata = src.nodata
        else:
            raise ValueError(
                f"apply_polygon_mask: نوع صحيح ({src.dtypes[0]}) بلا nodata مُعلَن — "
                "لا قيمة تمثّل «خارج الحقل»"
            )
        geom_src = transform_geom("EPSG:4326", src.crs, geom_4326)
        profile = src.profile.copy()
        profile.update(nodata=nodata)
        meta = _raster_metadata(src)
        inside_count = 0

        def write_pixels(dst):
            nonlocal inside_count
            for window in _content_windows(src):
                outside = geometry_mask(
                    [geom_src],
                    out_shape=(int(window.height), int(window.width)),
                    transform=src.window_transform(window),
                    invert=False,
                )
                data = src.read(window=window, masked=True)
                invalid = np.ma.getmaskarray(data) | outside
                dst.write(np.ma.array(data, mask=invalid).filled(nodata), window=window)
                dst.write_mask((~invalid).any(axis=0).astype("uint8") * 255, window=window)
                inside_count += int(np.count_nonzero(~outside))

        _rewrite_preserving_metadata(cog_path, write_pixels, profile, meta)
    return inside_count


def apply_polygon_mask_rgba(cog_path: str, geom_4326: dict) -> None:
    """يطبّق قناع مضلّع **بكسليّ** على COG صورة خام (RGBA UINT8) في مكانه: خارج المضلّع
    ⇒ ألفا 0 (شفّاف).

    نظير ``apply_polygon_mask`` لكن لأنواع UINT8 (لا يمكن تخزين NaN فيها): بدل ملء
    القيم بـNaN نُصفِّر قناة **ألفا** (النطاق الرابع) خارج الحقل — قصّ محلّيّ مستقلّ عن
    قصّ المزوّد، مطابق لحافّة الحقل (fail-closed). يرفع عند الفشل فيعالجه المُستدعي.
    يحافظ على تفسير ألفا والوسوم ويُعيد بناء الأهرامات كنظيره (G-CLIP-1).
    """
    import raster_security_context
    import raster_settings
    import rasterio
    from rasterio.features import geometry_mask
    from rasterio.warp import transform_geom

    with rasterio.open(cog_path) as src:
        raster_security_context.assert_readable_size(
            src,
            what="uint8 polygon mask",
            ceiling=raster_settings.RASTER_MAX_READ_BAND_PIXELS,
        )
        if src.count != 4 or any(dtype != "uint8" for dtype in src.dtypes):
            raise ValueError("apply_polygon_mask_rgba requires four uint8 bands")
        profile = src.profile.copy()
        meta = _raster_metadata(src)
        geom_src = transform_geom("EPSG:4326", src.crs, geom_4326)

        def write_pixels(dst):
            for window in _content_windows(src):
                inside = geometry_mask(
                    [geom_src],
                    out_shape=(int(window.height), int(window.width)),
                    transform=src.window_transform(window),
                    invert=True,
                )
                data = src.read(window=window)
                valid = inside & (src.dataset_mask(window=window) > 0)
                data[3][~valid] = 0
                dst.write(data, window=window)
                dst.write_mask((data[3] > 0).astype("uint8") * 255, window=window)

        _rewrite_preserving_metadata(cog_path, write_pixels, profile, meta)
