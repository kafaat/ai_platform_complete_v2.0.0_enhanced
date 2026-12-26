"""terrain_source_registry.py — سجل مصادر التضاريس متعدّد الدقّة + resolver + lineage.

TERRAIN (قرار المالك): أساسٌ عالميّ مجانيّ 30م (Copernicus GLO-30) مع دعم خرائط 10م/5م
موثّقة عند تزويدها. لا ملف DEM واحد صلب — الخدمة تقرأ سجلّ ``config/terrain_sources.yml``
ويختار المُحلِّل (resolver) أعلى مصدر صالح يغطّي الحقل بالأولويّة: 5م → 10م → 30م.

صدق صارم (منع دقّة وهميّة):
  • ``native_resolution_m`` (الدقّة الأصلية للمصدر) مستقلّ عن ``storage_pixel_size_m``
    (حجم بكسل التخزين/العرض). GLO-30 المُعاد أخذ عيّناته إلى 5م يبقى
    ``effective_resolution_m = 30`` و``is_upsampled = true``.
  • ``effective_resolution_m = max(native, storage)`` — لا يُدَّعى أدقّ من الأصل أبداً.
  • كلّ نتيجة تضاريس تحمل ``terrain_source`` lineage (المصدر + الدقّتان + المرجع الرأسيّ
    + التحقّق) كي لا يظنّ المستهلِك أنّ 30م هي 5م.

هذه الوحدة منطق نقيّ (بلا rasterio/numpy، إلّا سؤال ``_opens`` عن ملفٍّ مُزوَّد) — تُختبَر كوحدة؛ التصيير الفعليّ في
``terrain_render``/``terrain_analysis`` يستهلك المصدر المُحَلَّل.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

_CONFIG_RELATIVE = Path("config") / "terrain_sources.yml"


def config_candidates(module_file: str | os.PathLike[str] | None = None) -> tuple[Path, ...]:
    """مواضع السجلّ المرشّحة لوحدةٍ تسكن ``module_file``، بالترتيب.

    I2: كان الافتراضيّ ``parents[2]`` وحده — صحيحٌ في المستودع
    (``services/raster-service/`` ⇒ الجذر) ومستحيلٌ في الصورة: الوحدة في ``/app``
    فلـ``parents`` عنصران فقط، فكان الاستيراد نفسه يرفع ``IndexError`` ويسقط مسارا
    التضاريس بـ500. الصورة تضع السجلّ **بجوار الوحدة** (``/app/config/``) والمستودع في جذره.
    Image layout first (beside the module), then the repo root layout.
    """
    anchor = Path(module_file) if module_file is not None else Path(__file__).resolve()
    candidates = [anchor.parent / _CONFIG_RELATIVE]
    if len(anchor.parents) > 2:
        candidates.append(anchor.parents[2] / _CONFIG_RELATIVE)
    return tuple(candidates)


def default_config_path(module_file: str | os.PathLike[str] | None = None) -> Path:
    """أوّل مرشّحٍ موجود؛ وإلّا موضعُ الصورة (فتُسمّي رسالةُ الغياب المسارَ المتوقَّع)."""
    candidates = config_candidates(module_file)
    return next((c for c in candidates if c.is_file()), candidates[0])


# مسار السجل الافتراضيّ (قابل للتجاوز عبر env للاختبار/النشر).
_DEFAULT_CONFIG = default_config_path()

# الحالات التي تُعتبر «قابلة للاستعمال» عند الحلّ (active=الأساس المعتمد · validated=مصدر مزوّد مُتحقَّق).
_USABLE_STATUSES = ("active", "validated")


def _config_path() -> Path:
    # افتراضيّ داخليّ: عند غياب/فراغ المتغيّر نستعمل السجلّ المُحزَّم (لا متغيّر تشغيل إلزاميّ).
    override = os.getenv("TERRAIN_SOURCES_CONFIG", "").strip()
    return Path(override) if override else _DEFAULT_CONFIG


def registry_readable(config_path: str | os.PathLike[str] | None = None) -> bool:
    """هل السجلّ موجودٌ مقروء؟ — يُكشَف في ``/readyz`` و``/v1/terrain/status`` (I2)."""
    path = Path(config_path) if config_path else _config_path()
    return path.is_file()


def effective_resolution_m(native_resolution_m: float, storage_pixel_size_m: float | None) -> float:
    """الدقّة الفعّالة = max(الأصلية, التخزينيّة) — لا نُدّعي أدقّ من المصدر الأصليّ (منع upsample وهميّ)."""
    native = float(native_resolution_m)
    if storage_pixel_size_m is None:
        return native
    return max(native, float(storage_pixel_size_m))


def is_upsampled(native_resolution_m: float, storage_pixel_size_m: float | None) -> bool:
    """صحيح حين التخزين أدقّ من الأصل (إعادة أخذ عيّنات صاعدة) — الدقّة الحقيقيّة تبقى الأصلية."""
    if storage_pixel_size_m is None:
        return False
    return float(storage_pixel_size_m) < float(native_resolution_m)


def load_terrain_sources(
    config_path: str | os.PathLike | None = None,
    field_dem_path: str | None = None,
) -> list[dict]:
    """يحمّل مصادر التضاريس من YAML، ويطوي ``FIELD_DEM_PATH`` كأساس مُزوَّد (توافق للخلف).

    غياب/تعذّر السجل ⇒ قائمة فارغة (المسار يبقى fail-closed صادق). لا اختلاق مصدر.
    """
    sources: list[dict] = []
    path = Path(config_path) if config_path else _config_path()
    try:
        import yaml

        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for s in raw.get("sources", []) or []:
            if isinstance(s, dict) and s.get("id"):
                sources.append(dict(s))
    except (FileNotFoundError, OSError) as exc:
        # I2: غيابُ السجلّ عيبُ بناءٍ لا «لا مصدر مُزوَّد» — يُسجَّل خطأً لا يُبتلَع صامتاً.
        logger.error("terrain source registry unreadable at %s: %s", path, exc)
        sources = []
    except Exception as exc:  # noqa: BLE001 — سجلّ تالف لا يُسقط الخدمة؛ يُدهور إلى fail-closed
        logger.error("terrain source registry invalid at %s: %s", path, exc)
        sources = []

    # توافق للخلف: ملفّ FIELD_DEM_PATH موجود ⇒ يُزوِّد الأساس العالميّ (GLO-30) تلقائيّاً.
    dem = field_dem_path if field_dem_path is not None else os.getenv("FIELD_DEM_PATH")
    if dem and os.path.isfile(dem):
        baseline = next((s for s in sources if s.get("id") == "copernicus-glo30"), None)
        if baseline is not None:
            baseline["provisioned"] = True
            baseline["uri"] = dem
        else:
            sources.append(
                {
                    "id": "field-dem-path",
                    "model_type": "DEM",
                    "native_resolution_m": float(os.getenv("FIELD_DEM_NATIVE_RES_M", "30")),
                    "coverage_type": "global",
                    "source_kind": "public_baseline",
                    "priority": 100,
                    "status": "active",
                    "provisioned": True,
                    "uri": dem,
                }
            )
    return sources


def _bbox_covers(coverage_bbox: list | None, field_bbox: list | None) -> bool:
    """هل تحتوي تغطية المصدر مربّعَ إحاطة الحقل كاملاً؟ (للمصادر selected_areas)."""
    if not field_bbox or len(field_bbox) != 4:
        return False
    if not coverage_bbox or len(coverage_bbox) != 4:
        return False
    cminx, cminy, cmaxx, cmaxy = (float(v) for v in coverage_bbox)
    fminx, fminy, fmaxx, fmaxy = (float(v) for v in field_bbox)
    return cminx <= fminx and cminy <= fminy and cmaxx >= fmaxx and cmaxy >= fmaxy


def _source_usable_for(source: dict, field_bbox: list | None) -> bool:
    """مصدر صالح للحلّ: مُزوَّد + حالة قابلة + يغطّي الحقل (عالميّ دائماً، أو bbox يحتوي)."""
    if not source.get("provisioned"):
        return False
    if str(source.get("status")) not in _USABLE_STATUSES:
        return False
    if not source.get("uri"):
        return False
    if source.get("coverage_type") == "global":
        return True
    # selected_areas: يجب أن تحتوي تغطيته المُعلَنة مربّعَ إحاطة الحقل كاملاً.
    return _bbox_covers(source.get("coverage_bbox"), field_bbox)


def terrain_lineage(source: dict, storage_pixel_size_m: float | None = None) -> dict:
    """يبني كتلة nasab (lineage) صادقة لمصدر مُحَلَّل — تُلحَق بكلّ نتيجة تضاريس."""
    native = float(source.get("native_resolution_m") or 30.0)
    return {
        "terrain_source_id": source.get("id"),
        "model_type": source.get("model_type"),
        "native_resolution_m": native,
        "effective_resolution_m": effective_resolution_m(native, storage_pixel_size_m),
        "is_upsampled": is_upsampled(native, storage_pixel_size_m),
        "vertical_datum": source.get("vertical_datum"),
        "horizontal_crs": source.get("horizontal_crs"),
        "source_kind": source.get("source_kind"),
        "source_version": source.get("source_version"),
        "validated": str(source.get("status")) in _USABLE_STATUSES,
    }


def servable_sources(sources: list[dict] | None = None) -> list[dict]:
    """The sources whose elevation this process can open now.

    Every terrain answer (status, TileJSON, tiles, contours, field statistics) rests on this one
    list. They used to disagree: a source switched on in the registry alone was reported as
    configured, while the layers looked only at ``FIELD_DEM_PATH`` and stayed empty.
    """
    sources = load_terrain_sources() if sources is None else sources
    return [
        s
        for s in sources
        if s.get("provisioned")
        and str(s.get("status")) in _USABLE_STATUSES
        and s.get("uri")
        and (s.get("coverage_type") == "global" or _is_box(s.get("coverage_bbox")))
        and _opens(str(s["uri"]))
    ]


def by_preference(sources: list[dict]) -> list[dict]:
    """The preferred source first: the higher priority, then the finer native resolution."""
    return sorted(
        sources,
        key=lambda s: (-int(s.get("priority") or 0), float(s.get("native_resolution_m") or 1e9)),
    )


def refusal(sources: list[dict]) -> dict:
    """Why nothing is served although a source is supplied: its heights are not in metres. An
    unreadable file has no words of its own; ``{}`` leaves the caller's."""
    for source in by_preference([s for s in sources if s.get("provisioned") and s.get("uri")]):
        if refused := _asked(str(source["uri"])):
            return refused | {"user_message": refused["reason"]}
    return {}


def outside_coverage(field_bbox: list | None, sources: list[dict]) -> dict:
    """What to answer where no source holds this whole field, or the only ones are refused."""
    if not servable_sources(sources):
        return refusal(sources)
    if not field_bbox:
        return {}
    return {
        "source": "field-outside-dem",
        "reason": "field-outside-dem-coverage",
        "user_message": "نموذج الارتفاع المتاح لا يغطّي هذا الحقل كاملاً.",
    }


def _is_box(bbox: object) -> bool:
    """A source of some areas that does not say which serves none: no layer could draw it."""
    try:
        west, south, east, north = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return False
    return west < east and south < north


def _opens(path: str) -> bool:
    """Whether ``path`` is a georeferenced image of heights in metres."""
    return _asked(path) == {}


def _asked(path: str) -> dict | None:
    """``{}`` for a usable elevation image, the refusal of one that is not in metres, ``None`` for
    a file that can't be read. An answer is kept for that state of the file; ``None`` is asked
    again, or one moment without a free file handle would end terrain until a restart."""
    try:
        import rasterio
    except ImportError:  # nothing could be drawn from it here either
        return None
    try:
        return _judged(path, _state(path), _side_state(f"{path}.aux.xml"))
    except (OSError, ValueError, rasterio.errors.RasterioError):
        return None


def _state(path: str) -> tuple[int, int]:
    """A path with no such file is refused: an answer could not be told from an outdated one."""
    stat = os.stat(path)
    return stat.st_mtime_ns, stat.st_size


def _side_state(path: str) -> tuple[int, int] | None:
    """The side file, where a unit may be written, need not exist."""
    try:
        return _state(path)
    except FileNotFoundError:
        return None


@lru_cache(maxsize=32)
def _judged(path: str, _file: tuple, _side_file: tuple | None) -> dict:
    import numpy as np
    import rasterio
    from terrain_analysis import dem_calibration

    with rasterio.open(path) as ds:
        if not (ds.count and ds.crs):
            raise ValueError(f"{path}: no georeferenced band")
        # Every layer refuses such heights, so it serves none; a coarser source may.
        refused = dem_calibration(ds, np.zeros(1))
    if isinstance(refused, dict):
        logger.warning("terrain source %s: %s", path, refused["source"])
        return refused
    return {}


def coverage_bounds(sources: list[dict]) -> list[float] | None:
    """Where ``sources`` hold elevation: the whole web map with a global one, else their extent."""
    if any(s.get("coverage_type") == "global" for s in sources):
        return [-180.0, -85.0, 180.0, 85.0]
    boxes = [s["coverage_bbox"] for s in sources if _is_box(s.get("coverage_bbox"))]
    if not boxes:
        return None
    west, south, east, north = zip(*boxes, strict=True)
    return [float(min(west)), float(min(south)), float(max(east)), float(max(north))]


def resolve_terrain_source(
    sources: list[dict],
    field_bbox: list | None = None,
    tenant_id: str | None = None,
    requested_product: str = "terrain",
) -> dict:
    """يختار أعلى مصدر صالح يغطّي الحقل (5م → 10م → 30م) ويُرجِع مظروف حلّ صادقاً.

    ``{resolved: bool, dem_path, native_resolution_m, lineage, reason}``. لا مصدر مُزوَّد
    يغطّي الحقل ⇒ ``resolved=false`` بسبب صريح (يُبقي المسار fail-closed / OPERATOR_BLOCKED).
    """
    candidates = [s for s in sources if _source_usable_for(s, field_bbox)]
    if not candidates:
        # صدق: لا مصدر مُزوَّد — نُعلن الأساس المعروف (إن وُجد) كـ«مدعوم غير مُزوَّد».
        baseline = next(
            (s for s in sources if s.get("id") == "copernicus-glo30"),
            None,
        )
        return {
            "resolved": False,
            "dem_path": None,
            "native_resolution_m": float(baseline.get("native_resolution_m")) if baseline else None,
            "lineage": None,
            "reason": "no_provisioned_terrain_source_covers_field",
        }
    # أعلى أولويّة أوّلاً؛ التعادل يُحسَم بالدقّة الأصلية الأدقّ (native أصغر).
    chosen = by_preference(candidates)[0]
    native = float(chosen.get("native_resolution_m") or 30.0)
    return {
        "resolved": True,
        "dem_path": chosen.get("uri"),
        "native_resolution_m": native,
        "lineage": terrain_lineage(chosen, storage_pixel_size_m=None),
        "reason": None,
    }


# ── Terrain-RGB (ترميز Mapbox القياسيّ للارتفاع) — منطق نقيّ يستهلكه التصيير ────────────
# height = -10000 + ((R*256*256 + G*256 + B) * 0.1)  — تباعد 0.1م، مدى ~[-10000, +1667721.5]
_TERRAIN_RGB_BASE = -10000.0
_TERRAIN_RGB_STEP = 0.1


def encode_terrain_rgb(elevation_m: float) -> tuple[int, int, int]:
    """يُرمِّز ارتفاعاً (م) إلى (R,G,B) بمواصفة Terrain-RGB. ترميزٌ للارتفاع لا رفعٌ للدقّة."""
    v = round((float(elevation_m) - _TERRAIN_RGB_BASE) / _TERRAIN_RGB_STEP)
    v = max(0, min(v, 256 * 256 * 256 - 1))
    r = (v >> 16) & 0xFF
    g = (v >> 8) & 0xFF
    b = v & 0xFF
    return r, g, b


def decode_terrain_rgb(r: int, g: int, b: int) -> float:
    """يفكّ (R,G,B) إلى ارتفاع (م) — عكس :func:`encode_terrain_rgb` (لاختبار الاستدارة)."""
    return _TERRAIN_RGB_BASE + ((int(r) * 65536 + int(g) * 256 + int(b)) * _TERRAIN_RGB_STEP)


def terrain_rgb_metadata(lineage: dict | None) -> dict:
    """metadata لبلاطة Terrain-RGB — يحفظ الدقّة الأصلية (لا يرفعها الترميز) صراحةً."""
    lin = lineage or {}
    return {
        "encoding": "terrain-rgb",
        "base_m": _TERRAIN_RGB_BASE,
        "step_m": _TERRAIN_RGB_STEP,
        # الترميز لا يرفع الدقّة: الدقّة الفعّالة تبقى من المصدر الأصليّ.
        "native_resolution_m": lin.get("native_resolution_m"),
        "effective_resolution_m": lin.get("effective_resolution_m"),
        "is_upsampled": lin.get("is_upsampled", False),
        "terrain_source_id": lin.get("terrain_source_id"),
    }


def resolution_policy(sources: list[dict]) -> dict:
    """ملخّص سياسة الدقّة للحالة/التوثيق — الأساس + المصادر الاختياريّة وحالة تزويدها."""
    baseline = next((s for s in sources if s.get("coverage_type") == "global"), None)
    optional = [s for s in sources if s.get("coverage_type") != "global"]
    return {
        "baseline": None
        if baseline is None
        else {
            "dataset": baseline.get("id"),
            "native_resolution_m": baseline.get("native_resolution_m"),
            "role": "global_fallback",
            "provisioned": bool(baseline.get("provisioned")),
        },
        "optional_sources": [
            {
                "native_resolution_m": s.get("native_resolution_m"),
                "status": s.get("status"),
                "provisioned": bool(s.get("provisioned")),
            }
            for s in optional
        ],
        "selection_policy": ["validated_5m", "validated_10m", "glo30_30m"],
    }
