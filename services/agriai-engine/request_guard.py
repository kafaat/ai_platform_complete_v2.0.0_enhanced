"""SAHOOL agriai-engine — request_guard.py: ما يجري قبل أن يلمس FastAPI الجسم (ADR-0056 §1).

FastAPI يقرأ الجسم كاملاً ويُحلّله ويتحقّق منه **في حلقة الأحداث وقبل** فحص التوكن. مقيس على
``e49bf377``: جسمٌ 11–48 MB يحجب ``/healthz`` من 4 إلى 12 ثانية ويرفع RSS إلى 536–1249 MB، ولو كان
الطلب مرفوضاً أو كان الثقل في حقلٍ مجهول يتجاهله النموذج. الترتيب هنا:

1. التوكن من الترويسة وحدها: 401/503 بلا قراءة بايتٍ من الجسم.
2. الجسم بسقف ``MAX_REQUEST_BODY_BYTES`` على البايتات **الواصلة فعلاً** (``Content-Length`` اختصارٌ
   للرفض المبكّر لا مصدرُ ثقة)، وضمن موعد الطلب.
3. في خيطٍ لا في الحلقة: تحليل JSON، وعدُّ قيم الطلب **كلّه** ومنها الحقول المجهولة، ثمّ تحقّق
   النموذج. FastAPI يستلم النموذج جاهزاً فلا يُعيد العمل.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from fastapi.routing import APIRoute
from starlette.requests import ClientDisconnect

# أكبر طلبٍ من مُنادٍ حقيقيّ اليوم (المشرف: ``server_facts.WEATHER_WINDOW_MAX_DAYS`` = 366 يوماً)
# دون 100 KB و4 آلاف قيمة. وأكثفُ طلبٍ ضمن سقوف العقد (731 يوماً × 12 مفتاحاً، مكرَّرةً في
# ``weather`` و``agronomic_context``، مع 20 مرشّحاً) نحو 460 KB و19.3 ألف قيمة. السقفان فوق الاثنين،
# ويُثبّت الهامشين ``test_real_and_densest_legitimate_requests_fit_the_caps``.
MAX_REQUEST_BODY_BYTES = 1024 * 1024
MAX_REQUEST_VALUES = 25_000
# دون حدّ عودية المُحلّل بكثير، وفوق أيّ حقلٍ مقبول (عمق الحقل 12 + 3 مستويات للحاوية).
MAX_REQUEST_DEPTH = 32


def _check_request_values(root: Any) -> None:
    """يعدّ كلّ dict/list/scalar في الطلب مستوىً مستوىً (لا عودية) ويقف عند أوّل تجاوز."""
    seen = 1
    level: list[Any] = [root]
    for _ in range(MAX_REQUEST_DEPTH):
        below: list[Any] = []
        for node in level:
            if not isinstance(node, (dict, list)):
                continue
            seen += len(node)
            if seen > MAX_REQUEST_VALUES:
                raise HTTPException(
                    422, {"error": "request_too_many_values", "max_values": MAX_REQUEST_VALUES}
                )
            children = node.values() if isinstance(node, dict) else node
            below.extend(child for child in children if isinstance(child, (dict, list)))
        if not below:
            return
        level = below
    raise HTTPException(422, {"error": "request_too_deep", "max_depth": MAX_REQUEST_DEPTH})


def parse_and_validate(body: bytes, field: Any) -> Any:
    """بايتاتٌ محدودة ⇒ نموذج الطلب، أو 422 بالشكل نفسه الذي كان FastAPI يُعيده."""
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RequestValidationError(
            [{"type": "json_invalid", "loc": ("body", exc.pos), "msg": "JSON decode error"}]
        ) from exc
    except (ValueError, RecursionError) as exc:
        # عددٌ أطول من حدّ بايثون للأرقام، أو ترميزٌ غير صالح، أو تداخلٌ يستنفد المُحلّل.
        raise HTTPException(422, {"error": "request_json_unreadable"}) from exc
    _check_request_values(parsed)
    if parsed is None:
        return None  # ``null``: يسمّيه FastAPI حقلاً ناقصاً.
    model, errors = field.validate(parsed, {}, loc=("body",))
    if errors:
        raise RequestValidationError(errors)
    return model


async def read_body(request: Request, deadline: float) -> bytes:
    """يقرأ الجسم ويتوقّف عند أوّل بايتٍ فوق السقف، أيّاً كان ``Content-Length`` أو التقطيع."""
    too_large = HTTPException(
        413, {"error": "request_body_too_large", "max_bytes": MAX_REQUEST_BODY_BYTES}
    )
    declared = request.headers.get("content-length", "")
    if declared.isdecimal() and int(declared[:20]) > MAX_REQUEST_BODY_BYTES:
        raise too_large
    body = bytearray()
    try:
        async with asyncio.timeout_at(deadline):
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_REQUEST_BODY_BYTES:
                    raise too_large
    except ClientDisconnect as exc:
        raise HTTPException(400, {"error": "request_body_incomplete"}) from exc
    except TimeoutError as exc:
        raise HTTPException(408, {"error": "request_body_timeout"}) from exc
    return bytes(body)


class _ValidatedRequest(Request):
    """طلبٌ جسمُه مقروء ومتحقَّق منه: FastAPI يسأل ``body()`` ثمّ ``json()`` فيستلمهما."""

    def __init__(self, request: Request, body: bytes, model: Any) -> None:
        super().__init__(request.scope, request.receive)
        self._raw_body = body
        self._model = model

    async def body(self) -> bytes:
        return self._raw_body

    async def json(self) -> Any:
        return self._model


def guarded_route_class(
    *,
    authorize: Callable[[str | None], None],
    begin_request: Callable[[], float],
    run_blocking: Callable[..., Awaitable[Any]],
) -> type[APIRoute]:
    """صنفُ مسارٍ يحرس كلّ مسارٍ له جسم. الجسم معاملُ نموذجٍ واحد (كما في كلّ مسارات الخدمة)."""

    class GuardedRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            handler = super().get_route_handler()
            field = self.body_field
            if field is None:
                return handler

            async def guarded(request: Request) -> Response:
                authorize(request.headers.get("x-agent-token"))
                deadline = begin_request()
                body = await read_body(request, deadline)
                model = None
                if body:
                    model = await run_blocking(parse_and_validate, body, field, deadline=deadline)
                return await handler(_ValidatedRequest(request, body, model))

            return guarded

    return GuardedRoute
