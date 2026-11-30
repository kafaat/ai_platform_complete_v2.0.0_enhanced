"""router_registry.py — تسجيل تلقائيّ لراوترات actuator-service (نمط تفكيك المنصّة).

كلّ وحدة في حزمة ``routers/`` تُصدّر ``router = APIRouter()`` تُضمَّن تلقائيّاً في
التطبيق **بلا prefix** (المسارات تبقى كما هي تماماً — تفكيك محفوظ السلوك). يُستدعى
``register_routers(app)`` في **نهاية** ``main.py`` بعد تعريف ``app`` وكلّ التبعيّات
المشتركة — فيُحلّ الاستيراد الدائريّ (وحدات ``routers`` تستورد رموزاً من ``main``).
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from fastapi import HTTPException, Request

logger = logging.getLogger("actuator-service")


def register_routers(app) -> list[str]:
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
        return registered
    for mod_info in sorted(pkgutil.iter_modules(_routers_pkg.__path__)):
        try:
            mod = importlib.import_module(f"routers.{mod_info.name}")
        except Exception as exc:  # noqa: BLE001 — recorded for readiness, liveness stays up
            failures[mod_info.name] = type(exc).__name__
            logger.exception("تعذّر استيراد راوتر routers.%s — يُتخطّى", mod_info.name)
            continue
        router = getattr(mod, "router", None)
        if router is not None:
            _include_flat(app, router)
            registered.append(mod_info.name)
            logger.info("راوتر مُسجَّل تلقائيّاً: routers.%s", mod_info.name)
    return registered


def require_all_routers_loaded(request: Request) -> None:
    """Readiness dependency (ARCH-01): 503 while any router module failed to import.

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

    **إصلاح P0 (سلامة الفعّالات):** كان يُلحِق كائنات المسار مباشرةً بـ``app.router.routes``
    تفادياً للفٍّ افتراضيّ ظُنّ في Starlette ≥1.3 — لكنّ ذلك **يكسر ``app.dependency_overrides``**:
    المسارات تبقى غير مربوطة بموفِّر التطبيق فلا يُطبَّق ``dependency_overrides[_verify_token]``
    (/command يعيد 503 auth بدل بلوغ حارس FEATURE_MANUAL ⇒ 403). التحقّق أثبت أنّ Starlette
    1.3.1 يُسطّح ``include_router`` أصلاً في ``app.routes`` (حارس التفكيك يبقى سليماً)، فنعود
    للطريق القياسيّ الذي يربط المسارات بسياق التطبيق (overrides تعمل). نتفادى التكرار عند
    إعادة الاستيراد بتخطّي المسارات القائمة (path+methods).
    """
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
