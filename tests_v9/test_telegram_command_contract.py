"""R3 BOT-C01/BOT-C02: every inline button and every /help command reaches a real handler.

The real aiogram router is imported and its registered filters are evaluated against synthetic
updates, in registration order, as the dispatcher would for a user outside any FSM state. No
handler is executed (except cmd_help, to read its text), and nothing touches Telegram or the
supervisor.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit
BOT = Path(__file__).resolve().parents[1] / "bots/telegram"

#: what each advertised command is meant to run (the reply-keyboard handler of the same feature)
INTENDED_HANDLER = {
    "start": "cmd_start",
    "link": "cmd_link",
    "ndvi": "cmd_ndvi",
    "weather": "cmd_weather",
    "pest": "cmd_pest_start",
    "market": "cmd_market",
    "advice": "cmd_advice",
    "optimize": "cmd_optimize",
    "settings": "cmd_settings",
    "help": "cmd_help",
}


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.syspath_prepend(str(BOT))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:synthetic-unit-test-token")
    for key in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy"):
        monkeypatch.delenv(key, raising=False)
    spec = importlib.util.spec_from_file_location("telegram_command_contract_test", BOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def _user():
    from aiogram.types import User

    return User(id=7, is_bot=False, first_name="unit")


def _message(text: str):
    from aiogram.types import Chat, Message

    return Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=7, type="private"),
        from_user=_user(),
        text=text,
    )


def _callback(data: str):
    from aiogram.types import CallbackQuery

    return CallbackQuery(id="1", from_user=_user(), chat_instance="unit", data=data)


async def _first_handler(observer, event, bot_obj):
    """The callback the dispatcher would pick for ``event`` with no FSM state."""
    for handler in observer.handlers:
        matched, _ = await handler.check(event, bot=bot_obj, raw_state=None)
        if matched:
            return handler.callback
    return None


def _produced_callback_data() -> list[str]:
    """Every ``callback_data=`` the bot source builds; an f-string's fields become ``x``."""
    tree = ast.parse((BOT / "main.py").read_text(encoding="utf-8"))
    produced = []
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "callback_data":
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                produced.append(value.value)
            elif isinstance(value, ast.JoinedStr):
                produced.append(
                    "".join(
                        part.value if isinstance(part, ast.Constant) else "x"
                        for part in value.values
                    )
                )
            else:
                pytest.fail(f"callback_data at line {node.lineno} is not statically known")
    return produced


def _help_commands(bot) -> list[str]:
    message = SimpleNamespace(answer=AsyncMock())
    asyncio.run(bot.cmd_help(message))
    text = message.answer.call_args.args[0]
    return re.findall(r"\*/([a-z_]+)\*", text)


def test_every_inline_button_has_a_callback_handler(bot):
    produced = _produced_callback_data()
    assert len(produced) >= 3, produced  # the scan itself still sees the bot's buttons
    orphans = [
        data
        for data in produced
        if asyncio.run(_first_handler(bot.router.callback_query, _callback(data), bot.bot)) is None
    ]
    assert orphans == [], f"inline buttons whose tap reaches no handler: {orphans}"


def test_help_lists_only_commands_that_reach_their_handler(bot):
    advertised = _help_commands(bot)
    assert "help" in advertised and "start" in advertised, advertised
    routed = {
        command: asyncio.run(_first_handler(bot.router.message, _message(f"/{command}"), bot.bot))
        for command in advertised
    }
    wrong = {
        command: getattr(callback, "__name__", None)
        for command, callback in routed.items()
        if callback is None or callback.__name__ != INTENDED_HANDLER.get(command)
    }
    assert wrong == {}, (
        "/help advertises commands that are not registered (they fall through to the "
        f"natural-language handler or nowhere): {wrong}"
    )
