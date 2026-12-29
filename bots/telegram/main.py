#!/usr/bin/env python3
"""
SAHOOL Telegram Bot — "مزرعتك في جيبك"
Full-featured farmer assistant bot with AI Agent integration
Commands:
  /start     — Registration & field linking
  /ndvi      — Request NDVI report
  /weather   — 7-day weather forecast
  /pest      — Pest/disease diagnosis (photo)
  /market    — Current market prices
  /contract  — Create forward contract
  /community — Join crop-specific group
  /advice    — Ask AI agricultural advisor
  /optimize  — Optimize farm (Pareto analysis)
  /help      — Command list
  /settings  — Language & preferences
"""

import asyncio
import logging
import os
import re
import time as _time_module
import uuid
from datetime import UTC, datetime

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage as _RedisStorage
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.token import TokenValidationError

import shared  # noqa: F401  masks the secrets of this process in its log

logger = logging.getLogger("sahool.telegram")


# ── Redis-backed ThrottlingMiddleware (T01-T07 fix) ────────────
class RedisThrottlingMiddleware:
    """
    Token Bucket throttling backed by Redis for distributed rate limiting.
    Fixes: T01(shared state), T02(TTL), T07(Redis), T08(role tiers).
    """

    def __init__(
        self, redis_client=None, rate: float = 1.0, burst: int = 3, admin_exempt: bool = True
    ):
        self._redis = redis_client
        self._rate = rate
        self._burst = burst
        self._admin_exempt = admin_exempt
        # Fallback in-memory with bounded size (T02 fix)
        self._local: dict = {}
        self._local_max = 10000

    async def _check_redis(self, key: str) -> bool:
        """Returns True if request is allowed."""
        try:
            count = await self._redis.get(key)
            if count is None:
                await self._redis.setex(key, 60, self._burst - 1)
                return True
            count = int(count)
            if count <= 0:
                return False
            await self._redis.decr(key)
            return True
        except Exception:
            return self._check_local(key)

    def _check_local(self, key: str) -> bool:
        now = _time_module.monotonic()
        if key not in self._local:
            if len(self._local) >= self._local_max:
                # Evict oldest 10% (T02 fix)
                sorted_keys = sorted(self._local, key=lambda k: self._local[k][1])
                for k in sorted_keys[: self._local_max // 10]:
                    del self._local[k]
            self._local[key] = (self._burst - 1, now)
            return True
        tokens, last = self._local[key]
        elapsed = now - last
        tokens = min(self._burst, tokens + elapsed * self._rate)
        if tokens < 1:
            return False
        self._local[key] = (tokens - 1, now)
        return True

    async def __call__(self, handler, event, data):
        from aiogram.types import Message

        uid = getattr(event.from_user, "id", None) if hasattr(event, "from_user") else None
        if not uid:
            return await handler(event, data)

        # T08: admin exempt
        if self._admin_exempt and str(uid) == os.getenv("TELEGRAM_ADMIN_ID", ""):
            return await handler(event, data)

        key = f"sahool:throttle:tg:{uid}"
        allowed = await self._check_redis(key) if self._redis else self._check_local(key)

        if not allowed:
            # T05: log throttled requests
            logger.warning(f"Throttled: Telegram user={uid}")
            if isinstance(event, Message):
                try:
                    await event.answer("⚠️ طلبات كثيرة — انتظر لحظة ثم أعد المحاولة\\.")
                except Exception as e:  # noqa: BLE001 — إشعار throttle تجميليّ: الفشل غير حرج
                    logger.debug("تعذّر إرسال إشعار throttle: %s", e)
            return None

        return await handler(event, data)


# ─── Configuration ─────────────────────────────────────────
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
# B4 fix: compose يمرّر TELEGRAM_WEBHOOK_SECRET — اقرأ الاسم الصحيح (مع fallback)
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", os.getenv("WEBHOOK_SECRET", ""))
REDIS_URL = os.getenv("REDIS_URL", "redis://sahool-redis:6379/2")
SUPERVISOR_URL = os.getenv("SUPERVISOR_AGENT_URL", "http://sahool-supervisor-agent:8000")
PLATFORM_URL = os.getenv("SAHOOL_PLATFORM_URL", "http://sahool-platform:8000")
AUTH_URL = os.getenv("AUTH_SERVICE_URL", "http://sahool-auth:8000")
# ملاحظة B5: البوت لم يعد يصكّ توكنات — لا يحمل سرّ التوقيع إطلاقاً.

if not BOT_TOKEN:
    # B3 fix: خروج نظيف (exit 0) بدل raise → مع restart:unless-stopped كان
    # crash-loop لا نهائي حين يكون التوكن اختياريّاً/فارغاً. الآن يسجّل ويخرج.
    logger.warning("TELEGRAM_BOT_TOKEN غير مضبوط — البوت معطّل (خروج نظيف، لا crash-loop)")
    import sys as _sys

    _sys.exit(0)

# ─── Bot Setup ─────────────────────────────────────────────
# aiogram 3.7+ أزال parse_mode كمعامل لـBot() ⇒ نمرّره عبر DefaultBotProperties
# (تمريره مباشرةً يرمي TypeError وقت التشغيل على 3.7+، بما فيها 3.10/3.28).
# B3 fix (متابعة): التوكن قد يكون غير فارغ لكنّه placeholder غير صالح (مثل
# "your-telegram-token-here") ⇒ aiogram يرمي TokenValidationError. حارس الفراغ
# أعلاه لا يلتقطه، فيظلّ crash-loop مع restart:unless-stopped. نلتقطه هنا ونخرج
# نظيفاً (exit 0، البوت معطّل) — مطابقةً لسلوك التوكن الفارغ، لا انهيار متكرّر.
try:
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN_V2),
    )
except TokenValidationError:
    logger.warning(
        "TELEGRAM_BOT_TOKEN غير صالح (placeholder/تنسيق خاطئ) — "
        "البوت معطّل (خروج نظيف، لا crash-loop)"
    )
    import sys as _sys

    _sys.exit(0)


# S13: الأحرف المحجوزة في MarkdownV2 (core.telegram.org/bots/api#markdownv2-style)،
# مطابقة لحلقة _md2 (يحرس التطابقَ اختبارُ الذهاب والإياب في جدول التهريب).
_MD2_RESERVED = "\\_*[]()~`>#+-=|{}.!"
_MD2_UNESCAPE_RE = re.compile(r"\\([" + re.escape(_MD2_RESERVED) + r"])")


def _md2(text: str) -> str:
    """Escape القيم الديناميكيّة لـMarkdownV2 (منع خطأ 400 من رموز خاصّة).

    يُطبَّق على كلّ نصّ ديناميكيّ: ردود النموذج، مدخلات المستخدم، قيم DB،
    نصوص الاستثناءات — فلا يُفسَّر `[x](url)` رابطاً ولا `*` تنسيقاً (S13).
    لا يُطبَّق على القوالب الثابتة (مُهيّأة يدويّاً بتنسيقها المقصود).
    صالح داخل `code` أيضاً (تيليجرام يقبل تهريب أيّ حرف 1..126).
    """
    if text is None:
        return ""
    out = str(text)
    # الشرطة المائلة أوّلاً ومرّة واحدة (وإلّا تُعيد تهريب ما أضافته اللاحقة).
    # الحرفيّة هنا لا _MD2_RESERVED: test_roadmap_phase23 يُنفّذ الدالّة معزولةً.
    for ch in "\\_*[]()~`>#+-=|{}.!":
        out = out.replace(ch, "\\" + ch)
    return out


def _md2_to_plain(text: str) -> str:
    """عكس `_md2`: نصّ عاديّ لمسار الرجوع (لا تبقى شرطات مائلة ظاهرة)."""
    return _MD2_UNESCAPE_RE.sub(r"\1", text)


class MarkdownV2PlainFallback(BaseRequestMiddleware):
    """S13: إن رفض تيليجرام التنسيق (can't parse entities) أعِد الإرسال نصّاً عاديّاً مرّة واحدة.

    شبكة أمان لا بديل عن `_md2`: قالب ثابت مكسور لا يُسقط الردّ بصمت.
    الإعادة بـparse_mode=None لا يمكن أن تفشل بخطأ تحليل ⇒ لا حلقة.
    """

    async def __call__(self, make_request, bot, method):
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as exc:
            if (
                not isinstance(method, (SendMessage, EditMessageText))
                or not method.text
                or method.parse_mode is None
                or "can't parse entities" not in str(exc.message).lower()
            ):
                raise
            logger.warning("MarkdownV2 رُفض (%s) — إعادة الإرسال نصّاً عاديّاً", exc.message)
            plain = method.model_copy(
                update={"text": _md2_to_plain(method.text), "parse_mode": None}
            )
            return await make_request(bot, plain)


bot.session.middleware(MarkdownV2PlainFallback())


# ── TTS Voice Helper (Yemeni Arabic) ────────────────────────────
TTS_URL = os.getenv("TTS_URL", "http://sahool-tts-service:8000")


async def send_voice_alert(
    chat_id: int, text: str, voice: str = "yemeni_male", *, user_id: int
) -> bool:
    """Send MP3 voice and require a matching Telegram provider receipt.

    True means provider acceptance, not recipient listening or exactly-once
    delivery. WAV needs explicit conversion; never label Piper WAV as MP3.
    The caller binds chat_id to the authenticated user supplied as user_id.
    """
    if not (
        type(chat_id) is int
        and chat_id != 0
        and type(user_id) is int
        and user_id > 0
        and isinstance(text, str)
        and text.strip()
        and len(text) <= 1000
    ):
        return False
    try:
        # Preserve the authenticated sender's tenant policy. Shared service
        # credentials cannot authorize an external TTS provider for that tenant.
        token = await get_user_token(user_id)
        if not token:
            return False
        import httpx
        from aiogram.types import BufferedInputFile

        # Keep this credential-bearing internal request off environment proxies.
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            async with client.stream(
                "POST",
                f"{TTS_URL}/v1/tts/synthesize",
                json={"text": text, "voice": voice},
                headers={"Authorization": f"Bearer {token}"},
            ) as resp:
                if resp.status_code != 200:
                    logger.warning("TTS synthesis rejected (%s)", resp.status_code)
                    return False
                if (
                    resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    != "audio/mpeg"
                ):
                    return False
                if int(resp.headers.get("content-length", "0")) > 10 * 1024 * 1024:
                    return False
                audio_parts = bytearray()
                async for chunk in resp.aiter_bytes():
                    if len(audio_parts) + len(chunk) > 10 * 1024 * 1024:
                        return False
                    audio_parts.extend(chunk)
                if not audio_parts:
                    return False
                audio = bytes(audio_parts)
        audio_file = BufferedInputFile(audio, filename="sahool_voice.mp3")
        receipt = await bot.send_voice(
            chat_id=chat_id, voice=audio_file, caption=text, parse_mode=None
        )
        message_id = getattr(receipt, "message_id", None)
        chat = getattr(receipt, "chat", None)
        voice_receipt = getattr(receipt, "voice", None)
        file_id = getattr(voice_receipt, "file_id", None)
        return bool(
            type(message_id) is int
            and message_id > 0
            and type(getattr(chat, "id", None)) is int
            and chat.id == chat_id
            and isinstance(file_id, str)
            and file_id.strip()
        )
    except Exception as exc:
        # Provider errors may contain credentials or private recommendation text.
        logger.warning("TTS voice provider acceptance failed (%s)", type(exc).__name__)
        return False


# FIXED: use RedisStorage in production for persistence across restarts
try:
    import redis.asyncio as _aioredis

    _redis_fsm = _aioredis.from_url(REDIS_URL)
    storage = _RedisStorage(redis=_redis_fsm)
except Exception:
    storage = MemoryStorage()  # fallback
dp = Dispatcher(storage=storage)
router = Router()
dp.include_router(router)
dp.message.middleware(RedisThrottlingMiddleware())

# ── جاهزيّة قادرة على الإدراك (container-audit V21 §2.3) ────────────
# healthcheck البوت كان يفحص /proc/1/cmdline فقط (وجود العمليّة لا جاهزيّتها).
# الآن يكتب البوت نبضة جاهزيّة يقرأ الـhealthcheck حداثتها + راية قبول التوكن.
from bot_readiness import ReadinessState  # noqa: E402 — يعتمد PYTHONPATH=/app

_readiness = ReadinessState()
# فاصل كتابة النبضة (ثوانٍ). أقصر بكثير من max-age في الـhealthcheck (90s) لتحمّل
# فوات نبضة أو نبضتين دون فشل كاذب.
HEARTBEAT_INTERVAL = float(os.getenv("TELEGRAM_HEARTBEAT_INTERVAL", "20"))
# كلّ كم نبضة نُعيد التحقّق من التوكن عبر getMe (لا نُغرق Telegram API؛ الـhealthcheck
# نفسه لا يلمس Telegram إطلاقاً). 15 نبضة × 20s ≈ إعادة تحقّق كلّ ~5 دقائق.
_GETME_REVERIFY_EVERY = 15


async def _check_redis_reachable() -> bool | None:
    """محاولة ping خفيفة لـRedis (إشارة إعلاميّة فقط — لا تُبوِّب الجاهزيّة).

    يعيد None إن لم يكن هناك عميل Redis (بديل MemoryStorage) — لا نزيّف إشارة.
    """
    client = globals().get("_redis_fsm")
    if client is None:
        return None
    try:
        await client.ping()
        return True
    except Exception:
        return False


async def _heartbeat_loop() -> None:
    """يكتب نبضة الجاهزيّة دوريّاً من داخل حلقة الحدث نفسها (تُثبِت حياة الحلقة)."""
    beats = 0
    while True:
        try:
            beats += 1
            # إعادة تحقّق دوريّة منخفضة التردّد من صلاحيّة التوكن (كشف إبطال/انتهاء).
            if beats % _GETME_REVERIFY_EVERY == 0:
                try:
                    me = await bot.get_me()
                    _readiness.mark_ready(getattr(me, "username", None))
                except Exception as e:  # noqa: BLE001 — فشل getMe يُعلَّم فشلاً في النبضة
                    _readiness.mark_error(f"getMe re-verify failed: {e}")
            else:
                _readiness.mark_beat()
            _readiness.set_redis(await _check_redis_reachable() or False)
        except Exception as e:  # noqa: BLE001 — لا نُسقِط حلقة النبضة
            logger.warning("heartbeat loop iteration failed: %s", e)
        _readiness.write()
        await asyncio.sleep(HEARTBEAT_INTERVAL)


async def _on_startup() -> None:
    """يتحقّق من التوكن فعليّاً عبر getMe ثمّ يبدأ حلقة النبضة."""
    try:
        me = await bot.get_me()
        _readiness.mark_ready(getattr(me, "username", None))
        logger.info("[SAHOOL Bot] getMe ok — @%s (token accepted)", getattr(me, "username", "?"))
    except Exception as e:  # noqa: BLE001 — نُسجّل الفشل في النبضة (getMe لم ينجح)
        _readiness.mark_error(f"getMe at startup failed: {e}")
        logger.error("[SAHOOL Bot] getMe at startup failed: %s", e)
    _readiness.write()
    asyncio.create_task(_heartbeat_loop())


# ─── FSM States ────────────────────────────────────────────
class RegistrationStates(StatesGroup):
    waiting_phone = State()
    waiting_field_id = State()
    waiting_crop = State()


class PestDiagnosisStates(StatesGroup):
    waiting_photo = State()
    waiting_crop_confirm = State()


class ContractStates(StatesGroup):
    waiting_crop = State()
    waiting_yield = State()
    waiting_harvest_date = State()
    waiting_min_price = State()
    confirm = State()


class LinkStates(StatesGroup):
    """ربط حساب تيليجرام بحساب SAHOOL (إصلاح B5 — مصادقة فعليّة)."""

    waiting_email = State()
    waiting_password = State()


# ─── User Data Cache (production: Redis/DB) ──────────────────
user_cache: dict = {}


async def get_user_token(user_id: int) -> str | None:
    """يُرجع توكن المستخدم المُصادَق فعليّاً (لا يصكّ توكناً اعتباطيّاً).

    إصلاح ثغرة B5 الأمنيّة الخطيرة:
    سابقاً كان البوت يصكّ JWT بهوية اعتباطيّة (telegram-{id}, tenant=default)
    موقّعاً بالسرّ المشترك — أيّ مستخدم تيليجرام يحصل على توكن منصّة بلا
    تسجيل/كلمة مرور، واختراق حاوية البوت = تزوير توكن أيّ مستخدم/مستأجر.

    الآن: البوت لا يحمل سرّ التوقيع ولا يصكّ توكنات. يجب أن يربط المستخدم
    حسابه عبر /link (يصادق ضدّ auth/login ويُخزَّن التوكن الصادر). من لم
    يربط حسابه → لا توكن → الخدمات ترفض طلبه (سلوك آمن).
    """
    cache = user_cache.get(user_id, {})
    token = cache.get("token")
    if not token:
        # لا توكن مربوط — صدق: لا نصكّ بديلاً مزوّراً
        return None
    return token


async def link_account(user_id: int, email: str, password: str) -> bool:
    """يصادق المستخدم ضدّ خدمة auth ويخزّن التوكن الصادر منها فقط.

    البوت لا يملك سرّ التوقيع — يحصل على توكن شرعيّ من auth/login.
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{AUTH_URL}/v1/auth/login",
                json={"email": email, "password": password},
            )
            resp.raise_for_status()
            data = resp.json()
            tok = data.get("access_token") or data.get("token")
            if not tok:
                return False
            user_cache.setdefault(user_id, {})["token"] = tok
            # tenant_id يأتي من التوكن الشرعي، لا افتراضيّاً
            return True
    except Exception as e:
        logger.warning("فشل ربط حساب تيليجرام %s: %s", user_id, e)
        return False


# F3: every supervisor answer is shown with the line that says where its text came from.
# A reply without that line (an older supervisor) is shown as of undeclared origin.
_ORIGIN_UNSTATED_AR = (
    "المصدر: مصدر النصّ غير مُعلَن. الثقة غير مُعايَرة، وتلزم مراجعة مهندس زراعيّ مختصّ قبل الاعتماد."
)
_ANSWER_MAX_CHARS = 3950


def _supervisor_answer(result: dict, fallback: str) -> str:
    """MarkdownV2-escaped ``response_ar`` followed by its provenance line.

    The body is cut before escaping (so no ``\\x`` pair is split) and the provenance line
    is never the part that is cut. ``fallback`` is the bot's own notice when the supervisor
    returned no text; it is not advice and carries no line.
    """
    body = result.get("response_ar") if isinstance(result, dict) else None
    if not isinstance(body, str) or not body.strip():
        return _md2(fallback)
    note = result.get("provenance_note_ar")
    if not isinstance(note, str) or not note.strip():
        note = _ORIGIN_UNSTATED_AR
    note = note.strip()[:600]
    room = _ANSWER_MAX_CHARS - len(note)
    if len(body) > room:
        body = body[:room] + "..."
    return _md2(f"{body}\n\nℹ️ {note}")


async def call_supervisor(
    user_id: int,
    query: str,
    field_id: str | None = None,
    context: dict | None = None,
    objectives: list | None = None,
) -> dict:
    """Call SAHOOL Supervisor Agent."""
    token = await get_user_token(user_id)
    if not token:
        # المستخدم لم يربط حسابه — لا نرسل Bearer None (يكسر الطلب)
        return {"error": "unlinked", "message_ar": "يجب ربط حسابك أوّلاً. أرسل: /link"}
    headers = {"Authorization": f"Bearer {token}"}

    payload = {
        "query": query,
        "user_id": f"telegram-{user_id}",
        "tenant_id": user_cache.get(user_id, {}).get("tenant_id", "default"),
        "context": context or {},
    }
    if field_id:
        payload["field_id"] = field_id
    if objectives:
        payload["preferred_objectives"] = objectives

    async with httpx.AsyncClient(timeout=30.0) as client:
        if "حسّن" in query or "optimize" in query.lower() or "أفضل" in query:
            endpoint = f"{SUPERVISOR_URL}/v1/agent/optimize"
        else:
            endpoint = f"{SUPERVISOR_URL}/v1/agent/query"

        resp = await client.post(endpoint, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()


# ─── Command Handlers ──────────────────────────────────────


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    """Welcome and registration flow."""
    await state.clear()

    welcome_text = """
🌾 *مرحباً بك في SAHOOL\\!* 🌾

أنا مساعدك الزراعي الذكي\\.
أستطيع مساعدتك في\\:
• 📊 مراقبة صحة الحقل \\(NDVI\\)
• 🌤️ التنبؤات الجوية
• 🐛 تشخيص الآفات والأمراض
• 💰 أسعار السوق والعقود الآجلة
• 💡 استشارات زراعية ذكية

*للبدء\\:* شاركني معلومات حقلك
    """.strip()

    # Registration keyboard
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 مشاركة رقم الهاتف", request_contact=True)],
            [KeyboardButton(text="❌ لاحقاً")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )

    await message.answer(welcome_text, reply_markup=kb)
    await state.set_state(RegistrationStates.waiting_phone)


# ─── ربط الحساب (/link) — إصلاح B5: مصادقة فعليّة بدل صكّ توكنات ───
_DM_ONLY_TEXT = "🔒 ربط الحساب يتمّ في محادثة خاصّة فقط\\. راسل البوت مباشرةً وأرسل /link هناك\\."


async def _refuse_credentials_outside_private(message: Message) -> bool:
    """S13: لا يُطلب بريد/كلمة مرور إلّا في محادثة خاصّة (المجموعة يقرؤها الجميع).

    يُرجع True إن رُفض الطلب. يحذف رسالة المستخدم best-effort (إن ملك البوت الصلاحيّة)
    ولا يردّد محتواها أبداً.
    """
    if message.chat.type == ChatType.PRIVATE:
        return False
    try:
        await message.delete()
    except Exception as e:  # noqa: BLE001 — best-effort: البوت قد لا يملك صلاحيّة الحذف
        logger.info("تعذّر حذف رسالة ربط في محادثة غير خاصّة: %s", type(e).__name__)
    await message.answer(_DM_ONLY_TEXT)
    return True


@router.message(Command("link"))
async def cmd_link(message: Message, state: FSMContext):
    """يبدأ ربط حساب تيليجرام بحساب SAHOOL عبر auth/login."""
    await state.clear()
    if await _refuse_credentials_outside_private(message):
        return
    await message.answer("🔐 لربط حسابك، أرسل بريدك الإلكتروني المسجّل في SAHOOL:")
    await state.set_state(LinkStates.waiting_email)


@router.message(LinkStates.waiting_email, F.text)
async def link_email(message: Message, state: FSMContext):
    if await _refuse_credentials_outside_private(message):
        await state.clear()
        return
    await state.update_data(email=message.text.strip())
    await message.answer("🔑 الآن أرسل كلمة المرور:")
    await state.set_state(LinkStates.waiting_password)


@router.message(LinkStates.waiting_password, F.text)
async def link_password(message: Message, state: FSMContext):
    if await _refuse_credentials_outside_private(message):
        await state.clear()
        return
    data = await state.get_data()
    email = data.get("email", "")
    password = message.text.strip()
    # احذف رسالة كلمة المرور فوراً (لا تبقَ في سجلّ المحادثة)
    try:
        await message.delete()
    except Exception as e:  # noqa: BLE001 — خصوصيّة: فشل الحذف يُسجَّل (كلمة المرور تبقى بالسجلّ)
        logger.warning("تعذّر حذف رسالة كلمة المرور من المحادثة: %s", e, exc_info=True)
    ok = await link_account(message.from_user.id, email, password)
    await state.clear()
    if ok:
        await message.answer("✅ تمّ ربط حسابك بنجاح\\. يمكنك الآن استخدام كلّ الميزات\\.")
    else:
        await message.answer("❌ فشل الربط — تحقّق من البريد وكلمة المرور وأعِد /link")


@router.message(RegistrationStates.waiting_phone, F.contact)
async def process_phone(message: Message, state: FSMContext):
    """Save phone and ask for field ID."""
    phone = message.contact.phone_number
    user_cache[message.from_user.id] = {
        "phone": phone,
        "telegram_id": message.from_user.id,
        "username": message.from_user.username,
        "registered_at": datetime.now(UTC).isoformat(),
    }

    await message.answer(
        f"✅ تم حفظ الرقم: `{_md2(phone)}`\n\n"
        "الآن أرسل *معرف الحقل* \\(Field ID\\) من تطبيق SAHOOL\\:\n"
        "أو اكتب *جديد* لإنشاء حقل جديد\\.",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="🆕 حقل جديد")]],
            resize_keyboard=True,
            one_time_keyboard=True,
        ),
    )
    await state.set_state(RegistrationStates.waiting_field_id)


@router.message(RegistrationStates.waiting_field_id)
async def process_field_id(message: Message, state: FSMContext):
    """Save field ID and complete registration."""
    field_id = message.text.strip()
    user_id = message.from_user.id

    if field_id == "🆕 حقل جديد":
        field_id = f"telegram-{user_id}-field-001"

    user_cache[user_id]["field_id"] = field_id

    # Ask for crop
    crops_kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🌾 قمح"), KeyboardButton(text="🌽 ذرة")],
            [KeyboardButton(text="🌾 شعير"), KeyboardButton(text="🌾 ذرة بيضاء")],
            [KeyboardButton(text="🍅 طماطم"), KeyboardButton(text="🥔 بطاطس")],
            [KeyboardButton(text="☕ قهوة"), KeyboardButton(text="🌿 قات")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )

    await message.answer("🌱 *ما هو المحصول الرئيسي في حقلك؟*", reply_markup=crops_kb)
    await state.set_state(RegistrationStates.waiting_crop)


@router.message(RegistrationStates.waiting_crop)
async def process_crop(message: Message, state: FSMContext):
    """Complete registration."""
    crop_map = {
        "🌾 قمح": "wheat",
        "🌽 ذرة": "maize",
        "🌾 شعير": "barley",
        "🌾 ذرة بيضاء": "millet",
        "🍅 طماطم": "tomato",
        "🥔 بطاطس": "potato",
        "☕ قهوة": "coffee",
        "🌿 قات": "qat",
    }

    crop = crop_map.get(message.text.strip(), "wheat")
    user_id = message.from_user.id
    user_cache[user_id]["crop"] = crop

    await state.clear()

    main_kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📊 صحة الحقل"), KeyboardButton(text="🌤️ الطقس")],
            [KeyboardButton(text="🐛 تشخيص آفة"), KeyboardButton(text="💰 السوق")],
            [KeyboardButton(text="💡 استشارة"), KeyboardButton(text="⚙️ تحسين")],
            [KeyboardButton(text="📋 المساعدة")],
        ],
        resize_keyboard=True,
    )

    await message.answer(
        f"🎉 *تم التسجيل بنجاح\\!*\n\n"
        f"• الحقل: `{_md2(user_cache[user_id].get('field_id', 'غير محدد'))}`\n"
        f"• المحصول: {_md2(message.text.strip())}\n\n"
        f"استخدم القائمة أدناه أو اكتب سؤالك مباشرة\\.",
        reply_markup=main_kb,
    )


@router.message(F.text == "📊 صحة الحقل")
@router.message(Command("ndvi"))
async def cmd_ndvi(message: Message):
    """Request NDVI report."""
    user_id = message.from_user.id
    field_id = user_cache.get(user_id, {}).get("field_id")

    if not field_id:
        await message.answer("⚠️ لم تقم بربط حقل بعد\\. استخدم /start للتسجيل\\.")
        return

    wait_msg = await message.answer("⏳ جاري تحليل صور القمر الصناعي\\.\\.\\.")

    try:
        result = await call_supervisor(
            user_id,
            "ما هو NDVI لحقلي اليوم؟",
            field_id=field_id,
            context={"date": datetime.now(UTC).strftime("%Y-%m-%d")},
        )

        response = _supervisor_answer(result, "لم أتمكن من الحصول على البيانات.")

        # Add structured data if available
        if result.get("structured_data"):
            sd = result["structured_data"]
            if "ndvi_mean" in sd:
                response += f"\n\n📈 *NDVI المتوسط\\:* `{sd['ndvi_mean']:.3f}`"
            if "health_status" in sd:
                response += f"\n\n🩺 *الحالة\\:* {_md2(sd['health_status'])}"

        await wait_msg.edit_text(response)

    except Exception as e:
        await wait_msg.edit_text(f"❌ خطأ في جلب البيانات\\: {_md2(str(e)[:100])}")


@router.message(F.text == "🌤️ الطقس")
@router.message(Command("weather"))
async def cmd_weather(message: Message):
    """Get weather forecast."""
    user_id = message.from_user.id

    wait_msg = await message.answer("⏳ جاري جلب التنبؤ الجوي\\.\\.\\.")

    try:
        result = await call_supervisor(user_id, "ما هو طقس الأيام القادمة؟", context={"days": 7})

        response = _supervisor_answer(result, "لم أتمكن من الحصول على البيانات.")
        await wait_msg.edit_text(response)

    except Exception as e:
        await wait_msg.edit_text(f"❌ خطأ\\: {_md2(str(e)[:100])}")


@router.message(F.text == "🐛 تشخيص آفة")
@router.message(Command("pest"))
async def cmd_pest_start(message: Message, state: FSMContext):
    """Start pest diagnosis flow."""
    await message.answer(
        "📸 *أرسل صورة واضحة للآفة أو المرض*\n"
        "يفضل أن تكون الصورة\\:\n"
        "• في إضاءة جيدة\n"
        "• بتركيز واضح\n"
        "• تظهر الأوراق المتأثرة بوضوح"
    )
    await state.set_state(PestDiagnosisStates.waiting_photo)


#: الصورة لا تُرسَل إلى أيّ نموذج: لا نقول «تحليل بالذكاء الاصطناعي» (MarkdownV2 مُهرَّب).
PEST_PHOTO_NOT_ANALYSED_MD2 = _md2(
    "📷 استُلمت الصورة. لا تُحلَّل الصورة آليّاً في هذه المحادثة؛ جاري إعداد إرشاد عامّ بحسب المحصول..."
)
PEST_PHOTO_DISCLAIMER_MD2 = _md2(
    "⚠️ هذا إرشاد عامّ لم يُبنَ على تحليل الصورة. للتشخيص صِف الأعراض أو اعرض الصورة "
    "على المهندس الزراعيّ/المشرف قبل أيّ معاملة."
)


@router.message(PestDiagnosisStates.waiting_photo, F.photo)
async def process_pest_photo(message: Message, state: FSMContext):
    """Pest photo: the image is NOT analysed here — say so, and give symptom-based guidance.

    The bot only keeps the Telegram file id; the bytes never reach a model (the edge detector is
    service-token gated). The message used to say "analysing the image with AI"."""
    user_id = message.from_user.id
    field_id = user_cache.get(user_id, {}).get("field_id", "unknown")
    crop = user_cache.get(user_id, {}).get("crop", "wheat")

    # H-02 FIX: Check file size before download (max 10MB)
    photo = message.photo[-1]  # Highest resolution
    MAX_PHOTO_BYTES = 10 * 1024 * 1024  # 10MB
    if photo.file_size and photo.file_size > MAX_PHOTO_BYTES:
        await message.answer(_md2("⚠️ الصورة كبيرة جداً (الحد الأقصى 10MB). أرسل صورة أصغر."))
        await state.clear()
        return
    await bot.get_file(photo.file_id)

    wait_msg = await message.answer(PEST_PHOTO_NOT_ANALYSED_MD2)

    try:
        # The photo is not sent to any model: the supervisor answers from the crop/field context.
        result = await call_supervisor(
            user_id,
            f"صورة آفة على محصول {crop}",
            field_id=field_id,
            context={"crop": crop, "image_file_id": photo.file_id},
        )

        response = _supervisor_answer(result, "لم أتمكن من إعداد الإرشاد.")

        await wait_msg.edit_text(f"{PEST_PHOTO_DISCLAIMER_MD2}\n\n{response}")

        # Only a structured recommendation can enter the existing work-order
        # workflow. Free text containing "treatment" is not an authorization.
        recommendation = result.get("recommendation")
        await state.update_data(pest_task=None)
        if (
            isinstance(recommendation, dict)
            and (recommendation.get("id") or recommendation.get("recommendation_id"))
            and field_id != "unknown"
        ):
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="إنشاء أمر عمل مخطط للمراجعة", callback_data="create_pest_task"
                        )
                    ]
                ]
            )
            prompt = await message.answer(
                "هل تريد تحويل التوصية إلى أمر عمل مخطط؟", reply_markup=kb, parse_mode=None
            )
            await state.update_data(
                pest_task={
                    "field_id": field_id,
                    "recommendation": recommendation,
                    "message_id": prompt.message_id,
                }
            )

    except Exception as e:
        await wait_msg.edit_text(f"❌ خطأ في التحليل\\: {_md2(str(e)[:100])}")

    await state.set_state(None)


@router.message(F.text == "💰 السوق")
@router.message(Command("market"))
async def cmd_market(message: Message):
    """Get market prices."""
    user_id = message.from_user.id
    crop = user_cache.get(user_id, {}).get("crop", "wheat")

    wait_msg = await message.answer("⏳ جاري جلب أسعار السوق\\.\\.\\.")

    try:
        result = await call_supervisor(
            user_id, f"كم سعر {crop} في السوق؟", context={"crop": crop, "market": "sanaa"}
        )

        response = _supervisor_answer(result, "لم أتمكن من الحصول على الأسعار.")

        # Add price trend button
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                # R3 BOT-C01: no "create_contract" button — nothing handles it in this bot.
                [InlineKeyboardButton(text="📈 اتجاه 30 يوم", callback_data=f"trend_{crop}")],
            ]
        )

        await wait_msg.edit_text(response, reply_markup=kb)

    except Exception as e:
        await wait_msg.edit_text(f"❌ خطأ\\: {_md2(str(e)[:100])}")


@router.message(F.text == "💡 استشارة")
@router.message(Command("advice"))
async def cmd_advice(message: Message):
    """General agricultural advice."""
    await message.answer(
        "💡 *اسألني أي سؤال زراعي*\n"
        "أمثلة\\:\n"
        "• متى أفضل وقت لزراعة القمح؟\n"
        "• كيف أتعامل مع ذبول الطماطم؟\n"
        "• ما هو التسميد المناسب للمرحلة الحالية؟\n\n"
        "اكتب سؤالك مباشرة\\!"
    )


@router.message(F.text == "⚙️ تحسين")
@router.message(Command("optimize"))
async def cmd_optimize(message: Message):
    """Farm optimization."""
    user_id = message.from_user.id
    field_id = user_cache.get(user_id, {}).get("field_id")
    crop = user_cache.get(user_id, {}).get("crop", "wheat")

    if not field_id:
        await message.answer("⚠️ لم تقم بربط حقل بعد\\. استخدم /start للتسجيل\\.")
        return

    wait_msg = await message.answer(
        _md2("🧠 جاري تحليل البيانات وإيجاد أفضل خطة... قد يستغرق 10-30 ثانية.")
    )

    try:
        result = await call_supervisor(
            user_id,
            "حسّن مزرعتي",
            field_id=field_id,
            context={"crop": crop},
            objectives=["balanced"],
        )

        response = result.get("trade_off_explanation") or result.get("response_ar") or "تم التحليل!"

        # Add optimization options
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📈 أقصى إنتاجية", callback_data="opt_max_yield")],
                [InlineKeyboardButton(text="💰 أقصى ربح", callback_data="opt_max_profit")],
                [InlineKeyboardButton(text="💧 توفير مياه", callback_data="opt_min_water")],
            ]
        )

        # اقطع قبل التهريب (S13) كي لا يُبتر تسلسل \\x فيرفضه تيليجرام
        await wait_msg.edit_text(_md2(str(response)[:4000]), reply_markup=kb)

    except Exception as e:
        await wait_msg.edit_text(f"❌ خطأ في التحليل\\: {_md2(str(e)[:100])}")


@router.message(F.text == "📋 المساعدة")
@router.message(Command("help"))
async def cmd_help(message: Message):
    """Show help — only commands this router registers (R3 BOT-C02; test_telegram_command_contract)."""
    help_text = """
📚 *قائمة الأوامر*\\:

*/start* \\- التسجيل وربط الحقل
*/link* \\- ربط حسابك في المنصّة
*/ndvi* \\- تقرير صحة الحقل
*/weather* \\- التنبؤ الجوي
*/pest* \\- تشخيص آفة \\(أرسل صورة\\)
*/market* \\- أسعار السوق
*/advice* \\- استشارة ذكية
*/optimize* \\- تحسين المزرعة
*/settings* \\- الإعدادات
*/help* \\- هذه القائمة

*أو اكتب سؤالك مباشرة\\!* 💬
    """.strip()
    await message.answer(help_text)


@router.message(Command("settings"))
async def cmd_settings(message: Message):
    """User settings — R3 BOT-C01: the language/notification buttons had no handler, so a tap
    did nothing. Until preferences are stored somewhere, say so instead of offering them."""
    await message.answer(
        "⚙️ *الإعدادات*\nتغيير اللغة والإشعارات غير متاح عبر البوت حالياً\\. البوت يعمل بالعربية\\."
    )


# ─── Callback Handlers ─────────────────────────────────────


#: رسالةُ 403 من POST /api/v1/work-orders/from-recommendation (صلاحية ACTIVITY_PLAN).
WORK_ORDER_FORBIDDEN_AR = (
    "إنشاء أمر عمل يتطلّب صلاحية مالك المزرعة أو مديرها أو مهندس زراعيّ. "
    "اطلب من مدير المزرعة إنشاءه من هذه التوصية. لم يُنشأ أمر عمل."
)
#: 422 CHEMICAL_LINEAGE_REQUIRED أو inferred=false: ليس عطلاً عابراً فلا يُطلَب إعادة المحاولة.
WORK_ORDER_NOT_ACTIONABLE_AR = (
    "لم يُنشأ أمر عمل: التوصية لا تحدّد عملاً ميدانيّاً قابلاً للتخطيط، والرشّ والتسميد يتطلّبان "
    "توصيةً محفوظة وتشخيصاً مُراجَعاً من المهندس الزراعيّ."
)


@router.callback_query(F.data == "create_pest_task")
async def cb_create_pest_task(callback: CallbackQuery, state: FSMContext):
    """Create a planned work order through the existing authenticated endpoint."""
    token = await get_user_token(callback.from_user.id)
    if not token:
        await callback.answer("اربط حسابك أولاً باستخدام /link؛ لم يُنشأ أمر عمل.", show_alert=True)
        return
    context = (await state.get_data()).get("pest_task")
    if not context or context.get("message_id") != callback.message.message_id:
        await callback.answer(
            "انتهت صلاحية الطلب؛ أعد عرض التوصية. لم يُنشأ أمر عمل.", show_alert=True
        )
        return
    key = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"sahool:telegram:{callback.from_user.id}:{callback.message.chat.id}:{callback.message.message_id}",
        )
    )
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{PLATFORM_URL.rstrip('/')}/api/v1/work-orders/from-recommendation",
                headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key},
                json={"field_id": context["field_id"], "recommendation": context["recommendation"]},
            )
            if response.status_code == 403:
                # رفضُ صلاحيةٍ لا عطلٌ عابر: «أعد المحاولة» يُضلّل. إنشاءُ أمر العمل يتطلّب
                # ACTIVITY_PLAN (مدير/مهندس زراعيّ) على المنصّة — لا نمنحها هنا.
                await callback.answer(WORK_ORDER_FORBIDDEN_AR, show_alert=True)
                return
            if response.status_code == 422:
                await callback.answer(WORK_ORDER_NOT_ACTIONABLE_AR, show_alert=True)
                return
            response.raise_for_status()
            receipt = response.json()
            if receipt.get("inferred") is False:
                await callback.answer(WORK_ORDER_NOT_ACTIONABLE_AR, show_alert=True)
                return
        if receipt.get("persisted") is not True or not receipt.get("work_order_id"):
            raise ValueError("work_order_not_persisted")
    except Exception as exc:
        logger.warning("Telegram work-order request failed: %s", type(exc).__name__)
        await callback.answer(
            "تعذر تأكيد إنشاء أمر العمل. أعد المحاولة للتحقق بنفس الطلب.", show_alert=True
        )
        return
    await callback.message.edit_text(
        f"تم إنشاء أمر العمل المخطط: {receipt['work_order_id']}. يخضع للمراجعة قبل التنفيذ.",
        reply_markup=None,
        parse_mode=None,
    )
    await callback.answer("حُفظ أمر العمل المخطط.", show_alert=True)


@router.callback_query(F.data.startswith("trend_"))
async def cb_price_trend(callback: CallbackQuery):
    """Show price trend."""
    crop = callback.data.replace("trend_", "")
    user_id = callback.from_user.id

    await callback.answer("جاري التحميل...")

    try:
        result = await call_supervisor(
            user_id, f"اتجاه سعر {crop}", context={"crop": crop, "market": "sanaa"}
        )

        response = _supervisor_answer(result, "لم أتمكن من جلب الاتجاه.")
        await callback.message.answer(response)

    except Exception as e:
        await callback.message.answer(f"❌ خطأ\\: {_md2(str(e)[:100])}")


@router.callback_query(F.data.startswith("opt_"))
async def cb_optimize_objective(callback: CallbackQuery):
    """Re-run optimization with different objective."""
    obj_map = {
        "opt_max_yield": ["max_yield"],
        "opt_max_profit": ["max_profit"],
        "opt_min_water": ["min_water"],
    }
    objectives = obj_map.get(callback.data, ["balanced"])
    user_id = callback.from_user.id
    field_id = user_cache.get(user_id, {}).get("field_id")
    crop = user_cache.get(user_id, {}).get("crop", "wheat")

    if not field_id:
        await callback.answer("اربط حقلاً أولاً!", show_alert=True)
        return

    await callback.answer("جاري إعادة التحليل...")

    try:
        result = await call_supervisor(
            user_id, "حسّن مزرعتي", field_id=field_id, context={"crop": crop}, objectives=objectives
        )

        response = result.get("trade_off_explanation") or result.get("response_ar") or "تم التحليل!"
        await callback.message.answer(_md2(str(response)[:4000]))

    except Exception as e:
        await callback.message.answer(f"❌ خطأ\\: {_md2(str(e)[:100])}")


@router.callback_query(F.data == "dismiss")
async def cb_dismiss(callback: CallbackQuery):
    """Dismiss action."""
    await callback.message.delete()
    await callback.answer("تم.")


# ─── Natural Language Handler ──────────────────────────────


# ── /voice command — test TTS ──────────────────────────────────
@router.message(Command("voice"))
async def cmd_voice(message: Message):
    """Send a sample voice message in Yemeni Arabic."""
    text = "مرحباً بك في منصة سهول الزراعية الذكية. هذه رسالة صوتية تجريبية بصوت يمني أصيل."
    sent = await send_voice_alert(
        message.chat.id, text, voice="yemeni_male", user_id=message.from_user.id
    )
    if not sent:
        await message.answer("تعذر إنتاج الصوت في الوقت الحالي\\. سيتم الإرسال نصياً بدلاً من ذلك\\.")


@router.message(F.text)
async def handle_natural_language(message: Message):
    """Handle any text message as natural language query."""
    user_id = message.from_user.id
    field_id = user_cache.get(user_id, {}).get("field_id")
    crop = user_cache.get(user_id, {}).get("crop", "wheat")

    # Quick responses for common queries
    quick_responses = {
        "مرحبا": "👋 مرحباً\\! كيف يمكنني مساعدتك اليوم؟",
        "hello": "👋 Hello\\! How can I help you today?",
        "شكرا": "🙏 على الرحب والسعة\\!",
        "thanks": "🙏 You're welcome\\!",
        "bye": "👋 مع السلامة\\!",
        "مع السلامة": "👋 في أمان الله\\!",
    }

    if message.text.strip().lower() in quick_responses:
        await message.answer(quick_responses[message.text.strip().lower()])
        return

    wait_msg = await message.answer("🤔 جاري التفكير\\.\\.\\.")

    try:
        result = await call_supervisor(
            user_id, message.text, field_id=field_id, context={"crop": crop}
        )

        # Cut to Telegram's limit before escaping, keeping the provenance line (F3).
        response = _supervisor_answer(result, "لم أفهم السؤال تماماً. حاول صياغته بطريقة أخرى.")

        await wait_msg.edit_text(response)

    except Exception as e:
        await wait_msg.edit_text(
            f"❌ عذراً، حدث خطأ\\:\n`{_md2(str(e)[:200])}`\n\nحاول مرة أخرى أو استخدم /help"
        )


# ─── Main Entry Point ──────────────────────────────────────


async def main():
    """Start the bot."""
    logger.info("[SAHOOL Bot] Starting at %s", datetime.now(UTC).isoformat())
    logger.info("[SAHOOL Bot] Supervisor: %s", SUPERVISOR_URL)
    logger.info("[SAHOOL Bot] Connected users: %s", len(user_cache))

    # V21 §2.3: تحقّق التوكن (getMe) + بدء نبضة الجاهزيّة قبل الاستطلاع.
    dp.startup.register(_on_startup)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
