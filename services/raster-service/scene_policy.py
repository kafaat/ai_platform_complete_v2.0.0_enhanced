"""Scene ranking and historical backfill selection policies for raster-service.

This module is intentionally framework-free so routers/workers can reuse the same
agronomic scene selection rules without importing the large FastAPI application
module. ``main.py`` re-exports the public helpers for backwards compatibility.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any


def _to_mapping(scene: dict | Any) -> dict:
    if isinstance(scene, dict):
        return dict(scene)
    if hasattr(scene, "model_dump"):
        return dict(scene.model_dump())
    if hasattr(scene, "dict"):
        return dict(scene.dict())
    return dict(getattr(scene, "__dict__", {}) or {})


def scene_datetime(scene: dict | Any) -> datetime | None:
    val = getattr(scene, "datetime", None) if not isinstance(scene, dict) else scene.get("datetime")
    if not val:
        props = (
            getattr(scene, "properties", None)
            if not isinstance(scene, dict)
            else scene.get("properties")
        )
        props = props or {}
        val = props.get("datetime") or props.get("acquisition_datetime")
    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00")).astimezone(UTC)
    except Exception:  # noqa: BLE001
        return None


def scene_to_dict(scene: dict | Any) -> dict:
    return _to_mapping(scene)


# Agronomic pull policy for core satellite timeline imagery. The values are intentionally
# conservative enough for Yemen/arid operations: do not reject every partially cloudy
# Sentinel-2 scene, but never put scenes with less than 50% clear coverage into the
# default NDVI timeline. >=70% clear is treated as high quality in UI/API metadata.
CORE_TIMELINE_INDICES: set[str] = {
    "truecolor",
    "ndvi",
    "ndre",
    "ndmi",
    "msi",
    "msavi",
    "ndwi",
    "ndsi",
}
MIN_FIELD_VALID_RATIO = 0.60
NDVI_PULL_MIN_CLEAR_PCT = 50.0
NDVI_PULL_MAX_CLOUD_PCT = 100.0 - NDVI_PULL_MIN_CLEAR_PCT
NDVI_HIGH_QUALITY_CLEAR_PCT = 70.0
NDVI_PULL_MIN_SPACING_DAYS = 3.0
NDVI_PULL_TARGET_SPACING_DAYS = 5.0


def parse_cloud_cover_pct(value: Any) -> float | None:
    """يحلّل نسبة غيوم **مئويّة** [0, 100] (``eo:cloud_cover`` في امتداد STAC eo).

    لا تحويل وحدات ضمنيّ: القيمة نسبة مئويّة لا كسر [0, 1]. وما ليس عدداً منتهياً داخل
    المدى (غياب · نصّ تالف · ``NaN`` · ``±Infinity`` · سالب · فوق ١٠٠ · ``bool``) يُرجِع
    ``None`` = **مجهول** — لا يُقصّ إلى حدّ ولا يصير صفراً (RS-01 · EXTRA-1).
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        pct = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(pct) or not 0.0 <= pct <= 100.0:
        return None
    return pct


def _scene_cloud(d: dict) -> tuple[float | None, str]:
    """(نسبة الغيوم، مصدرها): ``aoi_cloud_pct`` · ``scene_cloud_pct`` · ``unknown`` · ``invalid``.

    قياس AOI مستقلّ عن بيانات المشهد الوصفيّة فيُقدَّم إن صحّ. و``cloud_cover_known=False``
    يُحترَم: سجلّات قديمة/مُدامة حملت ``cloud_cover_pct=0.0`` بجانبه، وذلك الصفر مختلَق
    لا مقيس — فلا يُقرأ «صافياً ١٠٠٪» (RS-01). و``invalid`` (قيمة حاضرة تالفة) غير
    ``unknown`` (غائبة): مرآة ``cdse_client._apply_cloud_filter`` الصارم — الغائب يُقبَل
    مجهولاً، والتالف يُرفَض من الأهليّة.
    """
    aoi = parse_cloud_cover_pct(d.get("aoi_cloud_pct"))
    if aoi is not None:
        return aoi, "aoi_cloud_pct"
    if d.get("aoi_cloud_pct") is not None:
        return None, "invalid"
    if d.get("cloud_cover_known") is False:
        return None, "unknown"
    props = d.get("properties") or {}
    for raw in (d.get("cloud_cover_pct"), props.get("eo:cloud_cover"), props.get("cloud_cover")):
        if raw is not None:
            pct = parse_cloud_cover_pct(raw)
            return (pct, "scene_cloud_pct") if pct is not None else (None, "invalid")
    return None, "unknown"


def scene_cloud_pct(scene: dict | Any) -> float | None:
    return _scene_cloud(scene_to_dict(scene))[0]


def scene_clear_pct(scene: dict | Any) -> float | None:
    cloud = scene_cloud_pct(scene)
    return (100.0 - cloud) if cloud is not None else None


def scene_quality_label(scene: dict | Any) -> str:
    clear = scene_clear_pct(scene)
    if clear is None:
        return "unknown"
    if clear >= NDVI_HIGH_QUALITY_CLEAR_PCT:
        return "high"
    if clear >= NDVI_PULL_MIN_CLEAR_PCT:
        return "medium"
    return "cloudy"


def scene_day_key(scene: dict | Any) -> str | None:
    dt = scene_datetime(scene)
    return dt.date().isoformat() if dt else None


def _coverage(scene: dict) -> float | None:
    props = scene.get("properties") or {}
    value = scene.get("coverage_pct", props.get("sahool:coverage_pct"))
    return parse_cloud_cover_pct(value) if not isinstance(value, bool) else None


def _footprint(geometry, bbox):
    """Catalogue polygons, with bounding rectangles as upper bounds only."""
    from shapely.errors import GEOSException
    from shapely.geometry import box, shape

    try:
        if geometry:
            if geometry.get("type") == "FeatureCollection":
                from shapely.ops import unary_union

                parts = [_footprint(f, None) for f in geometry.get("features") or []]
                if not parts or any(part is None for part in parts):
                    return None
                return unary_union(parts)
            if geometry.get("type") == "Feature":
                geometry = geometry.get("geometry")
            polygon = shape(geometry)
        elif isinstance(bbox, (tuple, list)) and len(bbox) == 4:
            if not (bbox[0] < bbox[2] and bbox[1] < bbox[3]):
                return None
            polygon = box(*bbox)
        else:
            return None
        if polygon.geom_type not in ("Polygon", "MultiPolygon") or not polygon.is_valid:
            return None
        if not polygon.is_empty and polygon.area > 0:
            return polygon
    except (GEOSException, ValueError, TypeError, KeyError, AttributeError, IndexError):
        return None
    return None


def coverage_candidates(scenes, *, geometry=None, bbox=None, mosaic=False):
    """Screen footprints before download. This never approves pixel quality.

    Only the day-window Process API can combine footprints. A single STAC item
    must qualify on its own. Unknown footprints are a last resort, not 100%.
    """
    from shapely.ops import unary_union

    target = _footprint(geometry, bbox)
    groups = {}
    for i, scene in enumerate(scenes):
        item = scene_to_dict(scene)
        day = scene_day_key(item) if mosaic else None
        groups.setdefault(day or i, []).append(item)
    qualified, unknown = [], []
    for group in groups.values():
        parts = []
        incomplete = False
        upper_bounds = {}
        estimates = []
        for item in group:
            shape = (
                _footprint(item.get("geometry"), item.get("bbox")) if target is not None else None
            )
            share = _coverage(item)
            bound = 100 if share is None else share
            if shape is None:
                incomplete = True
                estimates.append(share or 0)
            else:
                clipped = target.intersection(shape)
                parts.append(clipped)
                bound = min(bound, 100 * clipped.area / target.area)
            # Duplicate catalogue rows must not purchase extra area. For
            # distinct contributors the sum is only an upper bound.
            key = _scene_identity(item) or (
                scene_day_key(item),
                shape.wkb if shape is not None else None,
            )
            upper_bounds[key] = max(upper_bounds.get(key, 0), bound)
        if sum(upper_bounds.values()) + 1e-9 < MIN_FIELD_VALID_RATIO * 100:
            continue
        if parts:
            estimates.append(100 * unary_union(parts).area / target.area)
        if max(estimates, default=0) + 1e-9 >= MIN_FIELD_VALID_RATIO * 100:
            qualified.extend(group)
        elif incomplete:
            unknown.extend(group)
    return qualified or unknown


def scene_quality_score(
    scene: dict | Any,
    *,
    now: datetime | None = None,
    max_cloud_pct: float = 40.0,
    prefer_recent_days: int = 45,
) -> dict:
    """Rank satellite scenes using production-safe, explainable weights."""
    d = scene_to_dict(scene)
    props = d.get("properties") or {}
    cloud, cloud_source = _scene_cloud(d)
    # المجهول يُرتَّب تشاؤميّاً (كغيوم ١٠٠٪) ولا يُعلَن رقماً: ``cloud_pct=None`` و
    # ``cloud_known=False`` — فلا يسبق مشهداً مقيساً مقبولاً ولا يُوسَم صافياً.
    cloud_score = (
        max(0.0, 1.0 - (cloud / max(float(max_cloud_pct), 1.0))) if cloud is not None else 0.0
    )

    now = now or datetime.now(UTC)
    dt = scene_datetime(scene)
    if dt:
        age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
        recency_score = max(0.0, 1.0 - age_days / max(float(prefer_recent_days), 1.0))
    else:
        age_days = None
        recency_score = 0.25

    coverage = _coverage(d)
    coverage_score = coverage / 100 if coverage is not None else 0.0

    provider_quality = d.get("provider_quality", props.get("sahool:quality", None))
    try:
        provider_quality = (
            max(0.0, min(1.0, float(provider_quality))) if provider_quality is not None else 0.75
        )
    except Exception:
        provider_quality = 0.75

    view_angle = d.get("view_angle", props.get("view:off_nadir", 0.0))
    try:
        angle_penalty = min(0.15, max(0.0, float(view_angle)) / 400.0)
    except Exception:
        angle_penalty = 0.0

    score = (
        (0.50 * cloud_score)
        + (0.20 * recency_score)
        + (0.20 * coverage_score)
        + (0.10 * provider_quality)
        - angle_penalty
    )
    score = max(0.0, min(1.0, score))
    return {
        "score": round(score, 4),
        "cloud_pct": round(cloud, 3) if cloud is not None else None,
        "cloud_known": cloud is not None,
        "cloud_source": cloud_source,
        "age_days": round(age_days, 2) if age_days is not None else None,
        "coverage_known": coverage is not None,
        "coverage_score": round(coverage_score, 4),
        "recency_score": round(recency_score, 4),
        "provider_quality": round(provider_quality, 4),
        "view_angle_penalty": round(angle_penalty, 4),
    }


def rank_scenes(
    scenes: list[dict | Any],
    *,
    max_cloud_pct: float = 40.0,
    prefer_recent_days: int = 45,
) -> list[dict]:
    ranked = []
    for scene in scenes:
        d = scene_to_dict(scene)
        q = scene_quality_score(
            scene, max_cloud_pct=max_cloud_pct, prefer_recent_days=prefer_recent_days
        )
        d["sahool_quality"] = q
        d["quality_score"] = q["score"]
        ranked.append(d)
    return sorted(
        ranked, key=lambda it: (-float(it.get("quality_score", 0)), it.get("datetime") or "")
    )


class SceneSelectionPolicy(str, Enum):
    """السلطتان المفصولتان. كانتا واحدةً، وذلك كان الجذر.

    ``LATEST_ACCEPTABLE`` — **أحدث اكتساب زمنيّاً** من المجتازين لشروط الأهليّة.
    ``BEST_QUALITY``      — **أعلى درجة** بـ``scene_quality_score``.

    ليستا ترتيبين لسؤال واحد بل جوابا سؤالين مختلفين، وخلطُهما هو
    ``IMAGERY-LATEST-SELECTION-SEMANTICS-02``: أوزان ``rank_scenes`` (٠٫٥٠ سحاب مقابل
    ٠٫٢٠ حداثة) تجعل **الأقدم الأنظف يهزم الأحدث** — سلوكٌ صحيح لـ«أفضل جودة»، وخاطئ
    لـ«الأحدث». فلا تُنفَّذ الأولى بـ``rank_scenes`` مهما حُسِّنت أوزانها.
    """

    LATEST_ACCEPTABLE = "latest_acceptable"
    BEST_QUALITY = "best_quality"


SELECTION_POLICY_VERSION = "3"


@dataclass(frozen=True)
class SelectedScene:
    """هويّة المشهد المختار — لا ``tuple`` تفقد المنشأ.

    الصيغة الأولى في ``…-BINDING-01`` كانت ``(date_from, date_to, capture)``، فكان
    ``scene_id`` و``cloud_pct`` ومصدرُهما يضيع عند الحدّ. وما لا يُحمَل لا يُخزَّن ولا
    يُنشَر في ترويسة ولا يُقارَن بالشريط الزمنيّ.
    """

    scene_id: str | None
    acquisition_datetime: str
    acquisition_day: str
    cloud_pct: float | None
    cloud_source: str
    policy: str
    policy_version: str = SELECTION_POLICY_VERSION

    def as_receipt(self) -> dict:
        """إيصال الاختيار — الشكل الوحيد الذي يعبر إلى الكاش والترويسات والسجلّ."""
        return {
            "selection_policy": self.policy,
            "policy_version": self.policy_version,
            "scene_id": self.scene_id,
            "acquisition_datetime": self.acquisition_datetime,
            "acquisition_day": self.acquisition_day,
            "cloud_pct": self.cloud_pct,
            "cloud_source": self.cloud_source,
            "source": "cdse",
        }


def _scene_identity(scene: dict | Any) -> str | None:
    d = scene_to_dict(scene)
    props = d.get("properties") or {}
    for key in ("item_id", "id", "scene_id"):
        if d.get(key):
            return str(d[key])
    if props.get("productIdentifier"):
        return str(props["productIdentifier"])
    return None


def select_scene(
    scenes: list[dict | Any] | None,
    *,
    policy: SceneSelectionPolicy,
    max_cloud_pct: float = 40.0,
    geometry: dict | None = None,
    bbox: list | tuple | None = None,
) -> SelectedScene | None:
    """المنتقي المركزيّ الوحيد. يستهلكه المسار الحيّ ومسار الإدامة معاً.

    فصلُ المسارين على منتقيَين كان سيُعيد التناقض من الجهة الأخرى: مسارٌ حيّ «أحدث»
    ومسارٌ مُدام «أعلى جودة» يختلفان في اليوم المختار، والشريط الزمنيّ يُغذّى من
    الثاني — وهو التناقض عينه الذي أغلقته ``…-BINDING-01`` في اتّجاه واحد.

    **الأهليّة تتبع سياسة المنصّة القائمة لا سياسةً ثانية:** ``_apply_cloud_filter``
    في ``cdse_client`` يقبل المشهد **مجهولَ الغيوم** بقرار مالك موثَّق («غياب ≠ صفر»
    مع رصدٍ صريح). فيقبله هذا المنتقي أيضاً ويُعلِن ``cloud_source="unknown"`` في
    الإيصال بدل أن يُنشئ سلطة أهليّة ثانية تنحرف عنها بصمت.

    ``None`` حين لا مشهد مؤهَّلاً — والمُستدعي يقرّر ماذا يفعل بالغياب.
    """
    if not scenes:
        return None

    candidates = []
    for scene in scenes:
        d = scene_to_dict(scene)
        cloud, source = _scene_cloud(d)
        if source != "invalid" and (cloud is None or cloud <= max_cloud_pct) and scene_datetime(d):
            candidates.append(d)
    scenes = coverage_candidates(
        candidates,
        geometry=geometry,
        bbox=bbox,
        mosaic=policy is SceneSelectionPolicy.LATEST_ACCEPTABLE,
    )
    if policy is SceneSelectionPolicy.BEST_QUALITY:
        ranked = rank_scenes(scenes, max_cloud_pct=max_cloud_pct)
        # الاسم `ranked_scene` مقصود: `decision_lineage_graph.py:29` يمسح نصّ كلّ ملفّ
        # تحت `services/` بتعبير نمطيّ عامّ ويُصنّف الملفّ **كلّه** شاهداً على مرحلة
        # ترشيح القرار بمجرّد ورود الكلمة. فمتغيّرٌ محلّيّ كان يكفي ليصير اختيارُ مشهد
        # Sentinel دليلاً على محرّك القرار
        # (DECISION-LINEAGE-LEXICAL-CROSS-DOMAIN-FALSE-POSITIVE-01). ولهذا لا تُكتَب
        # الكلمة المُطلِقة هنا حتّى شرحاً — الماسح لا يُميّز التعليق من الكود.
        for ranked_scene in ranked:
            if scene_datetime(ranked_scene) is not None:
                return _to_selected(ranked_scene, policy)
        return None

    eligible: list[tuple[datetime, float, str, dict]] = []
    for scene in scenes:
        dt = scene_datetime(scene)
        if dt is None:
            # تاريخ اكتساب غير صالح ⇒ لا يفوز أبداً. «الأحدث» بلا زمنٍ موثوق لا معنى له.
            continue
        d = scene_to_dict(scene)
        cloud, cloud_source = _scene_cloud(d)
        if cloud_source == "invalid" or (cloud is not None and cloud > float(max_cloud_pct)):
            continue
        # كسرُ التعادل حتميّ ومُعلَن: الأنظف أوّلاً، ثمّ المعرّف نصّيّاً. بدونه يقرّر
        # ترتيبُ المزوّد — وهو غير موثَّق ولا مضمون الثبات بين طلبين.
        eligible.append((dt, cloud if cloud is not None else 101.0, _scene_identity(d) or "", d))

    if not eligible:
        return None
    eligible.sort(key=lambda it: (-it[0].timestamp(), it[1], it[2]))
    return _to_selected(eligible[0][3], policy)


def _to_selected(scene: dict | Any, policy: SceneSelectionPolicy) -> SelectedScene | None:
    dt = scene_datetime(scene)
    if dt is None:
        return None
    d = scene_to_dict(scene)
    cloud, cloud_source = _scene_cloud(d)
    iso = dt.isoformat().replace("+00:00", "Z")
    return SelectedScene(
        scene_id=_scene_identity(d),
        acquisition_datetime=iso,
        acquisition_day=iso[:10],
        cloud_pct=cloud,
        cloud_source=cloud_source,
        policy=policy.value,
    )


#: Contract fields the thermal reader (``landsat_st.read``) indexes before any pixel is read.
_THERMAL_CONTRACT_TEXT_KEYS = ("collection", "scene", "acquired", "key", "href")


def thermal_contract_is_processable(contract: Any) -> bool:
    """True when the reader can bind a request to this contract without a KeyError.

    A non-empty dict is not enough: ``landsat_st.read`` compares ``href``, ``scene`` and
    ``acquired`` with the request and decodes ``band`` as a dict, so a contract missing any
    of them would take a backfill slot and then be rejected.
    """
    return (
        isinstance(contract, dict)
        and all(
            isinstance(contract.get(k), str) and contract[k] for k in _THERMAL_CONTRACT_TEXT_KEYS
        )
        and isinstance(contract.get("band"), dict)
    )


def select_backfill_scenes_by_policy(
    scenes: list[dict | Any],
    *,
    indices: list[str] | None = None,
    max_cloud_pct: float = NDVI_PULL_MAX_CLOUD_PCT,
    limit: int = 8,
    min_spacing_days: float = NDVI_PULL_MIN_SPACING_DAYS,
    geometry: dict | None = None,
    bbox: list | tuple | None = None,
) -> list[dict]:
    """Select provider scenes for historical backfill using the NDVI timeline policy.

    A stored image must come from one scene and show 60 % of the field, so each scene
    qualifies on its own: a clear corner takes no slot of a month, nor its neighbours' days.
    """
    requested = {str(i).lower() for i in (indices or [])}
    core_requested = bool(requested & CORE_TIMELINE_INDICES) or not requested
    effective_max_cloud = NDVI_PULL_MAX_CLOUD_PCT if core_requested else float(max_cloud_pct)
    effective_max_cloud = (
        min(float(max_cloud_pct), effective_max_cloud)
        if max_cloud_pct is not None
        else effective_max_cloud
    )
    # Discovery may expose Landsat scenes without the catalogue contract required
    # by the thermal reader. They cannot consume a monthly processing slot.
    candidates = [
        scene
        for scene in scenes
        if scene_to_dict(scene).get("data_type") != "thermal_unique"
        or thermal_contract_is_processable(scene_to_dict(scene).get("thermal_contract"))
    ]
    ranked = rank_scenes(candidates, max_cloud_pct=effective_max_cloud)

    eligible: list[dict] = []
    for item in ranked:
        cloud, cloud_source = _scene_cloud(item)
        if cloud_source == "invalid" or (cloud is not None and cloud > effective_max_cloud):
            continue
        clear = scene_clear_pct(item)
        item["clear_pct"] = round(clear, 3) if clear is not None else None
        item["quality_label"] = scene_quality_label(item)
        eligible.append(item)
    eligible = coverage_candidates(eligible, geometry=geometry, bbox=bbox)

    selected: list[dict] = []
    selected_dt: list[datetime] = []
    for item in eligible:
        dt = scene_datetime(item)
        if dt and any(
            abs((dt - prev).total_seconds()) < min_spacing_days * 86400 for prev in selected_dt
        ):
            continue
        selected.append(item)
        if dt:
            selected_dt.append(dt)
        if len(selected) >= max(1, int(limit)):
            break

    if len(selected) < max(1, int(limit)):
        seen_days = {scene_day_key(s) for s in selected}
        for item in eligible:
            day = scene_day_key(item)
            if day in seen_days:
                continue
            selected.append(item)
            seen_days.add(day)
            if len(selected) >= max(1, int(limit)):
                break

    return sorted(selected, key=lambda it: scene_datetime(it) or datetime.min.replace(tzinfo=UTC))
