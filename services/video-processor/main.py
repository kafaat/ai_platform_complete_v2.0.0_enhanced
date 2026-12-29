#!/usr/bin/env python3
"""
SAHOOL v9.1 — Video Stream Processor
RTSP / HTTP / USB camera → frame extraction → Edge Inference
Supports: GB28181 via ZLMediaKit proxy, WebRTC, local files
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote, urlparse

import httpx
import numpy as np
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials as _Creds
from fastapi.security import HTTPBearer as _Bearer
from jwt import PyJWTError as _v_JE
from pydantic import BaseModel, Field, field_validator
from zlmedia_client import ZLMediaKitClient, api_verdict

from shared.security.access_tokens import decode_access_token
from shared.security.tenant_assertion_headers import (
    TenantAssertionError,
    tenant_assertion_headers,
)

# ── حارس SSRF لمصادر البثّ ────────────────────────────────────
# الخدمة تتّصل بكاميرات ميدانيّة تعيش غالباً على شبكات LAN خاصّة، فلا نحظر
# النطاقات الخاصّة (يكسر الاستخدام المشروع). نحظر فقط loopback وlink-local
# (عنوان ميتاداتا السحابة 169.254.169.254) وغير المحدّد/المحجوز/البثّ الجماعيّ،
# والمخطّطات غير البثّيّة (file:// وغيره) — وهي ناقلات SSRF الحقيقيّة.
_ALLOWED_STREAM_SCHEMES = {"rtsp", "rtsps", "http", "https"}


def _validate_stream_source(url: str) -> None:
    """يرفع ValueError إن كان رابط البثّ خطر SSRF (مخطّط ممنوع/مضيف داخليّ محظور)."""
    try:
        parsed = urlparse(url)
    except Exception as e:
        raise ValueError("رابط بثّ غير صالح") from e
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_STREAM_SCHEMES:
        raise ValueError(f"مخطّط غير مسموح: {scheme or '?'} (المسموح: rtsp/rtsps/http/https)")
    host = parsed.hostname
    if not host:
        raise ValueError("رابط بثّ بلا مضيف")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ValueError("تعذّر تحليل مضيف الرابط") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (
            ip.is_loopback
            or ip.is_link_local  # يشمل 169.254.169.254 (ميتاداتا السحابة)
            or ip.is_unspecified
            or ip.is_multicast
            or ip.is_reserved
        ):
            raise ValueError("الرابط يشير إلى عنوان داخليّ محظور (loopback/link-local/metadata)")


try:
    from shared.logging_config import setup_logging

    logger = setup_logging("video-processor")
except ImportError:
    logging.basicConfig(
        level=logging.INFO,
        format='{"time":"%(asctime)s","svc":"video-processor","msg":"%(message)s"}',
    )
    logger = logging.getLogger("video-processor")

# ── Config ────────────────────────────────────────────────────
MQTT_BROKER_URL = os.getenv("MQTT_BROKER_URL", "mqtt://sahool-fastbee:1883")


def _mqtt_auth_kwargs() -> dict:
    """kwargs مصادقة aiomqtt: {username, password} إن ضُبط MQTT_USERNAME، وإلّا {} (مجهول).

    الوسيط المشدَّد (allow_anonymous false) يتطلّبها؛ الاتّصال المجهول يبقى متوافقًا
    للخلف لبيئات التطوير التي تشغّل وسيطًا مفتوحًا. لا سرّ في المستودع (env حصرًا)."""
    username = os.getenv("MQTT_USERNAME", "").strip()
    if username:
        return {"username": username, "password": os.getenv("MQTT_PASSWORD", "")}
    return {}


def _parse_mqtt_broker_url(url: str) -> tuple[str, int]:
    """يستخرج (hostname, port) من mqtt://host:port — aiomqtt.Client يحتاج المضيف
    والمنفذ لا URL كاملاً (تمرير URL كاملاً كـhostname يفشل في DNS)."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return (parsed.hostname or "localhost"), (parsed.port or 1883)


def _mqtt_disabled() -> bool:
    """MQTT معطّل إذا لم يُضبط العنوان أو بدأ بـ'disabled' — للتشغيل بلا وسيط."""
    return not MQTT_BROKER_URL or MQTT_BROKER_URL.startswith("disabled")


EDGE_INFERENCE_URL = os.getenv("EDGE_INFERENCE_URL", "http://sahool-edge:8100")
ZLMEDIA_API_URL = os.getenv(
    "ZLMEDIA_API_URL", os.getenv("ZLMEDIAKIT_URL", "http://sahool-zlmediakit:80")
)
REDIS_URL = os.getenv("REDIS_URL", "")
FRAME_INTERVAL_SEC = int(os.getenv("FRAME_INTERVAL_SEC", "5"))
MAX_CONCURRENT_STREAMS = int(os.getenv("MAX_CONCURRENT_STREAMS", "10"))
# One tenant may not take every slot. Unset: all but one, so a second tenant always finds room.
MAX_STREAMS_PER_TENANT = int(
    os.getenv("MAX_STREAMS_PER_TENANT") or max(1, MAX_CONCURRENT_STREAMS - 1)
)
ZLMEDIAKIT_API_SECRET = os.getenv("ZLMEDIAKIT_API_SECRET", os.getenv("ZLMEDIA_API_SECRET", ""))
VIDEO_STRICT_READY = os.getenv("VIDEO_STRICT_READY", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

# Container-audit V21 §4.2: the ZLMediaKit API secret must not ship a known development
# fallback into production. This literal was the compose default; it is rejected here.
_KNOWN_DEV_ZLM_SECRET = "sahool-zlm-dev-secret"


def zlmediakit_secret_startup_error(secret: str, env: str) -> str | None:
    """Pure helper: production must not run ZLMediaKit with a missing/empty/known development value.

    In production an empty secret leaves the ZLMediaKit /index/api/* control plane open, and
    the well-known development value is effectively public. Returns the fail message (never the
    secret value itself), or None when the secret is an operator-supplied production value.
    """
    if env.strip().lower() not in {"production", "prod"}:
        return None
    s = (secret or "").strip()
    if not s:
        return (
            "ZLMEDIAKIT_API_SECRET is empty in production — refusing to start with an "
            "unauthenticated ZLMediaKit control plane. Configure a strong secret."
        )
    if s == _KNOWN_DEV_ZLM_SECRET:
        return (
            "ZLMEDIAKIT_API_SECRET is the known development value in production — refusing to "
            "start. Rotate to a strong, unique secret before deployment."
        )
    return None


_zlm_secret_error = zlmediakit_secret_startup_error(
    ZLMEDIAKIT_API_SECRET, os.getenv("SAHOOL_ENV", "development")
)
if _zlm_secret_error:
    raise RuntimeError(_zlm_secret_error)


def _zlmedia_params(**params: object) -> dict[str, object]:
    """Build ZLMediaKit API parameters.

    ZLMediaKit deployments commonly protect /index/api/* with a shared ``secret``.
    Development images may leave it empty, so the parameter is included only when set.
    Send the result as a JSON body (``json=``), never as URL ``params=``: httpx logs request
    URLs at INFO, so a query-string secret ends up in the logs (S9).
    """
    if ZLMEDIAKIT_API_SECRET:
        params.setdefault("secret", ZLMEDIAKIT_API_SECRET)
    return params


async def check_video_dependencies(timeout: float = 3.0) -> dict[str, dict[str, object]]:
    """Probe runtime dependencies used by video orchestration.

    ``healthz`` stays liveness-only. ``readyz`` can expose degraded dependencies and,
    when VIDEO_STRICT_READY=true, fail closed for production/runtime smoke gates.
    """
    out: dict[str, dict[str, object]] = {}
    async with httpx.AsyncClient(timeout=timeout) as client:
        # ZLMediaKit: media server core for RTSP/RTMP/HLS/WebRTC lifecycle.
        try:
            # السرّ في جسم JSON لا في الرابط: httpx يسجّل رابط كلّ طلب INFO ⇒ كان السرّ
            # يُكتَب في السجلّ عند كلّ فحص جاهزيّة (S9). ZLMediaKit يقرأ وسائط JSON body.
            r = await client.post(
                f"{ZLMEDIA_API_URL.rstrip('/')}/index/api/getMediaList", json=_zlmedia_params()
            )
            # ZLMediaKit يردّ رفضه بـHTTP 200 وcode ≠ 0 (-100 = سرّ خاطئ): ليس جاهزاً (VIDEO-02).
            try:
                body = r.json()
            except ValueError:
                body = None
            accepted, code, _msg = api_verdict(body)
            out["zlmediakit"] = {
                "ok": r.status_code == 200 and accepted,
                "status_code": r.status_code,
            }
            if code not in (None, 0):
                out["zlmediakit"]["code"] = code
        except Exception as e:  # noqa: BLE001
            out["zlmediakit"] = {"ok": False, "error": type(e).__name__}
        # Edge inference: AI frame handoff. 404 is not OK; 401/403 means reachable but auth-gated.
        try:
            r = await client.get(f"{EDGE_INFERENCE_URL.rstrip('/')}/healthz")
            out["edge_inference"] = {"ok": r.status_code == 200, "status_code": r.status_code}
        except Exception as e:  # noqa: BLE001
            out["edge_inference"] = {"ok": False, "error": type(e).__name__}
    return out


# ══════════════════════════════════════════════════════════════
# Video Stream Manager
# ══════════════════════════════════════════════════════════════
# usb_index يصل cv2.VideoCapture كما هو: OpenCV يفكّ ``index // 100 * 100`` اختيارَ خلفيّةٍ
# (200 = V4L2، 1900 = CAP_IMAGES) و-1 = «أيّ كاميرا». نحصره في فهرس جهازٍ صرف 0..63.
USB_INDEX_MAX = 63


# The edge serves one image job to this service (pest-detect), so this is the only name a stream
# may carry; the model that really answered is ``model_version`` in ``last_detection``.
ServedModel = Literal["pest_yolov8"]


class StreamConfig(BaseModel):
    stream_id: str
    rtsp_url: str | None = None
    http_url: str | None = None
    usb_index: int | None = Field(default=None, ge=0, le=USB_INDEX_MAX)
    field_id: str = "unknown"
    tenant_id: str = "default"
    ai_enabled: bool = True
    ai_model: ServedModel = "pest_yolov8"
    # محصول الحقل إن عُرِف؛ None ⇒ لا يُرسَل (لا «wheat» مُفترَض).
    crop: str | None = None
    detection_interval_sec: int = 5


# قيمٌ تعني «البثّ غير مربوط بحقل»: لا تُرسَل field_id للحافة فلا تُزامَن النتيجة.
_UNBOUND_FIELD_IDS = frozenset({"", "unknown", "stream"})


def _bound_field_id(field_id: str | None) -> str | None:
    value = (field_id or "").strip()
    return None if value.lower() in _UNBOUND_FIELD_IDS else value


# W0-07 (scout-1): a stream may name only a field of its own tenant. The field owner
# (field-management-service) answers, scoped by the tenant this service verified from the JWT.
FIELD_SERVICE_URL = os.getenv("FIELD_SERVICE_URL", "http://sahool-field-management:8000")
FIELD_SERVICE_CALLER = "video-processor"


async def assert_field_in_tenant(field_id: str, tenant_id: str) -> None:
    """403 when the field is not the tenant's; 503 when ownership cannot be proved (fail-closed)."""
    key = os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", "")
    token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if not FIELD_SERVICE_URL or not token or not key:
        raise HTTPException(503, "field_ownership_check_unavailable")
    # field-management verifies against the decoded path (request.url.path); the URL is encoded.
    path = f"/internal/fields/{field_id}"
    url = f"{FIELD_SERVICE_URL.rstrip('/')}/internal/fields/{quote(field_id, safe='')}"
    try:
        headers = {
            "X-Agent-Token": token,
            **tenant_assertion_headers(
                key=key,
                key_id=os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY_ID", "current"),
                service=FIELD_SERVICE_CALLER,
                tenant_id=tenant_id,
                method="GET",
                path=path,
            ),
        }
    except TenantAssertionError as exc:
        raise HTTPException(503, "field_ownership_check_unavailable") from exc
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url, headers=headers)
    except Exception as exc:  # noqa: BLE001 — owner unreachable ⇒ cannot prove ownership
        raise HTTPException(503, "field_ownership_check_unavailable") from exc
    if resp.status_code == 404:
        raise HTTPException(403, "field_not_in_tenant")
    if resp.status_code != 200:
        logger.warning("field owner check failed status=%s", resp.status_code)
        raise HTTPException(503, "field_ownership_check_unavailable")


def _edge_tenant_headers(tenant_id: str) -> dict[str, str]:
    """Signed tenant headers for the edge's pest-detect call, or {} without a key.

    Without them the edge still detects and returns the result but syncs nothing
    (``not_synced_no_tenant``): no result is ever written for an unverified tenant."""
    key = os.getenv("EDGE_TENANT_ASSERTION_KEY", "")
    if not key or not tenant_id:
        return {}
    try:
        return tenant_assertion_headers(
            key=key,
            key_id=os.getenv("EDGE_TENANT_ASSERTION_KEY_ID", "current"),
            service="video-processor",
            tenant_id=tenant_id,
            method="POST",
            path="/v1/inference/pest-detect",
        )
    except TenantAssertionError:
        return {}


def stream_source(cfg: StreamConfig | CreateStreamRequest) -> str | int | None:
    """What the stream captures from; None when it names nothing (never a guessed camera 0)."""
    return cfg.rtsp_url or cfg.http_url or cfg.usb_index


# A healthy loop leaves at most a sleep and an inference that ran to its 30 s limit between two
# frames; the second interval is slack. An older frame is not what the camera sees now.
FRAME_STALE_AFTER_SEC = 2 * FRAME_INTERVAL_SEC + 30


class StreamState:
    def __init__(self, config: StreamConfig):
        self.config = config
        self.task: asyncio.Task | None = None
        self.last_frame: np.ndarray | None = None
        self.last_frame_at: datetime | None = None
        self._last_frame_clock: float | None = None  # monotonic: the age survives a clock change
        self.last_detection: dict | None = None
        self.last_detection_at: datetime | None = None  # when its frame was captured
        self.status = "inactive"
        self.error_count = 0
        self.frame_count = 0
        # مفتاح وكيل ZLMediaKit الذي أنشأه هذا البثّ؛ يُزال عند الإيقاف كي لا يبقى الوكيل
        # يسحب الكاميرا ويُرفَض إنشاءُ المعرّف نفسه لاحقاً بـ«already exists».
        self.zlm_proxy_key: str | None = None
        self._closing_proxy = asyncio.Lock()
        self.stopping = False

    def keep_frame(self, frame: np.ndarray) -> None:
        self.last_frame = frame
        self.last_frame_at = datetime.now(UTC)
        self._last_frame_clock = time.monotonic()

    @property
    def frame_age_sec(self) -> float | None:
        if self._last_frame_clock is None:
            return None
        return time.monotonic() - self._last_frame_clock

    @property
    def frame_is_current(self) -> bool:
        age = self.frame_age_sec
        return self.status == "active" and age is not None and age <= FRAME_STALE_AFTER_SEC

    @property
    def holds_slot(self) -> bool:
        """A stream that gave up captures nothing; until its proxy is gone the camera is pulled."""
        return self.status != "error" or self.zlm_proxy_key is not None

    async def close_proxy(self, client: ZLMediaKitClient) -> None:
        """Delete this stream's proxy; a refused deletion keeps the key for the next try.

        Shielded, one at a time: a stop waits for it and only then frees the stream's id, so it
        cannot hit the proxy of a stream that takes the same id afterwards."""

        async def _close() -> None:
            async with self._closing_proxy:
                if self.zlm_proxy_key:
                    done = await asyncio.to_thread(client.del_stream_proxy, self.zlm_proxy_key)
                    if done.get("ok"):
                        self.zlm_proxy_key = None

        await asyncio.shield(_close())


STREAMS: dict[str, StreamState] = {}


# ══════════════════════════════════════════════════════════════
# Frame Capture (OpenCV)
# ══════════════════════════════════════════════════════════════
def capture_frame(source: str | int) -> np.ndarray | None:
    """Capture a single frame from RTSP/HTTP/USB. Blocking — run in thread pool."""
    try:
        import cv2

        cap = cv2.VideoCapture(source)
        if not cap.isOpened():
            return None
        ret, frame = cap.read()
        cap.release()
        if ret and frame is not None:
            return frame
    except Exception as e:
        logger.warning(f"Capture error: {e}")
    return None


def _source_still_allowed(source: str | int) -> bool:
    """The name was checked when the stream was registered; it may lead elsewhere since."""
    if isinstance(source, int):
        return True
    try:
        _validate_stream_source(source)
    except ValueError as e:
        logger.warning("Capture skipped: %s", e)
        return False
    return True


async def async_capture(source: str | int) -> np.ndarray | None:
    return await asyncio.to_thread(capture_frame, source)


# ══════════════════════════════════════════════════════════════
# Edge Inference Call
# ══════════════════════════════════════════════════════════════
def _edge_refusal(resp: httpx.Response) -> str:
    """The edge's own reason (a picture of one colour, no approved model), else its status."""
    try:
        reason = resp.json()["detail"]["reason"]
    except (ValueError, KeyError, TypeError):
        reason = None
    if isinstance(reason, str) and reason:
        return reason
    return f"edge_inference_http_{resp.status_code}"


async def run_inference(frame: np.ndarray, cfg: StreamConfig) -> dict:
    """Send frame to edge-inference service, tagged with the stream's own field/crop."""
    import cv2

    success, encoded = cv2.imencode(".jpg", frame)  # MED-VIDEO-01
    if not success:
        return {"error": "encode_failed"}

    files = {"file": ("frame.jpg", encoded.tobytes(), "image/jpeg")}
    # edge /v1/inference/pest-detect يتوقّع حقول Form مسطّحة (لا json متداخل) + توكن الخدمة.
    # field_id/crop من إعداد البثّ نفسه: كان يُرسَل field_id="stream" وcrop="wheat" ثابتَين
    # فتردّ المنصّة 404 على الحقل وتُعيد الحافة المحاولة بلا نهاية. بثّ بلا حقل ⇒ لا
    # field_id ⇒ الحافة تكشف ولا تُزامِن؛ ومحصولٌ غير معروف لا يُرسَل.
    data = {
        "confidence_threshold": "0.6",
        "return_image": "false",
    }
    field_id = _bound_field_id(cfg.field_id)
    headers = {"X-Agent-Token": os.getenv("SAHOOL_AGENT_TOKEN", "")}
    if field_id is not None:
        data["field_id"] = field_id
        # The stream's tenant was bound from the verified JWT at creation (routers/streams.py).
        headers.update(_edge_tenant_headers(str(cfg.tenant_id)))
    if cfg.crop:
        data["crop"] = cfg.crop

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{EDGE_INFERENCE_URL}/v1/inference/pest-detect",
                data=data,
                files=files,
                headers=headers,
            )
            if resp.status_code in (401, 403):
                # فشل مصادقة/تفويض الخدمة — لا نبتلعه بصمت كنجاح
                logger.warning(
                    "Edge inference auth failed: status=%s body=%s",
                    resp.status_code,
                    resp.text[:200],
                )
                return {"error": f"auth_failed:{resp.status_code}"}
            if resp.status_code != 200:
                reason = _edge_refusal(resp)
                level = logging.WARNING if resp.status_code >= 500 else logging.INFO
                logger.log(level, "Edge inference gave no result: %s", reason)
                return {"error": reason}
            return resp.json()
    except Exception as e:
        logger.warning("Inference call failed: %s", type(e).__name__)
        return {"error": "edge_inference_unavailable"}


_PROXY_EXISTS = "__exists__"


def _usable_proxy_key(stream_id: str, status_code: int, body: object) -> str | None:
    """مفتاح وكيل addStreamProxy المقبول، أو ``_PROXY_EXISTS``، أو None إن رُفض.

    ``code == 0`` ⇒ مفتاح ``data.key``. رفضُ «already exists» لا يُعاد استخدامه كما هو:
    الوكيل القائم قد يسحب مصدراً آخر (مستأجراً آخر أعاد استخدام المعرّف) — فيُعاد للمستدعي
    ``_PROXY_EXISTS`` ليزيله ويُنشئه بعنوان هذا البثّ. أيّ رفضٍ آخر ⇒ None (RTSP مباشر)."""
    if status_code != 200:
        return None
    accepted, _code, msg = api_verdict(body)
    if accepted:
        data = body.get("data") if isinstance(body, dict) else None
        key = data.get("key") if isinstance(data, dict) else None
        return str(key) if key else f"__defaultVhost__/live/{stream_id}"
    if "already exists" in str(msg or "").lower():
        return _PROXY_EXISTS
    return None


async def _open_zlm_proxy(client: httpx.AsyncClient, stream_id: str, rtsp_url: str) -> str | None:
    """يفتح وكيل ZLMediaKit لهذا البثّ بعنوانه هو. وكيلٌ قائمٌ بالمعرّف نفسه لا تتبّعه هذه
    العمليّة (STREAMS في الذاكرة) فهو يتيم من تشغيلٍ سابق ⇒ يُزال ثمّ يُعاد إنشاؤه مرّةً
    واحدة؛ فلا يُستعمل أبداً مصدرٌ لم يطلبه هذا البثّ."""
    base = ZLMEDIA_API_URL.rstrip("/")
    params = _zlmedia_params(vhost="__defaultVhost__", app="live", stream=stream_id, url=rtsp_url)
    r = await client.post(f"{base}/index/api/addStreamProxy", json=params)
    key = _usable_proxy_key(stream_id, r.status_code, r.json() if r.status_code == 200 else None)
    if key != _PROXY_EXISTS:
        return key
    stale = f"__defaultVhost__/live/{stream_id}"
    d = await client.post(f"{base}/index/api/delStreamProxy", json=_zlmedia_params(key=stale))
    if d.status_code != 200 or not api_verdict(d.json())[0]:
        return None
    r = await client.post(f"{base}/index/api/addStreamProxy", json=params)
    key = _usable_proxy_key(stream_id, r.status_code, r.json() if r.status_code == 200 else None)
    return None if key == _PROXY_EXISTS else key


# ══════════════════════════════════════════════════════════════
# Stream Processing Loop
# ══════════════════════════════════════════════════════════════
async def process_stream_loop(stream_id: str):
    state = STREAMS[stream_id]
    cfg = state.config

    # Determine source
    source = stream_source(cfg)
    if source is None:
        logger.error(f"[{stream_id}] No source configured; nothing is captured")
        state.status = "error"
        return
    if cfg.rtsp_url and cfg.rtsp_url.startswith("rtsp://"):
        # If ZLMediaKit proxy available, use HTTP-FLV instead of raw RTSP
        try:
            async with httpx.AsyncClient(timeout=10.0) as c:
                key = await _open_zlm_proxy(c, stream_id, cfg.rtsp_url)
                if key:
                    state.zlm_proxy_key = key
                    source = f"{ZLMEDIA_API_URL.rstrip('/')}/live/{stream_id}.live.flv"
                    logger.info(f"[{stream_id}] ZLMediaKit proxy active: {source}")
        except Exception as e:  # noqa: BLE001
            logger.debug("ZLMediaKit proxy تعذّر [%s]: %s", stream_id, type(e).__name__)

    state.status = "active"
    last_detection_time = 0.0

    while state.status == "active":
        try:
            # The media server's address is ours; the camera's is asked before each opening.
            allowed = state.zlm_proxy_key or await asyncio.to_thread(_source_still_allowed, source)
            frame = await async_capture(source) if allowed else None
            if frame is None:
                state.error_count += 1
                if state.error_count > 10:
                    logger.error(f"[{stream_id}] Too many capture failures, stopping")
                    await state.close_proxy(
                        ZLMediaKitClient(ZLMEDIA_API_URL, ZLMEDIAKIT_API_SECRET)
                    )
                    state.status = "error"
                    break
                await asyncio.sleep(5)
                continue

            state.error_count = 0
            state.frame_count += 1
            state.keep_frame(frame)

            now = time.time()
            if cfg.ai_enabled and (now - last_detection_time) >= cfg.detection_interval_sec:
                result = await run_inference(frame, cfg)
                state.last_detection = result
                state.last_detection_at = state.last_frame_at
                last_detection_time = now

                # Publish alert via MQTT only for what the edge itself deems alert-worthy
                high_conf = _alertable_detections(result)
                if high_conf:
                    await publish_alert(cfg, high_conf)

            await asyncio.sleep(FRAME_INTERVAL_SEC)

        except asyncio.CancelledError:
            state.status = "inactive"
            break
        except Exception as e:
            logger.error(f"[{stream_id}] Loop error: {e}")
            await asyncio.sleep(5)

    logger.info(f"[{stream_id}] Stream loop ended")


def _alertable_detections(result: dict) -> list:
    """Detections that may raise a pest alert — the edge's policy, not a second copy of it.

    DATA-02 (audit 2026-12-05): edge-inference keeps out-of-crop-scope detections listed
    (``crop_scope="out_of_scope"``) but builds ``alert_ar`` only from in-scope ones. This loop
    re-selected by ``confidence > 0.8`` alone and republished e.g. a wheat pest on a coffee
    field over MQTT. Now: no ``alert_ar`` from the edge ⇒ no alert (fail-closed, also for an
    older edge without the field); otherwise only in-scope detections above the threshold.
    """
    if not result.get("alert_ar"):
        return []
    return [
        d
        for d in result.get("detections", [])
        # Above 1 is not a degree: an older edge may still send it, the platform refuses it.
        if d.get("crop_scope") != "out_of_scope" and 0.8 < float(d.get("confidence", 0) or 0) <= 1
    ]


async def publish_alert(cfg: StreamConfig, detections: list):
    """Publish pest alert to MQTT broker (FastBee)."""
    if _mqtt_disabled():
        logger.debug("MQTT معطّل — تخطّي نشر تنبيه الآفة")
        return
    try:
        topic = f"sahool/tenant/{cfg.tenant_id}/alerts/pest"
        payload = json.dumps(
            {
                "stream_id": cfg.stream_id,
                "field_id": cfg.field_id,
                "detections": detections,
                "timestamp": datetime.now(UTC).isoformat(),
            },
            ensure_ascii=False,
        )
        from aiomqtt import Client as MQTTClient  # ثقيل — داخل الدالّة كي لا يكسر الوحدة بلا وسيط

        host, port = _parse_mqtt_broker_url(MQTT_BROKER_URL)
        async with MQTTClient(host, port=port, **_mqtt_auth_kwargs()) as client:
            await client.publish(topic, payload, qos=1)
    except Exception as e:
        logger.warning(f"MQTT publish failed: {e}")


# ══════════════════════════════════════════════════════════════
# Lifespan
# ══════════════════════════════════════════════════════════════
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🎥 Video Processor starting — RTSP/HTTP/USB ready")
    yield
    # Cleanup
    for _sid, state in list(STREAMS.items()):
        state.status = "inactive"
        if state.task:
            state.task.cancel()
    logger.info("🎥 Video Processor stopped")


# HIGH-VIDEO-01 FIX: JWT authentication
_v_bearer = _Bearer(auto_error=False)
# المُصدِرون الداخليّون المسموح بهم — يُفرَض بعد فكّ التوكن (تدقيق B: iss لم يُفحَص).
_ALLOWED_ISS = {"sahool-auth", "sahool-platform"}

# تحصين الإنتاج (fail-closed، تماثُل مع auth/المنصّة): RS256 إلزاميّ — HS256 سرّ متماثل
# مشترَك لا يُنهي shared trust domain (أيّ خدمة تحمله تُزوّر توكناً). في الإنتاج بلا
# JWT_PUBLIC_KEY نرفض الإقلاع ما لم يُعطَّل صراحةً (مهرب ترحيل SAHOOL_ALLOW_HS256_IN_PROD=1).
if (
    not os.getenv("JWT_PUBLIC_KEY", "").strip()
    and os.getenv("SAHOOL_ENV", "development").strip().lower() == "production"
    and os.getenv("SAHOOL_ALLOW_HS256_IN_PROD", "").strip().lower()
    not in {"1", "true", "yes", "on"}
):
    raise RuntimeError(
        "RS256 مطلوب في الإنتاج: اضبط JWT_PUBLIC_KEY (HS256 لا يُنهي shared trust domain). "
        "للترحيل المؤقّت فقط: SAHOOL_ALLOW_HS256_IN_PROD=1."
    )


async def _get_current_user(creds: _Creds = Depends(_v_bearer)) -> dict:
    """Verify JWT and return user payload."""
    if not creds:
        raise HTTPException(401, "Authentication required")
    try:
        _v_pub = os.getenv("JWT_PUBLIC_KEY", "")
        # المفتاحُ الفارغ يُرفَض في المُفكِّك المشترك: python-jose (أُزيل) كان يقبل توكناً
        # موقَّعاً بمفتاح HMAC فارغ حين يغيب JWT_SECRET (JWT-DECODE-OUTSIDE-SHARED-SECURITY-01).
        payload = decode_access_token(
            creds.credentials,
            _v_pub or os.getenv("JWT_SECRET", ""),
            algorithm="RS256" if _v_pub else "HS256",
            claim_semantics="python-jose",
            site="video-processor:_get_current_user",
        )
    except _v_JE as e:
        raise HTTPException(401, "Invalid token") from e
    # تدقيق B: افرض المُصدِر بعد فكّ ناجح — مُصدِر مجهول ⇒ 401 كتوكن غير صالح.
    if payload.get("iss") not in _ALLOWED_ISS:
        raise HTTPException(401, "Invalid token")
    return payload


def _token_tenant(user: dict) -> str:
    """مستأجِر الرمز الموثوق: من مطالبة tenant_id في الـJWT المُتحقَّق منه فقط
    (لا من جسم الطلب). فارغ ⇒ يُعامَل كعدم تطابق (fail-closed)."""
    return str(user.get("tenant_id", "") or "")


def _assert_stream_tenant(state: StreamState, user: dict) -> None:
    """يمنع IDOR عبر المستأجرين: مالك بثّ ⇒ مستأجِر الرمز فقط. 404 عند عدم
    التطابق (لا 403) كي لا يُكشَف وجود الـstream عبر المستأجرين.

    لا تجاوز admin شامل (أُزيل): دور 'admin' هو admin **مستأجِر واحد** ويبقى محصوراً
    في مستأجِره. الوصول العابر للمستأجرين المشروع يمرّ حصراً عبر آليّة break-glass
    الصريحة (migrations/v90_break_glass.sql) على مستوى المنصّة — لا عبر اختصار دور
    هنا. fail-closed: مستأجِر رمز فارغ/مفقود ⇒ لا يطابق أيّ بثّ مملوك ⇒ 404."""
    token_tenant = _token_tenant(user)
    if not token_tenant or str(state.config.tenant_id) != token_tenant:
        raise HTTPException(404, "Stream not found")


# from shared.helpers import get_current_user
app = FastAPI(title="SAHOOL Video Processor", version="9.1.0", lifespan=lifespan)


# ══════════════════════════════════════════════════════════════
# API Endpoints
# ══════════════════════════════════════════════════════════════
class CreateStreamRequest(BaseModel):
    # يدخل نصُّه في روابط خادم الوسائط وأوامره: «?» في المعرّف كان يفتح بثَّ مستأجِرٍ آخر.
    stream_id: str = Field(
        default_factory=lambda: f"stream_{uuid.uuid4().hex[:12]}",
        pattern=r"^[A-Za-z0-9_-]{1,64}$",
    )  # MED-VIDEO-03
    rtsp_url: str | None = None
    http_url: str | None = None
    usb_index: int | None = Field(default=None, ge=0, le=USB_INDEX_MAX)
    field_id: str = "unknown"
    tenant_id: str = "default"
    ai_enabled: bool = True
    ai_model: ServedModel = "pest_yolov8"
    crop: str | None = Field(
        default=None, pattern="^(wheat|barley|maize|sorghum|millet|rice|potato|tomato|coffee)$"
    )
    detection_interval_sec: int = 5

    @field_validator("rtsp_url", "http_url")
    @classmethod
    def _check_source(cls, v: str | None) -> str | None:
        # حارس SSRF: يُرفض الرابط الخطر بـ422 قبل تمريره لـZLMediaKit/cv2.VideoCapture
        if v:
            _validate_stream_source(v)
        return v


# ══════════════════════════════════════════════════════════════
# تسجيل الراوترات (تفكيك main.py إلى routers/ — سلوك محفوظ)
# يُستدعى في النهاية بعد app وكلّ التبعيّات المشتركة كي تُحلّ الاستيرادات الدائريّة
# (وحدات routers تستورد رموزاً من main عبر main.X).
# ══════════════════════════════════════════════════════════════
# التشغيل المباشر (python main.py): routers تستورد «main» فتُنفَّذ الوحدة ثانيةً بحالةٍ
# منفصلة (STREAMS/app) ما لم تُشارِك هذه الوحدة نفسها — نمط soil-service (SOIL-01).
if __name__ == "__main__":
    sys.modules["main"] = sys.modules[__name__]

from router_registry import register_routers  # noqa: E402

register_routers(app)

# إعادة تصدير معالِجات البثّ المنقولة إلى routers/streams.py لتُتاح للاختبارات السلوكيّة
# عبر فضاء main (ربط اسم فقط — لا تسجيل مسار ثانٍ؛ التسجيل يتمّ عبر register_routers).
# نمط soil #570 — يصمد لاختبارات عزل المستأجِر التي تستدعي main.create_stream/stop_stream.
from routers.streams import (  # noqa: E402, F401
    create_stream,
    get_stream,
    list_streams,
    record_start,
    record_stop,
    snapshot,
    snapshot_zlm,
    stop_stream,
)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
