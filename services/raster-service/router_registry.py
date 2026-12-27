"""router_registry.py — تسجيل تلقائيّ لراوترات raster-service (نمط تفكيك المنصّة).

كلّ وحدة في حزمة ``routers/`` تُصدّر ``router = APIRouter()`` تُضمَّن تلقائيّاً في
التطبيق **بلا prefix** (المسارات تبقى كما هي تماماً — تفكيك محفوظ السلوك). يُستدعى
``register_routers(app)`` في **نهاية** ``main.py`` بعد تعريف ``app``. الراوترات
تستورد الآن الوحدات المفككة مباشرةً، لذلك يبقى ``main.py`` واجهة تشغيل لا تبعية عمل.
"""

from __future__ import annotations

import importlib
import logging
import os
import pkgutil

from fastapi import APIRouter, HTTPException, Request

logger = logging.getLogger("raster-service")


_IMPORTING: set[str] = set()  # router modules a registration is importing right now

REQUIRED_ROUTER_MODULES: frozenset[str] = frozenset(
    {
        "analysis",
        "cdse_tiles",
        "drone_quality_records",
        "fields",
        "follow_up",
        "imagery",
        "imagery_search",
        "jobs",
        "observability",
        "observation_feed",
        "processing",
        "registry_writes",
        "soil_tiles",
        "stac",
        "storage",
        "terrain_tiles",
        "tiles",
        "timeseries_routes",
    }
)


def _refuse_startup_on_router_failure() -> bool:
    """Production refuses to start with a required router missing; elsewhere stay diagnosable.

    The container and Compose health checks probe ``/healthz``, so a 503 on ``/readyz`` alone
    would not stop traffic there. ``SAHOOL_ROUTER_LOAD_POLICY`` (``fail_startup`` or
    ``not_ready``) overrides the default derived from ``SAHOOL_ENV``.
    """
    policy = os.getenv("SAHOOL_ROUTER_LOAD_POLICY", "").strip().lower()
    if policy in {"fail_startup", "not_ready"}:
        return policy == "fail_startup"
    return os.getenv("SAHOOL_ENV", "").strip().lower() in {"production", "prod"}


def register_routers(app, *, required: frozenset[str] | None = None) -> list[str]:
    """يضمّ كلّ ``router`` في حزمة ``routers/`` إلى ``app``. يُرجِع أسماء ما سُجِّل.

    آمن: غياب الحزمة أو تعذّر استيراد وحدة لا يُسقِط التطبيق (يُسجَّل ويُتخطّى).
    """
    registered: list[str] = []
    # ARCH-01: liveness survives a broken router, readiness does not. /readyz reads this
    # mapping (module name -> exception class name, never the message) and answers 503.
    failures: dict[str, str] = {}
    app.state.router_import_failures = failures
    try:
        import routers as _routers_pkg
    except ImportError as exc:
        failures["routers"] = type(exc).__name__
        return _settle(registered, failures)
    deferred: set[str] = set()
    for mod_info in sorted(pkgutil.iter_modules(_routers_pkg.__path__)):
        if mod_info.name in _IMPORTING:
            # Re-entrant registration (``main`` loaded under a second module name while this
            # router is still importing): the outer registration includes it when it finishes.
            deferred.add(mod_info.name)
            continue
        _IMPORTING.add(mod_info.name)
        try:
            mod = importlib.import_module(f"routers.{mod_info.name}")
        except Exception as exc:  # noqa: BLE001 — recorded for readiness, liveness stays up
            failures[mod_info.name] = type(exc).__name__
            logger.exception("تعذّر استيراد راوتر routers.%s — يُتخطّى", mod_info.name)
            continue
        finally:
            _IMPORTING.discard(mod_info.name)
        router = getattr(mod, "router", None)
        if not isinstance(router, APIRouter) or not router.routes:
            # No exception is raised for this, and the routes are just as absent.
            failures[mod_info.name] = "RouterNotExported"
            logger.error("routers.%s exports no router with routes", mod_info.name)
            continue
        _include_flat(app, router)
        registered.append(mod_info.name)
        logger.info("راوتر مُسجَّل تلقائيّاً: routers.%s", mod_info.name)
    expected = REQUIRED_ROUTER_MODULES if required is None else required
    for name in sorted(expected - set(registered) - set(failures) - deferred):
        failures[name] = "RouterModuleMissing"  # never discovered: deleted or not packaged
        logger.error("required router routers.%s was not found", name)
    return _settle(registered, failures)


def _settle(registered: list[str], failures: dict[str, str]) -> list[str]:
    if failures and _refuse_startup_on_router_failure():
        summary = ", ".join(f"{name}={kind}" for name, kind in sorted(failures.items()))
        raise RuntimeError(f"required routers unavailable, refusing to start: {summary}")
    return registered


def require_all_routers_loaded(request: Request) -> None:
    """Readiness dependency (ARCH-01): 503 while any required router is unavailable.

    The process stays alive (``/healthz``) so the failure can be diagnosed, but it does not
    advertise readiness with part of its API missing. The body names modules and exception
    classes only, never the exception message.
    """
    failures = getattr(request.app.state, "router_import_failures", None)
    if failures:
        raise HTTPException(
            status_code=503,
            detail={
                "status": "not_ready",
                "reason": "router_import_failures",
                "router_import_failures": dict(sorted(failures.items())),
            },
        )


def _include_flat(app, router) -> None:
    """يضمّ ``router`` بحيث تظهر مساراته **مسطّحةً** في ``app.routes`` (بلا prefix).

    خلفيّة: ``app.include_router`` في Starlette الحديثة (≥1.3) يلفّ الراوتر في كائن
    ``_IncludedRouter`` كسول (lazy) فلا تُسطَّح مساراته في ``app.routes`` — فيختلّ
    عدّ المسارات وحارس التفكيك الذي يعدّ ``r.path`` على ``app.routes``. لتجنّب ذلك
    نُمدّد قائمة مسارات التطبيق بمسارات الراوتر مباشرةً (راوتراتنا بلا prefix وكلّها
    ``APIRoute`` مبنيّة عبر ``@router.<m>`` — فالتمديد مكافئ سلوكيّاً لـ
    ``include_router`` الكلاسيكيّ: نفس كائنات المسار، نفس المطابقة والمخطّط). نتفادى
    التكرار إن سُجِّل المسار مسبقاً (إعادة استيراد). يبقى ``include_router`` متاحاً
    للإصدارات التي تُسطّح أصلاً، لكنّ التمديد المباشر أمتن عبر الإصدارات.
    """
    # إصلاح P0 (dependency_overrides): إلحاق كائنات المسار خاماً يكسر ربطها بموفِّر
    # التطبيق فلا تُطبَّق app.dependency_overrides (اختبارات الحقن للـauth تفشل). Starlette
    # 1.3.1 يُسطّح include_router في app.routes أصلاً — فنعود للطريق القياسيّ (يربط بالسياق).
    existing = {
        (getattr(r, "path", None), frozenset(getattr(r, "methods", None) or ())) for r in app.routes
    }
    fresh = [
        rt
        for rt in router.routes
        if (getattr(rt, "path", None), frozenset(getattr(rt, "methods", None) or ()))
        not in existing
    ]
    if not fresh:
        return
    _tmp = router.__class__()
    _tmp.routes = fresh
    app.include_router(_tmp)
