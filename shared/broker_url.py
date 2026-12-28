"""عنوانُ الوسيط يُطبَع مُنقَّى من الاعتماد — `NATS-BROKER-HAS-NO-AUTHENTICATION-…-01`.

**لمَ وُجِد هذا الملفّ:** إغلاقُ فتحةِ الوسيط المفتوح وضع الاعتمادَ **داخل**
`NATS_URL` — وهي القناةُ الوحيدة التي تبلغ كلَّ عميلٍ في هذه الشجرة بلا تعديل
`phase_runtime_workers.py` (ينادي ``nats.connect(nats_url)`` بلا وسائطِ اعتماد،
وتعديلُه ممنوعٌ بقرار المالك). فالعلاجُ فتح عطلاً ثانياً بيده: سطران يطبعان العنوان
في السجلّ (`main.py` عند بدء OutboxWorker · `irrigation_dispatch_relay_worker.py`
عند الاتّصال)، فكانا سيُسرِّبان كلمةَ المرور إلى سجلّاتٍ تُجمَع وتُشحَن.

**وهذا صنفٌ مقيسٌ لا متخيَّل:** «العلاجُ الظاهر يفتح عطلاً في مكانٍ آخر» — نفسُ
الصنف الذي أوجب إعلانَ المُنتِجين في حزمة الاعتماد. فالتنقيةُ تُكتَب **مرّةً واحدة**
هنا: نسختان في ملفَّين تتّفقان اليوم وتنحرفان غداً، وهو ما يقيسه هذا المستودع مراراً.

**حدُّ صدقٍ مُعلَن:** هذا يُنقّي ما **نطبعه نحن**. ولا يمنع مكتبةً أخرى أو أثرَ
استثناءٍ من طباعة العنوان الخام، ولا يُغني عن عدم تسجيل الأسرار أصلاً.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

#: ما يحلّ محلّ الاعتماد في المخرَج. صريحٌ لا نجومٌ مبهمة: القارئُ يجب أن يعرف أنّ
#: هناك اعتماداً حُذِف، لا أن يظنّ العنوانَ بلا اعتماد فيطارد عطلاً غير موجود.
PLACEHOLDER = "***:***"

#: ترويسةُ إزالةِ التكرار في JetStream (``nats.js.api.Header.MSG_ID``) — نصّاً هنا كي
#: لا يُستورَد العميلُ عند تحميل هذا الملفّ للتنقية وحدها.
MSG_ID_HEADER = "Nats-Msg-Id"


def redact_broker_url(url: str | None) -> str:
    """يُعيد العنوانَ بلا اسمِ مستخدمٍ ولا كلمةِ مرور — صالحاً للطباعة.

    ``nats://u:p@host:4222`` ⇒ ``nats://***:***@host:4222``.
    والعنوانُ بلا اعتماد يعود كما هو، فلا يُقلِق قارئَه بتنقيةٍ لم تقع.
    """
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:  # عنوانٌ مشوَّه — لا يُطبَع خاماً على كلّ حال
        return "<عنوانٌ غيرُ صالح>"
    if not parts.netloc or "@" not in parts.netloc:
        return url
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(
        (parts.scheme, f"{PLACEHOLDER}@{host}", parts.path, parts.query, parts.fragment)
    )


#: OUTBOX-EVENT-INTEGRITY-01 — failures that say "the broker is not reachable now", not "this
#: event cannot be published". Matched by class name along the MRO so this module never imports
#: the client: nats-py's connection/timeout family, and JetStream answering "no responder" or
#: 503 while it starts after a restart. Everything else (a payload over max_payload, a bad
#: subject, a missing PubAck, an encoding error) is about the event and keeps counting toward
#: the dead letter.
BROKER_UNAVAILABLE_ERRORS: frozenset[str] = frozenset(
    {
        "ConnectionClosedError",
        "ConnectionDrainingError",
        "ConnectionReconnectingError",
        "NoServersError",
        "StaleConnectionError",
        "UnexpectedEOF",
        "OutboundBufferLimitError",
        "FlushTimeoutError",
        "NoRespondersError",
        "NoStreamResponseError",
        "ServiceUnavailableError",
    }
)


def broker_unavailable(exc: BaseException) -> bool:
    """True when ``exc`` means the broker is down or unreachable, not that the event is bad.

    A relay must not spend an event's attempts on an outage: with five attempts and a doubling
    backoff from 2 s, a broker down for about a minute used to dead-letter every held event.
    Timeouts and OS-level connection errors (``TimeoutError``, ``ConnectionError``; nats-py's
    ``TimeoutError`` derives from both ``OSError`` and ``TimeoutError``) are outages too.
    """
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return True
    return any(klass.__name__ in BROKER_UNAVAILABLE_ERRORS for klass in type(exc).__mro__)


class InvalidEventSubjectError(ValueError):
    """The subject is not an event subject (``is_event_subject``): no correct stream takes it.

    The event's own fault, whatever state the broker is in, so it counts toward the dead letter.
    """


class SubjectNotCoveredError(RuntimeError):
    """This valid event subject does not go into the live ``sahool`` stream now.

    Either the stream answered and excludes it, or another stream acknowledged the publish. A
    topology fault, not the event's: the declared stream takes every event subject, so the live
    one has been narrowed or replaced. The relay holds that subject's rows for as long as it
    lasts and spends no attempt; the rest flows (ADR-0050 section 6).
    """


class SubjectUnconfirmedError(SubjectNotCoveredError):
    """``sahool`` excluded this subject when last asked, and its description cannot be read now.

    Not an outage: the other subjects may be fine. Nor a reason to hold it for good, since the
    stream may have been corrected meanwhile: the relay tries one such subject at a time by
    publishing, and the acknowledgement decides (ADR-0050 section 6).
    """


def is_event_subject(subject: str) -> bool:
    """Is ``subject`` one an event may be published on (pure)?

    Exactly: a literal NATS subject inside ``sahool.events.>`` (``PLATFORM_EVENT_SUBJECT``, which
    the declared stream covers and the platform's credential may publish). Literal means at least
    one token after ``sahool.events``, no empty token, no whitespace or control character, and no
    ``*`` or ``>`` token. Every type ``emit_event`` accepts since v318 gives such a subject.
    """
    from shared.nats_stream_contract import PLATFORM_EVENT_SUBJECT, _subject_covered

    tokens = subject.split(".")
    literal = all(t and t not in ("*", ">") and t.isprintable() and " " not in t for t in tokens)
    return literal and _subject_covered([PLATFORM_EVENT_SUBJECT], subject)


#: How long the relay waits for the stream's own description before calling it "no answer".
STREAM_INFO_TIMEOUT_SECONDS = 2.0


async def _subject_coverage(jetstream: Any, subject: str) -> bool | None:
    """Do the subjects of the ``sahool`` stream include ``subject``? ``None`` = cannot say.

    Only the stream itself is asked (``STREAM.INFO.sahool``: the one stream call the platform's
    credential may make in ``nats/nats.conf``; STREAM.NAMES and STREAM.LIST are denied and only
    time out). ``False`` needs that stream to exist and to exclude the subject. A missing stream,
    whatever other streams exist, a timeout, a denied call or any other error is ``None``: an
    outage of the topology, so the event is held and nothing is dead-lettered.
    """
    from shared.nats_stream_contract import STREAM_NAME, _subject_covered

    try:
        info = await asyncio.wait_for(
            jetstream.stream_info(STREAM_NAME), timeout=STREAM_INFO_TIMEOUT_SECONDS
        )
        subjects = list(info.config.subjects or [])
    except Exception as exc:  # noqa: BLE001 — no usable answer: hold, never judge the event
        logger.warning("stream %s gave no description: %s", STREAM_NAME, type(exc).__name__)
        return None
    return _subject_covered(subjects, subject) if subjects else None


class _StreamMemory:
    """A JetStream context that remembers the subjects ``sahool`` last said it takes.

    An uncovered subject is expensive to discover by publishing: as soon as anyone subscribes to
    ``sahool.events.>`` the broker has a responder to offer, sends no "no response", and the
    publish waits out its whole timeout (5 s). Remembering the description makes that cost once
    per narrowing, not once per subject and per check.

    The memory can be out of date, and the stream may never describe itself again (the credential
    lost ``STREAM.INFO``). Then an acknowledgement outweighs it, subject by subject.
    """

    def __init__(self, context: Any) -> None:
        self._context = context
        #: empty until the stream has described itself: nothing is excluded without an answer.
        self.subjects: list[str] = []
        #: acknowledged by ``sahool`` since then, though the description excludes them.
        self.acknowledged: set[str] = set()
        #: the last question was answered with "no such stream".
        self.missing = False
        #: the last question got no answer: do not wait for one again before each publish.
        self.silent = False

    async def publish(self, subject: str, payload: bytes, **options: Any) -> Any:
        return await self._context.publish(subject, payload, **options)

    async def stream_info(self, name: str) -> Any:
        try:
            info = await self._context.stream_info(name)
        except BaseException as exc:  # a timeout reaches this as a cancellation
            self.missing = any(k.__name__ == "NotFoundError" for k in type(exc).__mro__)
            self.silent = not self.missing
            if self.missing:
                self._learn([])
            raise
        self.missing = self.silent = False
        self._learn(list(info.config.subjects or []))
        return info

    def _learn(self, subjects: list[str]) -> None:
        self.subjects = subjects
        self.acknowledged.clear()

    def excluded(self, subject: str) -> bool:
        from shared.nats_stream_contract import _subject_covered

        if not self.subjects or subject in self.acknowledged:
            return False
        return not _subject_covered(self.subjects, subject)

    def stored(self, subject: str) -> None:
        if self.excluded(subject):
            self.acknowledged.add(subject)


def _may_be_uncovered(exc: BaseException) -> bool:
    """A publish outcome that an uncovered subject also produces: no responder, or silence.

    NATS drops a publish the credential may not make without telling the publisher, so an
    uncovered subject outside its permissions ends as a timeout, not as "no response".
    """
    if type(exc).__name__ == "NoStreamResponseError":
        return True
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError))


def valid_puback_sequence(seq: object) -> bool:
    """JetStream assigns positive uint64 sequences. JSON true is not sequence 1."""
    return type(seq) is int and 0 < seq < 2**64


def make_jetstream_publisher(nats_conn):
    """ناشرٌ **مُقِرّ** للصندوق الصادر — `OUTBOX-RELAY-MARKS-SENT-WITHOUT-JETSTREAM-ACK-01`.

    **العطلُ مقيسٌ على stack معزول:** حدثٌ نُشِر إلى موضعٍ لا يغطّيه أيُّ دفق صار صفُّه
    `sent` بـ`last_error=NULL` ومحاولةً `published` — **ولم تُخزَّن الرسالة**. والسببُ
    أنّ الناشرَ المحقون كان `nats_conn.publish`: **Core NATS**، إطلاقٌ بلا إقرار ينجح
    ما دام الاتّصالُ قائماً، وُجِد دفقٌ أم لا. فـ`sent` كانت تعني «سُلِّمت إلى المقبس»
    لا «صارت دائمة». وأُعيد الـcounterexample حيّاً على JetStream:
    `docs/evidence/outbox_jetstream_ack_live_certification.json`.

    **والعلاجُ ليس في `OutboxWorker`:** بنيتُه سليمة — ينشر ثمّ يَسِم داخل معاملة، وأيُّ
    استثناءٍ يُعيد الصفَّ `pending/failed` بـ`last_error` ومحاولةً فاشلة. فالمسارُ الصحيح
    كان **موجوداً ومعطَّلاً** لأنّ الناشرَ لا يفشل أبداً. و`js.publish` ينتظر `PubAck`
    ويرفع `NoStreamResponseError` حين لا يغطّي الموضعَ دفقٌ، فيسلك المسارَ القائم —
    **الإصلاح يُفعِّل حارساً موجوداً بدل أن يضيف ثانياً.**

    **وموضعُها هنا اختارته بوّابتان لا الراحة:** `main.py` محدودٌ بميزانيّة أسطرٍ حاجبة
    (٢٥٥٣، بلا هامش)، و`api/event_bus.py` **مسارٌ مجمَّد خلف GATE-01** — وتفويضُه
    قرارُ مالكٍ لمرّةٍ واحدة، لا يُنتزَع لأجل نقلِ دالّة. وهذا الملفُّ هو الموضعُ
    القانونيُّ لشؤون الوسيط بنصّه أعلاه: «تُكتَب مرّةً واحدة هنا». فالبوّابتان دلّتا
    على الموضع الصحيح بدل أن تُعطَّلا.

    **ومعرّفُ رسالةٍ ثابت (C-19):** ``msg_id`` الاختياريّ يُرسَل ترويسةَ ``Nats-Msg-Id``.
    بدونه، انهيارٌ بعد ``PubAck`` وقبل وسمِ الصفّ ``sent`` يُعيد نشرَ الحدث برسالةٍ لا
    تعرفها نافذةُ التكرار في JetStream فتُخزَّن مرّتين. ومُعرِّفُ الحدث (``event_id``)
    ثابتٌ عبر المحاولات، فتُسقِط النافذةُ الإعادةَ ويعود الإقرارُ ``duplicate`` بتسلسلِ
    الأصل. **حدُّ صدقٍ مُعلَن:** النافذةُ محدودةُ الزمن (``duplicate_window`` للدفق)،
    فإعادةٌ بعدها تُخزَّن ثانيةً — والضمانةُ تبقى **at-least-once** يحسمها كلُّ مستهلكٍ
    بإيصالاته هو (لا مستهلكَ يقرأ ``processed_events``؛ يكتبه الـrelay لنفسه). هذا يُقلِّص
    التكرارَ ولا يدّعي exactly-once.
    والمُنادي بلا ``msg_id`` يبقى سلوكُه كما كان: لا ترويسةَ تُرسَل أصلاً.

    **The acknowledgement must name the ``sahool`` stream.** Another stream that captures the
    subject (``sahool`` narrowed or gone) answers with a perfectly good PubAck of its own; the
    event is not in ``sahool``, so it is not delivered. The declared topology has no mirror or
    source feeding ``sahool``, so an upstream stream's name is refused too: its ack does not say
    that the copy arrived. A stream that mirrors or
    sources *from* ``sahool`` never acknowledges a publish and changes nothing here.

    ``publish.uncovered(subjects)`` answers, with one request whatever their number, which of
    them the stream says it does not take now: all of them when there is no such stream, ``None``
    when it gave no answer. The relay asks it before it tries a held subject again. Without an
    answer it may call ``publish.try_anyway(subject)``: the next publish of that subject goes out
    although the last description excludes it.
    """
    from shared.nats_stream_contract import STREAM_NAME

    jetstream = _StreamMemory(nats_conn.jetstream())

    async def uncovered(subjects: list[str]) -> frozenset[str] | None:
        if not subjects or await _subject_coverage(jetstream, subjects[0]) is None:
            return frozenset(subjects) if subjects and jetstream.missing else None
        return frozenset(s for s in subjects if jetstream.excluded(s))

    regardless: set[str] = set()

    def unconfirmed(subject: str) -> SubjectUnconfirmedError:
        return SubjectUnconfirmedError(
            f"SUBJECT_UNCONFIRMED: the sahool stream did not take {subject} when last asked, and "
            "its description cannot be read now"
        )

    async def publish(
        subject: str,
        payload: bytes,
        msg_id: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        if not is_event_subject(subject):
            raise InvalidEventSubjectError(f"SUBJECT_INVALID: {subject!r} is not an event subject")
        # OUTBOX-EVENT-INTEGRITY-01: the relay's trace headers (correlation, causation,
        # schema version) travel with the message; ``msg_id`` always wins the Msg-Id slot.
        merged = {k: str(v) for k, v in (headers or {}).items() if v is not None}
        if msg_id:
            merged[MSG_ID_HEADER] = str(msg_id)
        if subject in regardless:
            regardless.discard(subject)
        elif jetstream.excluded(subject):
            # Known from the last description, so ask again (milliseconds) before publishing. A
            # stream that did not answer last time is asked by the relay alone, at its own pace.
            covered = None if jetstream.silent else await _subject_coverage(jetstream, subject)
            if covered is False:
                raise SubjectNotCoveredError(
                    f"SUBJECT_NOT_COVERED: the sahool stream does not take {subject}"
                )
            if covered is None and jetstream.excluded(subject):
                raise unconfirmed(subject)
        try:
            if merged:
                ack = await jetstream.publish(subject, payload, headers=merged)
            else:
                ack = await jetstream.publish(subject, payload)
        except Exception as exc:
            # No PubAck is either the broker or its stream being away (everything waits) or a
            # stream that does not take this subject (only its events wait). Ask the stream which;
            # if it cannot say, its last description does, for a subject that one excluded.
            if _may_be_uncovered(exc) and jetstream.silent and jetstream.excluded(subject):
                raise unconfirmed(subject) from exc
            if _may_be_uncovered(exc) and await _subject_coverage(jetstream, subject) is False:
                raise SubjectNotCoveredError(
                    f"SUBJECT_NOT_COVERED: the sahool stream does not take {subject}"
                ) from exc
            if _may_be_uncovered(exc) and jetstream.excluded(subject):
                raise unconfirmed(subject) from exc
            raise
        # حزامٌ ثانٍ: عميلٌ يُرجِع `None` أو إقراراً بلا تسلسلٍ لا يُثبِت دواماً — وبلا
        # هذا الشرط يعود `sent` يعني «لم يُرفَع استثناء» لا «خُزِّنت».
        if ack is None or not valid_puback_sequence(getattr(ack, "seq", None)):
            raise RuntimeError(
                f"JETSTREAM_PUBACK_MISSING: {subject} — نُشِر بلا إقرارِ تخزين، فلا يُوسَم الحدثُ `sent`."
            )
        taken_by = getattr(ack, "stream", None)
        if taken_by != STREAM_NAME:
            # Learn what sahool takes now, so the batch's other subjects are not copied into the
            # wrong stream as well; the relay publishes this one again only once sahool takes it.
            await _subject_coverage(jetstream, subject)
            raise SubjectNotCoveredError(
                f"SUBJECT_NOT_COVERED: stream {taken_by!r} took {subject}, not {STREAM_NAME}"
            )
        jetstream.stored(subject)

    publish.uncovered = uncovered  # type: ignore[attr-defined]
    publish.try_anyway = regardless.add  # type: ignore[attr-defined]
    return publish


# ─────────────── إقلاع relay الأحداث (outbox → NATS) بمهلة محدودة — R2 ───────────────
#
# العطل: ``nats.connect(max_reconnect_attempts=-1)`` لا يرفع أبداً على الاتّصال الأوّل
# (حلقة nats-py تُكرِّر بلا حدّ عند ``max_reconnect_attempts < 0``)، و``_lifespan`` في
# المنصّة ينتظره ⇒ إن غاب NATS لا يكتمل الإقلاع ولا تخدم المنصّة أيّ طلب.
#
# الإصلاح: محاولة أولى محدودة بـ``asyncio.wait_for``؛ فشلُها ⇒ إقلاع متدهور (الناشر معطّل،
# الأحداث تبقى في ``event_outbox`` الدائم) ومهمّة خلفيّة تُعيد المحاولة حتى تنجح. إعادة
# الاتّصال الأبديّة (``-1``) تبقى سلوكَ العميل **بعد** أوّل اتّصال ناجح فقط.
# الحالة تُعرَض على ``/readyz`` (``nats``) إضافةً لا تغيّر رمز الجاهزيّة: غياب الوسيط
# لا يُخرج المنصّة من الخدمة (الصندوق الصادر يحفظ الأحداث).
#
# **وموضعُه هنا للسبب نفسه الذي وضع ``make_jetstream_publisher`` أعلاه:** ``main.py``
# محدودٌ بميزانيّة أسطر، و``api/event_bus.py`` مجمَّدٌ خلف GATE-01، ووحدةٌ جديدة في
# المنصّة تكسر ميزانيّة وحداتها — وشؤونُ الوسيط تُكتَب مرّةً واحدة في هذا الملفّ.

logger = logging.getLogger(__name__)

INITIAL_CONNECT_TIMEOUT_ENV = "NATS_INITIAL_CONNECT_TIMEOUT_SECONDS"
RETRY_INTERVAL_ENV = "NATS_CONNECT_RETRY_SECONDS"
DEFAULT_INITIAL_CONNECT_TIMEOUT = 10.0
DEFAULT_RETRY_INTERVAL = 30.0

Connect = Callable[[], Awaitable[Any]]
OnConnected = Callable[[Any], Awaitable[None]]


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


class NatsRelayState:
    """حالة relay المنصّة كما تقرؤها ``/readyz``: disabled | degraded | up | reconnecting."""

    def __init__(self) -> None:
        self.conn: Any = None
        self.phase = "disabled"
        self.last_error: str | None = None
        self.retry_task: asyncio.Task | None = None

    @property
    def status(self) -> str:
        if self.conn is None:
            return self.phase
        return "up" if getattr(self.conn, "is_connected", True) else "reconnecting"

    async def reset(self) -> None:
        """يُلغي إعادة المحاولة الخلفيّة (قبل إيقاف العامل) ويُعيد الحالة إلى disabled."""
        task, self.retry_task = self.retry_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.conn, self.phase, self.last_error = None, "disabled", None


NATS_RELAY = NatsRelayState()


async def _connect_once(connect: Connect, on_connected: OnConnected, timeout_s: float) -> None:
    conn = await asyncio.wait_for(connect(), timeout=timeout_s)
    try:
        await on_connected(conn)
    except Exception:
        try:
            await conn.close()
        except Exception as close_err:  # noqa: BLE001 — الخطأ الأصليّ هو المُرفَع
            logger.debug("NATS close بعد فشل التهيئة: %s", type(close_err).__name__)
        raise
    NATS_RELAY.conn, NATS_RELAY.last_error = conn, None


async def _retry_until_connected(
    connect: Connect, on_connected: OnConnected, label: str, timeout_s: float, retry_s: float
) -> None:
    while True:
        await asyncio.sleep(retry_s)
        try:
            await _connect_once(connect, on_connected, timeout_s)
        except Exception as e:  # noqa: BLE001 — الوسيط ما زال غائباً: تبقى متدهورة وتُعيد
            NATS_RELAY.last_error = type(e).__name__
            logger.warning(
                "NATS %s ما زال غير متاح (%s) — إعادة بعد %ss", label, type(e).__name__, retry_s
            )
            continue
        logger.info("✓ NATS %s متاح بعد تدهور — relay الأحداث استُؤنف", label)
        return


async def start_relay(
    connect: Connect,
    on_connected: OnConnected,
    *,
    label: str,
    timeout_s: float | None = None,
    retry_s: float | None = None,
) -> bool:
    """محاولة أولى محدودة؛ فشلُها ⇒ متدهور + إعادة خلفيّة. يُرجِع: هل اتّصل الآن."""
    timeout_s = timeout_s or _env_seconds(
        INITIAL_CONNECT_TIMEOUT_ENV, DEFAULT_INITIAL_CONNECT_TIMEOUT
    )
    retry_s = retry_s or _env_seconds(RETRY_INTERVAL_ENV, DEFAULT_RETRY_INTERVAL)
    await NATS_RELAY.reset()
    NATS_RELAY.phase = "connecting"
    try:
        await _connect_once(connect, on_connected, timeout_s)
        return True
    except Exception as e:  # noqa: BLE001 — غياب NATS لا يحجب الإقلاع
        NATS_RELAY.phase, NATS_RELAY.last_error = "degraded", type(e).__name__
        logger.warning(
            "NATS %s غير متاح خلال %ss (%s) — إقلاع متدهور: الأحداث تبقى في outbox "
            "وإعادة المحاولة كلّ %ss في الخلفيّة",
            label,
            timeout_s,
            type(e).__name__,
            retry_s,
        )
    NATS_RELAY.retry_task = asyncio.create_task(
        _retry_until_connected(connect, on_connected, label, timeout_s, retry_s)
    )
    return False
