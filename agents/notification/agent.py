"""
SAHOOL v9.0 — agents/notification/agent.py (مُصلَح)
══════════════════════════════════════════════════
إصلاحات:
  ✅ aiosmtplib بدلاً من smtplib (كان يحظر event loop)
  ✅ asyncio.to_thread() كـ fallback لـ smtplib
  ✅ WebSocket manager محسّن مع connection cleanup
  ✅ 8 اشتراكات NATS مع durable names

Condition-gated capabilities:
  FCM HTTP v1 uses explicitly provisioned FCM_CREDENTIALS_JSON and the shared
  credential validator. Provider acceptance requires a named message receipt.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape as _escape_html

import asyncpg
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket
from fastapi.responses import Response
from nats.aio.client import Client as NATS
from nats.js import JetStreamContext
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from shared.fcm import fcm_push_active, send_push
from shared.nats_stream_contract import STREAM_NAME
from shared.notification_consumers import SUBSCRIPTIONS, queue_name, validate_queue
from shared.security.access_tokens import access_token_verification_key, verify_access_token
from shared.security.service_tenant_assertion import TenantAssertionError
from shared.security.tenant_assertion_headers import tenant_assertion_headers
from shared.security.trusted_tenant import service_token_ok
from shared.tracing import configure_tracing

logger = logging.getLogger("notification-agent")
logging.basicConfig(
    level=logging.INFO,
    format='{"time":"%(asctime)s","svc":"notification-agent","msg":"%(message)s"}',
)


class _TelegramHTTPLogFilter(logging.Filter):
    """Redact Telegram URL credentials in HTTPX's own request log records.

    The filter stores no credentials and leaves unrelated HTTP log messages
    intact. Sanitized records propagate to all handlers, including root INFO
    logging; logger levels and handler configuration are not changed.
    """

    _sahool_telegram_redaction = True
    _url_pattern = re.compile(r"(https?://api\.telegram\.org/bot)[^/\s\"']+(/)", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        safe = self._url_pattern.sub(r"\1[REDACTED]\2", message)
        if safe != message:
            record.msg = safe
            record.args = ()
        # Exception formatting is separate from getMessage(). Do not mutate the
        # caller's exception object, and preserve diagnostics with URLs redacted.
        if record.exc_info:
            detail = logging.Formatter().formatException(record.exc_info)
            safe_detail = self._url_pattern.sub(r"\1[REDACTED]\2", detail)
            if safe_detail != detail:
                record.exc_text = safe_detail
                record.exc_info = None
        if record.exc_text:
            record.exc_text = self._url_pattern.sub(r"\1[REDACTED]\2", record.exc_text)
        return True


def _install_telegram_http_log_redaction() -> None:
    http_logger = logging.getLogger("httpx")
    if not any(getattr(item, "_sahool_telegram_redaction", False) for item in http_logger.filters):
        http_logger.addFilter(_TelegramHTTPLogFilter())


_install_telegram_http_log_redaction()

NATS_URL = os.getenv("NATS_URL", "nats://sahool-nats:4222")
DB_URL = os.getenv("DATABASE_URL", "")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASSWORD", "")
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
# FCM: السرّ يُقرأ وقت التشغيل في fcm_push_active()/send_push (لا ثابت استيراد).
_fcm_dormant_logged = False

# ── WebSocket manager ─────────────────────────────────────────


# ── Async email (FIXED: no blocking smtplib) ──────────────────
async def send_email_async(to: str, subject: str, html: str) -> bool:
    """Non-blocking email using aiosmtplib."""
    if not SMTP_USER or not SMTP_PASS:
        return False
    try:
        import aiosmtplib  # pip install aiosmtplib

        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = to
        msg["Subject"] = subject
        msg.attach(MIMEText(html, "html", "utf-8"))

        await aiosmtplib.send(
            msg,
            hostname=SMTP_HOST,
            port=SMTP_PORT,
            username=SMTP_USER,
            password=SMTP_PASS,
            start_tls=True,
            timeout=15,
        )
        return True
    except ImportError:
        # Fallback: run blocking smtplib in thread pool (not blocking event loop)
        return await asyncio.to_thread(_send_email_blocking, to, subject, html)
    except Exception as e:
        logger.warning(f"Email failed: {e}")
        return False


def _send_email_blocking(to: str, subject: str, html: str) -> bool:
    """Fallback: runs in thread pool via asyncio.to_thread()."""
    import smtplib

    try:
        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = to
        msg["Subject"] = subject
        msg.attach(MIMEText(html, "html", "utf-8"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        return True
    except Exception as e:
        logger.warning(f"Blocking email failed: {e}")
        return False


# ── TTS Voice Notification (Yemeni Arabic) ──────────────────────
async def send_tts_voice(
    text: str, telegram_chat_id: int, voice: str = "yemeni_male", *, caller_token: str = ""
) -> bool:
    """Synthesize and upload voice; True means Telegram accepted a matching receipt.

    Provider acceptance is not proof of recipient listening or exactly-once
    delivery. A timeout after upload leaves an unknown outcome; no retry occurs
    here. Callers must bind the numeric chat to the intended recipient. WAV from
    local-only Piper needs explicit codec conversion; it fails closed here.
    """
    tts_url = os.getenv("TTS_URL", "http://sahool-tts-service:8000")
    if not (
        TG_TOKEN
        and isinstance(caller_token, str)
        and caller_token.strip()
        and type(telegram_chat_id) is int
        and telegram_chat_id != 0
        and isinstance(text, str)
        and text.strip()
        and len(text) <= 1000
    ):
        return False
    try:
        # The internal HTTP request carries the caller's JWT; never send it
        # through an operator-provided environment proxy.
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            async with client.stream(
                "POST",
                f"{tts_url}/v1/tts/synthesize",
                json={"text": text, "voice": voice},
                headers={"Authorization": f"Bearer {caller_token}"},
            ) as resp:
                if resp.status_code != 200:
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
            sent = await client.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendVoice",
                data={"chat_id": str(telegram_chat_id), "caption": text},
                files={"voice": ("recommendation.mp3", audio, "audio/mpeg")},
            )
            if sent.status_code != 200:
                return False
            receipt = sent.json()
            if not isinstance(receipt, dict) or receipt.get("ok") is not True:
                return False
            message = receipt.get("result")
            if not isinstance(message, dict):
                return False
            message_id = message.get("message_id")
            chat = message.get("chat")
            voice_receipt = message.get("voice")
            return bool(
                type(message_id) is int
                and message_id > 0
                and isinstance(chat, dict)
                and type(chat.get("id")) is int
                and chat["id"] == telegram_chat_id
                and isinstance(voice_receipt, dict)
                and isinstance(voice_receipt.get("file_id"), str)
                and voice_receipt["file_id"].strip()
            )
    except Exception as exc:
        # HTTP exceptions can contain the bot URL/token or private text.
        logger.warning("TTS voice provider acceptance failed (%s)", type(exc).__name__)
        return False


async def send_telegram(chat_id: str, text: str) -> bool:
    if not TG_TOKEN:
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            )
            return r.status_code == 200
    except Exception as exc:
        # HTTP errors can embed the credential-bearing Telegram request URL.
        logger.warning("Telegram provider request failed (%s)", type(exc).__name__)
        return False


# ── FCM/APNs push (CONDITION-GATED: fcm_push capability) ───────
def _fcm_truthy(v: str) -> bool:
    """A non-empty, non-falsey env value counts as set (rejects 0/false/no/off)."""
    return v.strip().lower() not in ("", "0", "false", "no", "off")


# ── C4/M1: علم الـpush للموبايل (default OFF) + قرار الإرسال vs السجلّ الاحتياطيّ ──
# إطار «implemented-but-off-by-default»: الـpush مُنفَّذ (send_push/FCM) لكنّه opt-in
# صريح بهذا العلم. OFF (افتراضيّ) أو FCM خامل ⇒ **سجلّ احتياطيّ دائم** بدل إسقاط صامت.
_MOBILE_PUSH_FLAG = "FEATURE_MOBILE_PUSH"


def mobile_push_enabled() -> bool:
    """هل push الموبايل مُفعَّل؟ default OFF (يُقرأ وقت الاستدعاء). علم opt-in صريح
    فوق قدرة FCM — التفعيل يتطلّب العلم **و** FCM_CREDENTIALS_JSON الصالح معاً."""
    return _fcm_truthy(os.getenv(_MOBILE_PUSH_FLAG, ""))


def push_decision(*, flag_on: bool, push_enabled: bool, has_token: bool, fcm_active: bool) -> str:
    """يقرّر إجراء الـpush — دالّة نقيّة مُختبَرة. يُرجِع:

    - ``"skip"``        لا رغبة (push مُعطَّل لدى المستخدم أو لا token) ⇒ لا شيء.
    - ``"send"``        رغبة + العلم on + FCM نشط ⇒ إرسال push فعليّ.
    - ``"record_only"`` رغبة لكن (العلم off أو FCM خامل) ⇒ سجلّ احتياطيّ دائم
                        (create_notification_record) — **لا إسقاط صامت** (صدق).
    """
    if not (push_enabled and has_token):
        return "skip"
    if flag_on and fcm_active:
        return "send"
    return "record_only"


# ── DB helpers ────────────────────────────────────────────────
_pool: asyncpg.Pool | None = None
# Serialises pool creation: without it every concurrent caller that saw _pool unset
# awaited create_pool and all but the last pool were orphaned (never closed).
_pool_lock = asyncio.Lock()


async def get_pool() -> asyncpg.Pool | None:
    global _pool
    if _pool or not DB_URL:
        return _pool
    async with _pool_lock:
        if _pool:
            return _pool
        try:
            # statement_cache_size معامل عميل asyncpg (لا server_settings): وضعه في
            # server_settings يجعل asyncpg يرسل «SET statement_cache_size» للخادم فيفشل
            # الاتّصال ⇒ /readyz يعيد 503. =0 يعطّل ذاكرة العبارات المُحضّرة (توافق pgbouncer).
            _pool = await asyncpg.create_pool(
                DB_URL, min_size=1, max_size=5, statement_cache_size=0
            )
        except Exception as e:
            logger.warning(f"DB connection failed: {e}")
    return _pool


class InvalidNotification(ValueError):
    """An event cannot be routed safely; retain it in the dead-letter subject."""


class DeliveryUnavailable(RuntimeError):
    """Keep the JetStream message owed when persistence or delivery fails."""


@asynccontextmanager
async def _tenant_connection(tenant_id: str, user_id: str = ""):
    pool = await get_pool()
    if pool is None:
        raise DeliveryUnavailable("notification_database_unavailable")
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, true), "
            "set_config('app.current_user_id', $2, true)",
            str(tenant_id),
            str(user_id),
        )
        yield conn


async def get_prefs(user_id: str, tenant_id: str) -> dict | None:
    """تفضيلات المستخدم بالهويّة التي تكتبها المنصّة: ``(tenant_id, user_ref)`` نصّاً.

    كانت تُحوِّل الموضوع إلى ``int`` وتقرأ عمود ``user_id`` القديم (INTEGER، FK إلى
    ``users.id``) بينما ``PUT /api/v1/notifications/preferences`` يكتب الصفّ تحت
    ``user_ref`` النصّيّ (v38). فكلّ تفضيلٍ محفوظٍ عبر الـAPI الحاليّ كان يُفوَّت، وموضوعٌ
    UUID كان يسقط قبل الاستعلام أصلاً (Copilot على #997).
    """
    user_ref = str(user_id)
    async with _tenant_connection(tenant_id, user_ref) as conn:
        row = await conn.fetchrow(
            "SELECT * FROM notification_preferences WHERE tenant_id=$1::uuid AND user_ref=$2",
            tenant_id,
            user_ref,
        )
        return dict(row) if row else None


def _delivery_key(data: dict) -> str:
    identity = data.get("event_id") or data.get("alert_key") or data.get("_delivery_id")
    if not identity:
        identity = hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
    return f"notification:{identity}:user:{data.get('user_id', '')}"


# DW-01: the platform owns notification_delivery. The agent no longer writes it: it claims a
# row through the platform, sends, and reports the outcome (one route in
# services/sahool-platform/api/routers/notifications.py, claim columns in v313). The claim
# replaces the row lock this function used to hold across the provider call.
PLATFORM_URL = os.getenv("PLATFORM_URL", "http://sahool-platform:8000")
PLATFORM_ASSERTION_SERVICE = "notification-agent"
_ATTEMPTS_PATH = "/internal/notifications/delivery/attempts"


async def _platform_delivery_call(tenant: str, action: str, body: dict) -> dict:
    """One signed call to the platform's delivery routes. Any failure keeps the message owed."""
    key = os.getenv("PLATFORM_TENANT_ASSERTION_KEY", "")
    token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if not key or not token:
        raise DeliveryUnavailable("notification_platform_credentials_missing")
    try:
        headers = tenant_assertion_headers(
            key=key,
            key_id=os.getenv("PLATFORM_TENANT_ASSERTION_KEY_ID", "current"),
            service=PLATFORM_ASSERTION_SERVICE,
            tenant_id=tenant,
            method="POST",
            path=_ATTEMPTS_PATH,
        )
    except TenantAssertionError as exc:
        raise DeliveryUnavailable("notification_platform_assertion_failed") from exc
    headers["X-Agent-Token"] = token
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.post(
                PLATFORM_URL.rstrip("/") + _ATTEMPTS_PATH,
                json={"action": action, "payload": body},
                headers=headers,
            )
    except httpx.HTTPError as exc:
        raise DeliveryUnavailable("notification_platform_unreachable") from exc
    if resp.status_code == 409:
        raise DeliveryUnavailable(str(resp.json().get("detail") or "notification_receipt_conflict"))
    if resp.status_code != 200:
        raise DeliveryUnavailable(f"notification_platform_http_{resp.status_code}")
    return resp.json()


async def _deliver_channel(data: dict, channel: str, send=None, reason: str | None = None) -> None:
    """Claim the channel's receipt through the platform, send once, and report the outcome.

    A row already sent or delivered is skipped. A row another attempt holds is retried later
    (the message stays owed). Provider acceptance followed by a crash before the report can
    still repeat a send once the claim lapses: this is at-least-once, not exactly-once.
    """
    tenant = data.get("tenant_id")
    if not tenant:
        raise InvalidNotification("notification_tenant_required")
    tenant = str(tenant)
    scope = {"tenant_id": tenant, "alert_key": _delivery_key(data), "channel": channel}
    claim = await _platform_delivery_call(
        tenant, "claim", {**scope, "reason": reason, "record_only": send is None}
    )
    if claim.get("status") in {"sent", "delivered"}:
        return
    if send is None:
        # JetStream retains the original payload and re-reads recipient preferences
        # on retry. Do not resurrect an intentionally disabled channel.
        if channel == "push" and reason == "fcm_temporarily_unavailable":
            raise DeliveryUnavailable("fcm_temporarily_unavailable")
        return
    if not claim.get("claimed"):
        raise DeliveryUnavailable("notification_delivery_claimed_elsewhere")
    try:
        sent = await send()
    except Exception:
        sent = False
    await _platform_delivery_call(
        tenant,
        "report",
        {
            **scope,
            "claim_token": claim["claim_token"],
            "status": "sent" if sent else "failed",
            "error": None if sent else "provider_delivery_failed",
        },
    )
    if not sent:
        raise DeliveryUnavailable(f"{channel}_delivery_failed")


async def _record_push_fallback(data: dict, reason: str) -> None:
    await _deliver_channel(data, "push", reason=reason)


# ── Event dispatcher ──────────────────────────────────────────
EVENT_EMOJI = {
    "satellite": "🛰️",
    "weather_alert": "🌩️",
    "pest_alert": "🐛",
    "irrigation_rec": "💧",
    "fertilizer_rec": "🌱",
    "low_stock": "📦",
    "task_assigned": "✅",
    "economic_analysis": "💰",
    "guardrails_block": "🛑",
}


def make_html(title: str, message: str, data: dict) -> str:
    # Event fields are publisher-supplied text, never markup.
    rows = "".join(
        f"<tr><td style='color:#666'>{_escape_html(str(k))}</td>"
        f"<td><b>{_escape_html(str(v))}</b></td></tr>"
        for k, v in data.items()
    )
    return f"""<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="font-family:Arial;direction:rtl;padding:20px">
<h2 style="color:#16a34a">{_escape_html(str(title))}</h2><p>{_escape_html(str(message))}</p>
{"<table border='0'>" + rows + "</table>" if rows else ""}
<hr><p style="color:#9ca3af;font-size:12px">إشعار آلي — SAHOOL v9.0</p>
</body></html>"""


def _canonical_tenant(tenant_id: str) -> str | None:
    """UUID قانونيّ للمستأجِر أو None: ``notification_preferences.tenant_id`` UUID، فمعرّفٌ
    غيره لا يملك مشتركين (والتحويل ``::uuid`` كان سيفشل ويُعيد الحدث بلا نهاية)."""
    try:
        return str(uuid.UUID(str(tenant_id).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


async def _fetch_tenant_pref_rows(tenant_id: str) -> list[dict]:
    """صفوف تفضيلات مستخدمي **هذا** المستأجِر فقط: سياق RLS مضبوط + شرط tenant صريح."""
    async with _tenant_connection(tenant_id) as conn:
        rows = await conn.fetch(
            "SELECT * FROM notification_preferences "
            "WHERE tenant_id=$1::uuid AND user_ref IS NOT NULL ORDER BY user_ref",
            tenant_id,
        )
    return [dict(r) for r in rows]


async def get_tenant_subscribers(tenant_id: str) -> list[tuple[str, dict]]:
    """R8: مستلمو حدثٍ بلا ``user_id`` — مستخدمو مستأجِر الحدث ذوو صفّ تفضيلات.

    أحداث المنصّة الحيّة (outbox ⇒ ``sahool.events.*``) تحمل tenant_id بلا user_id، فلم
    يُرسَل لها بريد/تيليجرام/push قطّ. لا جدول عضويّة لكلّ حقل في المخطّط (الحقل ملك
    المستأجِر)، فالمشتركون هم مستخدمو المستأجِر بحسب ``notification_preferences``؛ وترشيح
    نوع الحدث والقنوات يتمّ لكلّ مستخدم في ``_deliver_to_recipient``. صفّ مستأجِرٍ آخر
    (لو أخفق RLS) يُسقَط هنا — لا بثّ عابر للمستأجرين أبداً.
    """
    canonical = _canonical_tenant(tenant_id)
    if canonical is None:
        return []
    out: list[tuple[str, dict]] = []
    for row in await _fetch_tenant_pref_rows(canonical):
        if _canonical_tenant(str(row.get("tenant_id", ""))) != canonical:
            continue
        user_ref = row.get("user_ref")
        if user_ref:
            out.append((str(user_ref), row))
    return out


async def dispatch(data: dict):
    et = data.get("event_type", "")
    user_id = data.get("user_id")
    title = data.get("title", f"{EVENT_EMOJI.get(et, '📢')} {et}")
    message = data.get("message", "")
    extra = data.get("data", {})

    tenant_id = data.get("tenant_id")
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise InvalidNotification("notification_tenant_required")
    # WebSocket delivery is best effort. JetStream retries the durable channels only.
    if not data.pop("_stream_redelivery", False):
        if user_id:
            await manager.send_to_user(str(user_id), data)
        else:
            await manager.broadcast_tenant(tenant_id, data)

    if user_id:
        prefs = await get_prefs(str(user_id), tenant_id)
        # الحدث الموجَّه يحتفظ بمفتاح إيصاله كما هو (لا تكرار بعد النشر).
        recipients = [(data, prefs)] if prefs else []
    else:
        # كلّ مستلم إيصالاته الخاصّة (user_id في مفتاح الإيصال وسياق RLS).
        recipients = [
            ({**data, "user_id": ref}, prefs)
            for ref, prefs in await get_tenant_subscribers(tenant_id)
        ]

    failed: list[str] = []
    for recipient_data, prefs in recipients:
        failed += await _deliver_to_recipient(recipient_data, prefs, et, title, message, extra)
    if failed:
        raise DeliveryUnavailable("channels_failed:" + ",".join(dict.fromkeys(failed)))


async def _deliver_to_recipient(
    data: dict, prefs: dict, et: str, title: str, message: str, extra: dict
) -> list[str]:
    """قنوات مستلمٍ واحد بحسب تفضيلاته؛ يُرجِع القنوات الفاشلة (تُعاد بإعادة الحدث)."""
    event_types = prefs.get("event_types") or []
    if isinstance(event_types, str):
        # صفّ تالف لمستخدم واحد لا يُسقِط الحدث (dead-letter) عن بقيّة المستلمين.
        try:
            event_types = json.loads(event_types)
        except json.JSONDecodeError:
            return []
    if not isinstance(event_types, list) or et not in event_types:
        return []

    html = make_html(title, message, extra)

    # كلُّ قناةٍ محاولةٌ مستقلّة (C01، التقرير الجنائيّ الموحَّد ٢): كان فشلُ البريد يرفع
    # `DeliveryUnavailable` فيغادر التوزيعُ قبل بلوغ Telegram وPush، ثمّ يُعاد الحدثُ كلُّه
    # حتّى ينتهي في dead-letter دون أن تُجرَّب القنواتُ السليمة قطّ. الآن تُجرَّب كلُّها،
    # وتُجمَع الفاشلةُ ويُرفَع بعد آخرها فتُعاد الرسالةُ من JetStream — والإيصالاتُ
    # الناجحة (`sent`) تُتخطّى في المحاولة التالية داخل `_deliver_channel` فلا تتكرّر.
    planned: list[tuple[str, Callable[[], Awaitable[None]]]] = []

    if prefs.get("email_enabled") and prefs.get("email_address"):
        planned.append(
            (
                "email",
                lambda: _deliver_channel(
                    data,
                    "email",
                    lambda: send_email_async(prefs["email_address"], f"[سهول] {title}", html),
                ),
            )
        )

    if prefs.get("telegram_enabled") and prefs.get("telegram_chat_id"):
        # send_telegram uses parse_mode=HTML: escape event text so it cannot inject markup.
        safe_title = _escape_html(str(title), quote=False)
        text = f"<b>{safe_title}</b>\n{_escape_html(str(message), quote=False)}"
        if extra:
            text += "\n" + "\n".join(
                f"• {_escape_html(str(k), quote=False)}: {_escape_html(str(v), quote=False)}"
                for k, v in extra.items()
            )
        planned.append(
            (
                "telegram",
                lambda: _deliver_channel(
                    data, "telegram", lambda: send_telegram(str(prefs["telegram_chat_id"]), text)
                ),
            )
        )

    # Mobile push (C4/M1) — خلف علم FEATURE_MOBILE_PUSH (default off) + سجلّ احتياطيّ:
    # send عند (العلم on ∧ FCM نشط)؛ record_only عند رغبة المستخدم بلا تفعيل ⇒ سجلّ
    # دائم بدل إسقاط صامت؛ skip عند عدم الرغبة. لا تغيير لباقي القنوات.
    push_enabled_by_operator = mobile_push_enabled()
    decision = push_decision(
        flag_on=push_enabled_by_operator,
        push_enabled=bool(prefs.get("push_enabled")),
        has_token=bool(prefs.get("push_token")),
        fcm_active=fcm_push_active(),
    )
    if decision == "send":
        planned.append(
            (
                "push",
                lambda: _deliver_channel(
                    data, "push", lambda: send_push(str(prefs["push_token"]), title, message)
                ),
            )
        )
    elif decision == "record_only":
        planned.append(
            (
                "push",
                lambda: _record_push_fallback(
                    data,
                    reason="fcm_temporarily_unavailable"
                    if push_enabled_by_operator
                    else "mobile_push_disabled",
                ),
            )
        )

    failed: list[str] = []
    for channel, attempt in planned:
        try:
            await attempt()
        except DeliveryUnavailable as exc:
            logger.warning("Channel retained for retry: %s (%s)", channel, exc)
            failed.append(channel)
    return failed


# ── NATS subscriptions ────────────────────────────────────────
_nc: NATS | None = None
_js: JetStreamContext | None = None
DEAD_LETTER_SUBJECT = "sahool.notification.dead_letter"

CONSUMER_MODE = os.getenv("NOTIFICATION_CONSUMER_MODE", "legacy")


_subscriptions: dict = {}


async def _dead_letter(msg, reason: str) -> None:
    if _js is None:
        raise DeliveryUnavailable("dead_letter_unavailable")
    metadata = msg.metadata
    identity = f"{metadata.stream}:{metadata.sequence.stream}"
    await _js.publish(
        DEAD_LETTER_SUBJECT,
        json.dumps(
            {
                "source_subject": msg.subject,
                "source_id": identity,
                "reason": reason,
                "payload": msg.data.decode("utf-8", errors="replace"),
            }
        ).encode(),
        headers={"Nats-Msg-Id": f"notification-dead-letter:{identity}"},
    )
    await msg.term()


async def handle_msg(msg):
    try:
        data = json.loads(msg.data.decode())
        if not isinstance(data, dict):
            raise InvalidNotification("notification_object_required")
        metadata = msg.metadata
        data["_delivery_id"] = f"{metadata.stream}:{metadata.sequence.stream}"
        data["_stream_redelivery"] = getattr(metadata, "num_delivered", 1) > 1
        await dispatch(data)
    except (InvalidNotification, UnicodeError, json.JSONDecodeError) as exc:
        try:
            await _dead_letter(msg, type(exc).__name__)
        except Exception:
            await msg.nak(delay=30)
    except Exception as exc:
        logger.warning("Notification retry: %s", type(exc).__name__)
        try:
            if msg.metadata.num_delivered >= 10:
                await _dead_letter(msg, "delivery_attempts_exhausted")
            else:
                await msg.nak(delay=30)
        except Exception:
            await msg.nak(delay=30)
    else:
        await msg.ack()


def _nats_error_detail(exc: Exception) -> str:
    """Name plus NATS rejection reason; other exception messages stay redacted."""
    import nats.errors

    detail = type(exc).__name__
    if not isinstance(exc, nats.errors.Error):
        return detail
    # nats.js.errors.Error is named just "Error"; the server's reason lives in description.
    for field in ("code", "err_code"):
        if getattr(exc, field, None) is not None:
            detail += f" {field}={getattr(exc, field)}"
    description = getattr(exc, "description", None)
    if description:
        detail += ": " + " ".join(str(description).split())[:200]
    return detail


async def _ensure_subscriptions():
    from nats.js.api import ConsumerConfig
    from nats.js.errors import NotFoundError

    from shared.nats_stream_contract import stream_config

    if CONSUMER_MODE not in {"legacy", "queue_v1"}:
        raise ValueError("invalid_notification_consumer_mode")
    try:
        await _js.stream_info("sahool")
    except NotFoundError:
        if CONSUMER_MODE == "queue_v1":
            raise  # Provisioning is an explicit operator step, never a startup reset.
        # W3-01: the stream's configuration is declared once, in shared.nats_stream_contract.
        await _js.add_stream(stream_config())
    for subject, durable in SUBSCRIPTIONS:
        if durable in _subscriptions:
            continue
        try:
            if CONSUMER_MODE == "queue_v1":
                info = await _js.consumer_info("sahool", queue_name(durable))
                validate_queue(info.config, subject, durable)
                _subscriptions[durable] = await _js.subscribe_bind(
                    stream="sahool",
                    consumer=queue_name(durable),
                    config=info.config,
                    cb=handle_msg,
                    manual_ack=True,
                )
                continue
            _subscriptions[durable] = await _js.subscribe(
                subject,
                cb=handle_msg,
                durable=durable,
                manual_ack=True,
                config=ConsumerConfig(ack_wait=120, max_deliver=-1),
            )
        except Exception as exc:
            logger.warning("Subscription unavailable: %s (%s)", durable, _nats_error_detail(exc))


async def _subscription_loop():
    while True:
        try:
            await _ensure_subscriptions()
        except Exception as exc:
            logger.warning("Subscription initialization retry: %s", _nats_error_detail(exc))
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _nc, _js, _pool
    access_token_verification_key()
    _subscriptions.clear()
    _nc = NATS()
    # nats-py defaults to 60 reconnect attempts and then closes the client for good,
    # leaving a deaf agent; keep reconnecting (as the platform does) and let /healthz
    # report a closed client so the container is restarted.
    await _nc.connect(NATS_URL, max_reconnect_attempts=-1)
    _js = _nc.jetstream()
    task = asyncio.create_task(_subscription_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await _nc.close()
        _subscriptions.clear()
        if _pool:
            await _pool.close()
            _pool = None


# ── FastAPI app ───────────────────────────────────────────────
app = FastAPI(title="SAHOOL Notification Agent", version="9.1.0", lifespan=lifespan)

configure_tracing(app, "sahool-notification-agent")


# ── WebSocket Connection Manager (secured) ─────────────────────
class ConnectionManager:
    def __init__(self, max_per_user: int = 5):
        self.connections: dict[str, set] = defaultdict(set)
        # عزل المستأجِر: نتتبّع مستأجِر كلّ مستخدم متّصل كي نوجّه أحداث المستأجِر
        # (التى تحمل tenant_id لا user_id) لمستخدمي ذلك المستأجِر فقط — لا بثّ عابر
        # للمستأجرين (كان broadcast يصل كلّ المستخدمين عبر كلّ المستأجرين = تسريب).
        self._user_tenant: dict[str, str] = {}
        self._max_per_user = max_per_user
        self._lock = asyncio.Lock()

    @property
    def total_connections(self) -> int:
        """إجماليّ اتّصالات WebSocket الحيّة عبر كلّ المستخدمين (لـ/health)."""
        return sum(len(s) for s in self.connections.values())

    async def connect(self, user_id: str, websocket, tenant_id: str = "") -> bool:
        async with self._lock:
            if not tenant_id or self._user_tenant.get(user_id, tenant_id) != tenant_id:
                return False
            if len(self.connections[user_id]) >= self._max_per_user:
                return False
            self.connections[user_id].add(websocket)
            if tenant_id:
                self._user_tenant[user_id] = tenant_id
            return True

    async def disconnect(self, user_id: str, websocket):
        async with self._lock:
            self.connections[user_id].discard(websocket)
            if not self.connections[user_id]:
                del self.connections[user_id]
                self._user_tenant.pop(user_id, None)

    async def send_to_user(self, user_id: str, data: dict):
        if not data.get("tenant_id") or self._user_tenant.get(user_id) != str(data["tenant_id"]):
            return
        dead = set()
        for ws in list(self.connections.get(user_id, [])):
            try:
                await ws.send_json(data)
            except Exception:
                dead.add(ws)
        for ws in dead:
            await self.disconnect(user_id, ws)

    async def broadcast_tenant(self, tenant_id: str, data: dict):
        """يبثّ لمستخدمي مستأجِر واحد فقط (عزل المستأجِر). إن خلا المستأجِر من
        مستخدمين متّصلين فهو لا-عمل آمن (لا تسرّب لمستأجرين آخرين)."""
        if not tenant_id:
            return
        for uid in list(self.connections):
            if self._user_tenant.get(uid) == tenant_id:
                await self.send_to_user(uid, data)

    async def broadcast(self, data: dict):
        for uid in list(self.connections):
            await self.send_to_user(uid, data)


manager = ConnectionManager(max_per_user=5)


# ── WebSocket JWT Validation ─────────────────────────────────────
def _validate_ws_token(token: str) -> dict:
    return verify_access_token(token)


async def _ws_receive_loop(websocket, verified_user_id: str):
    """حلقة الاستقبال المشتركة بين المسارين (التوكن في الـquery أو في الرسالة
    الأولى) لتفادي أيّ تباعد في السلوك. تحافظ على W04: مهلة 60ث على الاستقبال."""
    try:
        while True:
            try:
                # W04: 60s timeout on receive
                data = await asyncio.wait_for(websocket.receive_json(), timeout=60.0)
                if data.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
            except TimeoutError:
                await websocket.send_json({"type": "ping"})
            except Exception:
                break
    finally:
        await manager.disconnect(verified_user_id, websocket)
        logger.info(f"WS disconnected: user={verified_user_id}")


@app.websocket("/ws/notifications")
async def ws_notifications(websocket: WebSocket):
    """Secure WebSocket with JWT auth, connection limit, timeout.

    مصادقة بإطار-أوّل حصراً (auth-frame): لم نعُد نقرأ التوكن من الـquery
    (?token=…) إطلاقاً — كان يتسرّب إلى سجلّات الوكلاء/الخوادم (access logs)
    والوسطاء. العميل يتّصل أوّلاً ثمّ يُرسل إطاراً أوّل {"type":"auth","token":"…"}
    ونتحقّق منه قبل تقديم أيّ أحداث. غياب الإطار/بطلانه ⇒ إغلاق (fail-closed).
    """
    # لا بدّ من قبول الاتصال قبل أن نستطيع استقبال إطار المصادقة (المتصفّح لا
    # يملك وسيلة للتحقّق قبل القبول دون تمرير التوكن في الـquery).
    await websocket.accept()
    try:
        # ننتظر إطار المصادقة بمهلة قصيرة كي لا يبقى اتصال مجهول مفتوحاً طويلاً.
        auth_frame = await asyncio.wait_for(websocket.receive_json(), timeout=10.0)
    except Exception:
        await websocket.close(code=1008, reason="Auth handshake timeout")
        return

    auth_frame = auth_frame if isinstance(auth_frame, dict) else {}
    ws_token = auth_frame.get("token", "")
    if auth_frame.get("type") != "auth" or not ws_token:
        await websocket.close(code=1008, reason="Missing auth frame")
        return

    # W01: Full JWT validation (بعد القبول، لكن قبل تقديم أيّ أحداث — نُبقي على
    # خاصيّة "تحقّق قبل خدمة الأحداث").
    try:
        payload = _validate_ws_token(ws_token)
        verified_user_id = payload["sub"]
        tenant_id = payload.get("tenant_id", "")
    except ValueError as e:
        await websocket.close(code=1008, reason=str(e))
        return

    # W03: Ignore client-supplied user_id — use JWT sub
    # W09: Max connections per user. نمرّر tenant_id (من مطالبة JWT) لعزل المستأجِر.
    if not await manager.connect(verified_user_id, websocket, tenant_id):
        await websocket.close(code=1008, reason="Max connections reached")
        return

    # The web client (frontend/src/services/websocket.ts AUTH_ACK_TYPES) waits for an
    # explicit acknowledgement before it marks the channel authenticated and flushes its
    # outbox; it is sent only after the JWT check and the connection limit both pass.
    try:
        await websocket.send_json({"type": "auth_ok"})
    except Exception as exc:
        # The socket is usually gone already; log the cause and close best-effort so the
        # client never sees an authenticated-looking channel that will not deliver.
        logger.warning(
            f"WS auth_ok send failed: user={verified_user_id} error={type(exc).__name__}"
        )
        await manager.disconnect(verified_user_id, websocket)
        with suppress(Exception):
            await websocket.close(code=1011, reason="Auth acknowledgement failed")
        return
    logger.info(f"WS connected: user={verified_user_id} tenant={tenant_id}")
    await _ws_receive_loop(websocket, verified_user_id)


def _require_agent_token(x_agent_token: str = Header(None, alias="X-Agent-Token")) -> None:
    """يحمي نقاط الاختبار (تُرسِل إشعارات/تنشر NATS) بالتوكن الخدميّ — fail-closed.

    كانت بلا مصادقة ⇒ انتحال إشعارات + حقن أحداث NATS عشوائيّة في الناقل الداخليّ.
    """
    expected = os.getenv("SAHOOL_AGENT_TOKEN", "")
    # ``service_token_ok`` يقارن ثابتَ الزمن ويردّ False على سرٍّ فارغ — فيُغني عن
    # ``not expected`` وعن ``!=`` معاً، ولا يُغيّر الرمز (403 هنا بخلاف 401/503 في
    # الخدمات: هذه نقطةُ اختبارٍ لا قناةُ استيعاب).
    if not service_token_ok(x_agent_token, expected):
        raise HTTPException(403, "نقطة اختبار محميّة بـSAHOOL_AGENT_TOKEN")


@app.post("/notifications/test")
async def test_notification(payload: dict, _: None = Depends(_require_agent_token)):
    test_event = {
        "event_type": "satellite",
        "user_id": payload.get("user_id"),
        "title": "🧪 إشعار تجريبي — SAHOOL v9",
        "message": "هذا اختبار لنظام الإشعارات",
        "data": {"test": True},
        "tenant_id": payload.get("tenant_id"),
    }
    await dispatch(test_event)
    return {"status": "sent"}


@app.get("/health")
@app.get("/healthz")
async def health():
    if _nc is not None and _nc.is_closed:
        raise HTTPException(503, {"status": "unhealthy", "reason": "nats_closed"})
    return {"status": "ok", "ws_connections": manager.total_connections}


@app.get("/readyz")
async def readyz():
    if CONSUMER_MODE not in {"legacy", "queue_v1"}:
        raise HTTPException(503, {"status": "not_ready", "reason": "consumer_mode"})
    if _nc is None or not _nc.is_connected or _js is None:
        raise HTTPException(503, {"status": "not_ready", "reason": "nats"})
    missing = []
    for subject, durable in SUBSCRIPTIONS:
        try:
            if durable not in _subscriptions:
                raise RuntimeError("subscription_missing")
            name = queue_name(durable) if CONSUMER_MODE == "queue_v1" else durable
            info = await _js.consumer_info("sahool", name)
            if CONSUMER_MODE == "queue_v1":
                validate_queue(info.config, subject, durable)
                if not info.push_bound:
                    raise RuntimeError("queue_subscription_unbound")
            elif info.config.filter_subject != subject:
                raise RuntimeError("subscription_filter_mismatch")
        except Exception:
            sub = _subscriptions.pop(durable, None)
            if sub is not None:
                with suppress(Exception):
                    await sub.unsubscribe()
            missing.append(durable)
    if missing:
        raise HTTPException(
            503, {"status": "not_ready", "reason": "subscriptions", "missing": missing}
        )
    if not DB_URL:
        raise HTTPException(503, {"status": "not_ready", "reason": "database_not_configured"})
    if DB_URL:
        try:
            pool = await get_pool()
            # get_pool يبتلع فشل الاتّصال ويُعيد None — مع DB_URL مضبوطة، pool=None
            # يعني القاعدة متعذّرة فعلاً ⇒ غير جاهز (لا جاهز كاذب).
            if pool is None:
                raise RuntimeError("db pool unavailable")
            async with pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
        except Exception as e:
            raise HTTPException(503, {"status": "not_ready", "reason": "db"}) from e
    return {"status": "ready", "service": "notification-agent"}


@app.get("/metrics")
async def metrics():
    """مقاييس Prometheus — يلتقطها prometheus/grafana في المنظومة."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ══ Test publisher for NATS topics (development) ══
@app.post("/notification/test")
async def send_test_notification(
    tenant_id: str, event_type: str, data: dict, _: None = Depends(_require_agent_token)
):
    """Publish a diagnostic event and wait for its JetStream acknowledgement."""
    from nats.errors import Error as NATSError

    if not tenant_id.strip():
        raise HTTPException(400, "notification_tenant_required")
    # Restrict the subject to concrete, non-empty tokens and reserve the dead-letter subject.
    if len(event_type) > 64 or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", event_type):
        raise HTTPException(400, "event_type غير صالح")
    subject = f"sahool.{event_type}"
    if subject == DEAD_LETTER_SUBJECT:
        raise HTTPException(400, "notification_subject_reserved")

    if _nc is None or not _nc.is_connected or _js is None:
        raise HTTPException(503, "nats_not_connected")
    payload = json.dumps({**data, "tenant_id": tenant_id}, ensure_ascii=False).encode()
    try:
        # A core publish or flush alone cannot confirm acceptance by the stream.
        await _js.publish(subject, payload, stream=STREAM_NAME, timeout=2.0)
    except NATSError as exc:
        logger.warning("Diagnostic publish unacknowledged: %s", _nats_error_detail(exc))
        raise HTTPException(503, "nats_publish_unacknowledged") from exc
    return {"published": subject}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8123)
