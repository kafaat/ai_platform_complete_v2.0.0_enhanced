"""routers/streams.py — إدارة بثوث الفيديو (Streams)
======================================================================
شريحة من تفكيك ``main.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ).

نُقلت المُعالِجات حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ المسارات/المخرجات/
المصادقة مطابقة. التبعيّات المشتركة (الحالة/المساعِدات/النماذج) تبقى في ``main``
وتُشار إليها عبر ``main.X``. ``register_routers(app)`` يضمّ هذا الراوتر بلا prefix.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from weakref import WeakValueDictionary

import main
from fastapi import APIRouter, Depends, HTTPException
from stream_events import build_stream_event, emit_stream_event
from stream_registry import StreamRegistry
from zlmedia_client import ZLMediaKitClient

router = APIRouter()

# ── سجلّ البثوث النشِط + عميل ZLMediaKit (حالة على مستوى الوحدة) ──────────
# سجلّ في الذاكرة معزول بالمستأجِر يواكب STREAMS (الأخير يحمل StreamState الثقيل
# لحلقة الالتقاط؛ هذا السجلّ الخفيف يخدم عقود اللقطة/التسجيل/الأحداث). خيطيّ الأمان.
registry = StreamRegistry()


def _client() -> ZLMediaKitClient:
    """يبني عميل ZLMediaKit من إعداد main الحاليّ (يعيد استخدام الرابط/السرّ).

    دالّة كي يقرأ الإعداد الطازج ويسهل استبداله في الاختبار (monkeypatch)."""
    return ZLMediaKitClient(base_url=main.ZLMEDIA_API_URL, secret=main.ZLMEDIAKIT_API_SECRET)


# خادم الوسائط لا يعرف إلّا المعرّف، والمعرّف قد يصير لبثٍّ آخر: أمرُ تسجيلٍ واحد لكلّ معرّف في
# الوقت الواحد، فلا يتقاطع أمرُ البثّ الجديد مع أمرٍ قديم لم يُجَب بعد.
_record_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _picture_age_allowed(created_at: str) -> int:
    """خادم الوسائط يحفظ الصورة بالمعرّف: ما التُقط قبل هذا البثّ قد يكون لكاميرا مستأجِرٍ آخر."""
    try:
        age = (datetime.now(UTC) - datetime.fromisoformat(created_at)).total_seconds()
    except (TypeError, ValueError):
        return 0
    return max(0, min(10, int(age) - 1))


def _assert_registry_tenant(entry, user: dict) -> None:
    """عزل المستأجرين لقيود السجلّ: 404 إن غاب القيد أو اختلف المستأجِر
    (لا 403 — كي لا يُكشَف وجود البثّ عبر المستأجرين). fail-closed مطابق
    لـ``main._assert_stream_tenant``."""
    token_tenant = main._token_tenant(user)
    if entry is None or not token_tenant or str(entry.tenant_id) != token_tenant:
        raise HTTPException(404, "Stream not found")


@router.post("/v1/streams")
async def create_stream(
    req: main.CreateStreamRequest, user: dict = Depends(main._get_current_user)
):
    # عزل المستأجرين: tenant_id يُشتقّ من مطالبة الرمز المُتحقَّق منه — لا يُوثَق به
    # من جسم الطلب أبداً (مثل raster/soil: الملكيّة تُربَط بالرمز عند الإنشاء).
    token_tenant = main._token_tenant(user)
    if not token_tenant:
        # fail-closed: رمز بلا مستأجِر لا يستطيع امتلاك بثّ.
        raise HTTPException(403, "Token has no tenant_id")
    body = req.model_dump()
    body_tenant = str(body.get("tenant_id", "") or "")
    # رفض tenant_id متعارض في الجسم (لا تجاوز صامت) — وإلّا اربط بمستأجِر الرمز.
    if body_tenant and body_tenant != "default" and body_tenant != token_tenant:
        raise HTTPException(403, "tenant_id mismatch: body must not override token tenant")
    body["tenant_id"] = token_tenant  # الربط الموثوق
    source = main.stream_source(req)
    if source is None:  # لا تُفتَح كاميرا لم يُسمِّها أحد (كانت USB 0 ضمناً)
        raise HTTPException(422, "A stream needs a source: rtsp_url, http_url or usb_index")

    # W0-07 (scout-1): a bound field must belong to the token's tenant, or the edge would sync
    # this stream's detections into another tenant's field. Checked before anything is created.
    bound_field = main._bound_field_id(req.field_id)
    if bound_field is not None:
        await main.assert_field_in_tenant(bound_field, token_tenant)

    # Decided together with the insertion below, with no await between them.
    if req.stream_id in main.STREAMS:
        raise HTTPException(409, "Stream already exists")
    running = [s for s in main.STREAMS.values() if s.holds_slot]
    if len(running) >= main.MAX_CONCURRENT_STREAMS:
        raise HTTPException(503, "Max concurrent streams reached")
    mine = sum(str(s.config.tenant_id) == token_tenant for s in running)
    if mine >= main.MAX_STREAMS_PER_TENANT:
        raise HTTPException(429, "Max concurrent streams of this tenant reached")
    dropped = None
    if len(main.STREAMS) >= main.MAX_CONCURRENT_STREAMS:
        # Failed streams stay listed until the room is needed; then the oldest one goes.
        failed = next(sid for sid, s in main.STREAMS.items() if not s.holds_slot)
        main.STREAMS.pop(failed)
        dropped = registry.update_state(failed, "stopped", last_event="stream.stopped")
        registry.remove(failed)

    cfg = main.StreamConfig(**body)
    state = main.StreamState(cfg)
    main.STREAMS[req.stream_id] = state
    state.task = asyncio.create_task(main.process_stream_loop(req.stream_id))

    now = _now()
    # قيّد البثّ في السجلّ الخفيف وابثّ حدث البدء (best-effort — لا يُسقِط الإنشاء).
    entry = registry.register(
        stream_id=req.stream_id,
        tenant_id=token_tenant,
        source_url=f"usb:{source}" if isinstance(source, int) else source,
        created_at=now,
        state="pending",
        last_event="stream.started",
    )
    if dropped is not None:
        await emit_stream_event(build_stream_event("stream.stopped", dropped, ts=now))
    started = build_stream_event("stream.started", entry, ts=now)
    await emit_stream_event(started)

    # The capture URL stays private to StreamState/registry. Never echo RTSP
    # userinfo or URI query credentials in the HTTP response or event transport.
    return {
        "stream_id": req.stream_id,
        "status": "starting",
        "source_type": started["source_type"],
    }


@router.delete("/v1/streams/{stream_id}")
async def stop_stream(stream_id: str, user: dict = Depends(main._get_current_user)):
    # عزل المستأجرين: لا تُزِل البثّ من الذاكرة قبل إثبات ملكيّة مستأجِر الرمز.
    # كان pop() قبل _assert_stream_tenant يسمح لمستأجِر آخر بإيقاف/حذف بثّ لا يملكه
    # عبر معرفة stream_id فقط. الفشل الآن 404 ويبقى بثّ المالك سليماً.
    state = main.STREAMS.get(stream_id)
    if not state:
        raise HTTPException(404, "Stream not found")
    main._assert_stream_tenant(state, user)
    if state.stopping:  # its deletion must not run after the id is given to another stream
        raise HTTPException(404, "Stream not found")
    state.stopping = True
    state.status = "inactive"
    if state.task:
        state.task.cancel()
    # أزِل وكيل ZLMediaKit الذي أنشأه البثّ: بقاؤه يُبقي سحب الكاميرا قائماً، ويجعل
    # إعادة إنشاء المعرّف نفسه تُرفَض «already exists» (fail-soft: العميل لا يرفع).
    # ويبقى معرّفه محجوزاً حتى ينتهي الحذف، وإلّا أصاب الحذفُ وكيلَ بثٍّ جديد بالمعرّف نفسه.
    try:
        await state.close_proxy(_client())
    finally:
        state.stopping = False  # a stop that was cut short may be asked for again
    main.STREAMS.pop(stream_id)
    # زامِن السجلّ الخفيف وابثّ حدث الإيقاف (best-effort).
    entry = registry.update_state(stream_id, "stopped", last_event="stream.stopped")
    registry.remove(stream_id)
    if entry is not None:
        await emit_stream_event(build_stream_event("stream.stopped", entry, ts=_now()))
    return {"stream_id": stream_id, "status": "stopped"}


@router.get("/v1/streams/{stream_id}")
async def get_stream(stream_id: str, user: dict = Depends(main._get_current_user)):
    state = main.STREAMS.get(stream_id)
    if not state:
        raise HTTPException(404, "Stream not found")
    # تقييد بالمستأجِر: المنفذ كان بلا مصادقة ويُرجِع rtsp_url (قد يحوي اعتماد كاميرا)
    main._assert_stream_tenant(state, user)
    # لا نُسرّب اعتماد الكاميرا (rtsp/http URL قد يحوي user:pass) في ردّ الحالة.
    cfg = state.config.model_dump()
    cfg.pop("rtsp_url", None)
    cfg.pop("http_url", None)
    return {
        "stream_id": stream_id,
        "status": state.status,
        "frame_count": state.frame_count,
        "last_frame_at": state.last_frame_at,
        "last_detection": state.last_detection,
        "last_detection_at": state.last_detection_at,
        "config": cfg,
        "source_configured": main.stream_source(state.config) is not None,
    }


@router.get("/v1/streams")
async def list_streams(user: dict = Depends(main._get_current_user)):
    # تقييد بالمستأجِر: كلّ مستأجِر يرى بثوثه فقط. لا تجاوز admin شامل (أُزيل):
    # admin المستأجِر محصور في مستأجِره؛ العبور المشروع عبر break-glass فقط.
    # fail-closed: رمز بلا مستأجِر ⇒ لا شيء (tid فارغ لا يطابق أيّ بثّ مملوك).
    tid = main._token_tenant(user)
    return {
        "streams": [
            {
                "stream_id": sid,
                "status": s.status,
                "frame_count": s.frame_count,
                "source_configured": main.stream_source(s.config) is not None,
                "source_type": "rtsp"
                if s.config.rtsp_url
                else ("http" if s.config.http_url else "usb"),
            }
            for sid, s in main.STREAMS.items()
            if tid and str(s.config.tenant_id) == tid
        ],
        "max_streams": main.MAX_CONCURRENT_STREAMS,
        "max_streams_per_tenant": main.MAX_STREAMS_PER_TENANT,
    }


@router.post("/v1/streams/{stream_id}/snapshot")
async def snapshot(
    stream_id: str,
    allow_stale: bool = False,
    user: dict = Depends(main._get_current_user),
):
    """آخر إطارٍ مُلتقَط، ووقتُ التقاطه وحالُ مصدره في الترويسات.

    إطارٌ لم يعد يمثّل ما تراه الكاميرا الآن ⇒ 409، ويُعطى كصورةٍ سابقة بـ``allow_stale=true``."""
    state = main.STREAMS.get(stream_id)
    if not state or state.last_frame is None:
        raise HTTPException(404, "No frame available")
    # تقييد بالمستأجِر: كان بلا مصادقة ويُرجِع لقطة كاميرا حيّة لأيّ طالب
    main._assert_stream_tenant(state, user)
    age = state.frame_age_sec
    facts = {
        "X-Frame-Captured-At": state.last_frame_at.isoformat()
        if state.last_frame_at
        else "unknown",
        "X-Frame-Age-Seconds": "unknown" if age is None else str(round(age)),
        "X-Frame-Stale": "false" if state.frame_is_current else "true",
        "X-Stream-Status": state.status,
        "X-Capture-Failures": str(state.error_count),
    }
    if not state.frame_is_current and not allow_stale:
        raise HTTPException(409, "The last frame is stale; allow_stale=true returns it", facts)
    import cv2

    success2, buf = cv2.imencode(".jpg", state.last_frame)  # MED-VIDEO-01
    from fastapi.responses import Response

    return Response(content=buf.tobytes(), media_type="image/jpeg", headers=facts)


# ══════════════════════════════════════════════════════════════
# لقطة ZLMediaKit + تسجيل (عقود العميل + السجلّ الخفيف + الأحداث)
# ══════════════════════════════════════════════════════════════
@router.get("/v1/streams/{stream_id}/snapshot")
async def snapshot_zlm(stream_id: str, user: dict = Depends(main._get_current_user)):
    """لقطة عبر ZLMediaKit (getSnap). 404 إن كان البثّ مجهولاً في السجلّ.

    (نظير POST /v1/streams/{stream_id}/snapshot الذي يُرجِع آخر إطار مُلتقَط محليّاً؛
    هذا يستدعي خادم الوسائط.)
    """
    entry = registry.get(stream_id)
    _assert_registry_tenant(entry, user)
    # النداء متزامن (httpx.Client) — نُشغّله في خيط كي لا نحجب حلقة الأحداث.
    result = await asyncio.to_thread(
        _client().snapshot, stream_id, max_age_sec=_picture_age_allowed(entry.created_at)
    )
    if not registry.is_current(entry):  # الصورة قد تكون لكاميرا البثّ الذي أخذ المعرّف
        raise HTTPException(404, "Stream not found")
    content = result.get("content")
    if result.get("ok") and content:
        from fastapi.responses import Response

        capture = main.STREAMS.get(stream_id)
        return Response(
            content=content,
            media_type=result.get("content_type") or "image/jpeg",
            # getSnap لا يقول متى التُقطت الصورة، وقد يعيد صورةً محفوظة عمرُها ``expire_sec``.
            headers={
                "X-Frame-Captured-At": "unknown",
                "X-Stream-Status": capture.status if capture else "unknown",
            },
        )
    # فشل ليّن: نُعيد الميتاداتا (لا نرفع) كي يقرّر العميل.
    return {"stream_id": stream_id, "snapshot": result}


async def _record(stream_id: str, user: dict, *, start: bool) -> dict:
    """أمرُ تسجيلٍ لبثٍّ بعينه: جوابٌ يصل بعد انتهائه لا يمسّ البثَّ الذي أخذ معرّفه ⇒ 404.

    404 لا 409: قد يكون المعرّف صار لمستأجِرٍ آخر، ولا يُكشَف ذلك."""
    entry = registry.get(stream_id)
    _assert_registry_tenant(entry, user)
    # بلا قطع: طلبٌ أُلغي في منتصفه لا يترك تسجيلاً بدأ بلا قيد ولا إيقاف (كحذف الوكيل).
    return await asyncio.shield(_run_record(entry, start=start))


async def _run_record(entry, *, start: bool) -> dict:
    stream_id = entry.stream_id
    lock = _record_locks.setdefault(stream_id, asyncio.Lock())
    async with lock:
        if not registry.is_current(entry):  # انتهى أثناء انتظار الأمر السابق
            raise HTTPException(404, "Stream not found")
        client = _client()
        call = client.start_record if start else client.stop_record
        result = await asyncio.to_thread(call, stream_id)
        ok = bool(result.get("ok"))
        if not ok:
            state, kind = "error", "stream.error"
        elif start:
            state, kind = "recording", "recording.started"
        else:
            state, kind = "live", "recording.stopped"
        updated = registry.update_state(
            stream_id, state, last_event=kind, generation=entry.generation
        )
        if updated is None:
            # قُبِل البدء (أو لم يُعرَف جوابه) لبثٍّ انتهى: ما يُسجَّل بالمعرّف لم يطلبه أحد.
            if start and (ok or "status_code" not in result):
                stopped = await asyncio.to_thread(client.stop_record, stream_id)
                if not stopped.get("ok"):
                    main.logger.warning(
                        "[%s] recording started for an ended stream; its stop was not confirmed",
                        stream_id,
                    )
            raise HTTPException(404, "Stream not found")
        event = build_stream_event(kind, updated, ts=_now())
    await emit_stream_event(event)
    return {"stream_id": stream_id, "state": state, "ok": ok, "result": result}


@router.post("/v1/streams/{stream_id}/record/start")
async def record_start(stream_id: str, user: dict = Depends(main._get_current_user)):
    """يبدأ تسجيل البثّ عبر ZLMediaKit ويحدّث السجلّ + يبثّ الحدث.

    نجاح ⇒ الحالة ``recording`` + ``recording.started``؛ فشل العميل ⇒ ``error`` +
    ``stream.error`` (fail-soft: لا نرفع على 4xx/5xx من خادم الوسائط)."""
    return await _record(stream_id, user, start=True)


@router.post("/v1/streams/{stream_id}/record/stop")
async def record_stop(stream_id: str, user: dict = Depends(main._get_current_user)):
    """يوقف تسجيل البثّ عبر ZLMediaKit ويحدّث السجلّ + يبثّ الحدث.

    نجاح ⇒ الحالة ``live`` + ``recording.stopped``؛ فشل العميل ⇒ ``error`` +
    ``stream.error`` (fail-soft)."""
    return await _record(stream_id, user, start=False)
