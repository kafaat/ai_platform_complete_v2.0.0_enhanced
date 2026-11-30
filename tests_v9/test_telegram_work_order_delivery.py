"""Import the real aiogram bot and verify honest work-order receipts."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

pytestmark = pytest.mark.unit
BOT = Path(__file__).resolve().parents[1] / "bots/telegram"


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.syspath_prepend(str(BOT))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:synthetic-unit-test-token")
    for key in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy"):
        monkeypatch.delenv(key, raising=False)
    spec = importlib.util.spec_from_file_location("telegram_delivery_test", BOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    mod.user_cache[7] = {"token": "synthetic-user-token"}
    return mod


def context():
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(message_id=11, chat=SimpleNamespace(id=22), edit_text=AsyncMock()),
        answer=AsyncMock(),
    )
    state = SimpleNamespace(
        get_data=AsyncMock(
            return_value={
                "pest_task": {
                    "message_id": 11,
                    "field_id": "f-1",
                    "recommendation": {"id": "rec-1", "wo_type": "scouting"},
                }
            }
        )
    )
    return callback, state


@pytest.mark.asyncio
async def test_unlinked_user_cannot_create(bot, respx_mock):
    bot.user_cache.clear()
    callback, state = context()
    await bot.cb_create_pest_task(callback, state)
    callback.message.edit_text.assert_not_awaited()
    assert len(respx_mock.calls) == 0
    assert "/link" in callback.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_old_button_cannot_create_new_recommendation(bot, respx_mock):
    callback, state = context()
    callback.message.message_id = 999
    await bot.cb_create_pest_task(callback, state)
    callback.message.edit_text.assert_not_awaited()
    assert len(respx_mock.calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, json={"persisted": False}),
        httpx.Response(200, json={"persisted": True}),
    ],
)
async def test_no_success_text_without_persisted_identifier(bot, response, respx_mock):
    respx_mock.post(f"{bot.PLATFORM_URL}/api/v1/work-orders/from-recommendation").mock(
        return_value=response
    )
    callback, state = context()
    await bot.cb_create_pest_task(callback, state)
    callback.message.edit_text.assert_not_awaited()
    assert "تعذر تأكيد" in callback.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_forbidden_explains_the_role_instead_of_asking_to_retry(bot, respx_mock):
    """403 (ACTIVITY_PLAN): المزارعُ (worker) لا يُطلَب منه إعادةُ المحاولة بل يُحال للمدير."""
    route = respx_mock.post(f"{bot.PLATFORM_URL}/api/v1/work-orders/from-recommendation").mock(
        return_value=httpx.Response(403, json={"detail": "activity:plan"})
    )
    callback, state = context()
    await bot.cb_create_pest_task(callback, state)
    callback.message.edit_text.assert_not_awaited()
    message = callback.answer.call_args.args[0]
    assert message == bot.WORK_ORDER_FORBIDDEN_AR
    assert "مدير" in message and "مهندس زراعيّ" in message and "أعد المحاولة" not in message
    assert callback.answer.call_args.kwargs == {"show_alert": True}
    assert len(route.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(422, json={"detail": {"code": "CHEMICAL_LINEAGE_REQUIRED"}}),
        httpx.Response(200, json={"inferred": False, "persisted": False}),
    ],
)
async def test_unplannable_or_chemical_recommendation_is_not_a_retry(bot, response, respx_mock):
    """رفضُ السلسلة الكيميائيّة أو توصيةٌ بلا عملٍ محدَّد ليسا عطلاً عابراً: لا «أعد المحاولة»."""
    respx_mock.post(f"{bot.PLATFORM_URL}/api/v1/work-orders/from-recommendation").mock(
        return_value=response
    )
    callback, state = context()
    await bot.cb_create_pest_task(callback, state)
    callback.message.edit_text.assert_not_awaited()
    message = callback.answer.call_args.args[0]
    assert message == bot.WORK_ORDER_NOT_ACTIONABLE_AR and "أعد المحاولة" not in message


@pytest.mark.asyncio
async def test_real_receipt_and_stable_retry_identity(bot, respx_mock):
    route = respx_mock.post(f"{bot.PLATFORM_URL}/api/v1/work-orders/from-recommendation").mock(
        return_value=httpx.Response(200, json={"persisted": True, "work_order_id": "wo-123"})
    )
    callback, state = context()
    await bot.cb_create_pest_task(callback, state)
    await bot.cb_create_pest_task(callback, state)
    assert "wo-123" in callback.message.edit_text.call_args.args[0]
    requests = [call.request for call in route.calls]
    assert requests[0].headers["idempotency-key"] == requests[1].headers["idempotency-key"]
    assert requests[0].headers["authorization"] == "Bearer synthetic-user-token"
    assert json.loads(requests[0].content)["field_id"] == "f-1"


def test_voice_handler_precedes_generic_text_handler(bot):
    callbacks = [handler.callback.__name__ for handler in bot.router.message.handlers]
    assert callbacks.index("cmd_voice") < callbacks.index("handle_natural_language")


@pytest.mark.asyncio
async def test_pest_photo_flow_does_not_claim_an_image_analysis_it_never_runs(bot, monkeypatch):
    """The bot keeps only the Telegram file id — the bytes reach no model — yet it said
    "analysing the image with AI". Now it says the image is not analysed, and the answer
    carries a disclaimer that it is general guidance."""
    wait_msg = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7),
        photo=[SimpleNamespace(file_id="ph-1", file_size=1000)],
        answer=AsyncMock(return_value=wait_msg),
    )
    state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock(), clear=AsyncMock())
    monkeypatch.setattr(bot.bot, "get_file", AsyncMock())
    monkeypatch.setattr(
        bot, "call_supervisor", AsyncMock(return_value={"response_ar": "راقب الأوراق"})
    )
    await bot.process_pest_photo(message, state)
    first = message.answer.call_args_list[0].args[0]
    assert "الذكاء الاصطناعي" not in first and "تحليل الصورة" not in first
    assert first == bot.PEST_PHOTO_NOT_ANALYSED_MD2
    final = wait_msg.edit_text.call_args.args[0]
    assert final.startswith(bot.PEST_PHOTO_DISCLAIMER_MD2) and "راقب الأوراق" in final
