"""`OUTBOX-RELAY-MARKS-SENT-WITHOUT-JETSTREAM-ACK-01` — شواهدُ عقد التسليم.

**العطلُ مقيسٌ لا مفترَض** (stack معزول، 2026-09-20): حدثٌ نُشِر إلى subject لا يغطّيه
أيُّ stream صار صفُّه `sent` بـ`last_error=NULL` ومحاولةً `published` — **ولم تُخزَّن
الرسالة**. أي أنّ `sent` كانت تعني «سُلِّمت إلى المقبس» لا «صارت دائمة».

**والسببُ موضعُ سطرٍ واحد:** الناشرُ المحقون في `_start_outbox_worker` كان
`_NATS_CONN.publish` — **Core NATS**: إطلاقٌ بلا إقرار ينجح ما دام الاتّصالُ قائماً،
وُجِد دفقٌ أم لا.

**وهذه الشواهدُ لا تُعيد فحصَ `OutboxWorker`** — بنيتُه سليمةٌ أصلاً (ينشر ثمّ يَسِم
داخل معاملة، والاستثناءُ يُعيد الصفَّ `pending/failed`). تحرس **الخاصّيّةَ** التي كان
العطلُ يخرقها: أنّ الوسمَ `sent` يلزمه **إقرارُ تخزين**، وأنّ غيابَه يُبقي الحدثَ
قابلاً لإعادة التسليم بخطأ مكتوب — لا أن يُبتلَع صامتاً.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "services" / "sahool-platform" / "api" / "main.py"
EVENT_BUS = ROOT / "services" / "sahool-platform" / "api" / "event_bus.py"
BROKER = ROOT / "shared" / "broker_url.py"


def _event_bus():
    """يُستورَد **عضواً في حزمته** لا بمسارٍ مفرد.

    `event_bus.py` يحمل `from .feature_registry import is_enabled`، فتحميلُه بمسارٍ
    مفرد يرفع `ImportError` — وهو عطلُ **مِرقاة** لا عطلُ شيفرة. وابتلاعُه بـ`skip`
    كان سيُنتِج شاهداً يُقرأ ضماناً وهو لا يعمل، فيُسجَّل تغطيةً لا يملكها.
    """
    platform = (ROOT / "services" / "sahool-platform").as_posix()
    if platform not in sys.path:
        sys.path.insert(0, platform)
    import importlib

    return importlib.import_module("api.event_bus")


# ── الخاصّيّة الأولى: الناشرُ المحقون يمرّ بـJetStream ويشترط الإقرار ──────────────


def _bootstrap() -> str:
    """جسمُ `_start_outbox_worker` وحدَه — لا نصُّ الملفّ كلُّه.

    مسحُ الملفّ كاملاً كان يلتقط أيَّ ذكرٍ عابرٍ في تعليق، وهو
    `SCANNER-COUNTS-A-PATH-LITERAL-AS-A-USAGE-01` المُسجَّل في هذا المستودع.
    """
    source = MAIN.read_text(encoding="utf-8")
    return source[
        source.index("async def _start_outbox_worker") : source.index(
            "async def _stop_outbox_worker"
        )
    ]


def _publisher_factory() -> str:
    """جسمُ `make_jetstream_publisher` في `shared/broker_url.py` — موضعُه القانونيّ.

    **اختارته بوّابتان لا الراحة:** `main.py` بلا هامشِ أسطر، و`api/event_bus.py`
    **مسارٌ مجمَّد خلف GATE-01** يحتاج تفويضَ مالكٍ لمرّةٍ واحدة. وهذا الملفُّ ينصّ
    على أنّ شؤون الوسيط «تُكتَب مرّةً واحدة هنا».
    """
    source = BROKER.read_text(encoding="utf-8")
    return source[source.index("def make_jetstream_publisher") :]


def test_the_injected_publisher_is_not_core_nats_fire_and_forget():
    """**counterexample الخطوة ⑤ بعينه، مقروءاً من المصدر.**

    `nats_conn.publish` ينجح بلا دفق. فوجودُه ناشراً للصندوق الصادر **هو** العطل،
    لا عَرَضٌ له. ويُفحَص **الموضعان**: مُهيّئ التطبيق الذي يحقن، ومصنعُ الناشر الذي
    يملك العقد — فلا يعود أحدُهما إلى Core NATS بينما الآخرُ يبدو سليماً.
    """
    bootstrap, factory = _bootstrap(), _publisher_factory()

    assert "_NATS_CONN.publish(" not in bootstrap, (
        "ناشرُ الصندوق الصادر عاد إلى Core NATS — إطلاقٌ بلا إقرار، "
        "فيصير `sent` يعني «سُلِّم إلى المقبس» لا «صار دائماً»."
    )
    assert "make_jetstream_publisher(" in bootstrap, "المُهيّئ لا يحقن الناشرَ المُقِرّ"
    # والعقدُ لا يعود إلى المسار المجمَّد: تعديلُه يحتاج تفويضَ GATE-01، فسكناه هناك
    # يجعل كلَّ لمسةٍ لاحقةٍ له تحتاج قرارَ مالك.
    assert "make_jetstream_publisher" not in EVENT_BUS.read_text(encoding="utf-8"), (
        "عقدُ النشر عاد إلى `event_bus.py` المجمَّد خلف GATE-01"
    )
    assert "nats_conn.publish(" not in factory, "المصنعُ نفسُه يُطلِق بلا إقرار"
    assert ".jetstream()" in factory, "لا سياقَ JetStream في مصنع الناشر"
    assert "await jetstream.publish(" in factory, "النشرُ لا يمرّ بـJetStream"


def test_the_publisher_refuses_an_acknowledgement_that_proves_nothing():
    """إقرارٌ بلا تسلسلٍ ليس إقراراً — وبدونه يعود `sent` يعني «لم يُرفَع استثناء».

    وعميلٌ يُرجِع `None` (أو إقراراً فارغاً) يجعل `await` ينجح صامتاً، فيمرّ الوسم.
    """
    factory = _publisher_factory()
    assert "JETSTREAM_PUBACK_MISSING" in factory, "لا يُفحَص الإقرارُ بعد النشر"
    assert "ack is None" in factory


# ── الخاصّيّة الثانية: غيابُ الإقرار يُبقي الحدثَ معلَّقاً بخطأ مكتوب ──────────────


class _Conn:
    """اتّصالٌ صغيرٌ يسجّل ما نُفِّذ — لا محاكاةُ قاعدةٍ بل رصدُ الجُمَل الصادرة."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.args: list[tuple] = []

    async def execute(self, sql: str, *args):
        self.statements.append(" ".join(sql.split()))
        self.args.append(args)
        # وسمُ asyncpg يُقرَأ الآن: الإنهاءُ بـCAS على `claim_token` يفحص عددَ الصفوف
        # المتأثّرة ليعرف أفقد الإجارةَ أم لا. الرجوعُ بـNone كان يُسقِط الشيفرةَ في
        # مسار الاستثناء فتُقرَأ «لم تُوسَم» — عطلٌ في الرصّاد يُقرَأ عطلاً في المرصود.
        return "UPDATE 1"

    async def fetchval(self, sql: str, *args):
        """فحصُ سبق المطالبة (`event_already_claimed`) — قراءةٌ أُضيفت مع فصل النشر.

        هنا **لم يُطالَب** الحدثُ بعد، فالمسارُ المقيس هو النشرُ ثمّ الوسم — وهو
        بالضبط ما يقصده هذا الشاهد. لو أعاد True لانقلب الاختبار إلى قياس مسار
        التخطّي وهو أخضرُ بسببٍ آخر.
        """
        return False

    def transaction(self):
        conn = self

        class _Txn:
            async def __aenter__(self_inner):
                return conn

            async def __aexit__(self_inner, *exc):
                return False

        return _Txn()


@pytest.mark.asyncio
async def test_a_publisher_without_an_ack_never_lets_a_row_reach_sent(monkeypatch):
    """**الخاصّيّةُ التي خرقها العطل، مقيسةً على الشيفرة لا موصوفة.**

    ناشرٌ يرفع (كما يفعل `NoStreamResponseError` حين لا يغطّي المسارَ دفق) يجب أن
    يُخرِج الصفَّ من `sent` كلّيّاً: `pending/failed` بـ`last_error` ومحاولةً فاشلة.
    """
    bus = _event_bus()
    monkeypatch.setattr(bus, "claim_event", _always_claims, raising=False)

    async def _refusing_publish(subject: str, payload: bytes, msg_id: str | None = None) -> None:
        raise RuntimeError("nats: no response from stream")

    worker = bus.OutboxWorker(pool=None, nats_publish_fn=_refusing_publish)
    conn = _Conn()
    await worker._send_one(conn, _row())

    joined = " | ".join(conn.statements)
    assert "SET status = 'sent'" not in joined, "وُسِم `sent` بلا إقرارِ تخزين — وهو العطلُ بعينه"
    assert "last_error = $2" in joined, "سقط الخطأُ فلا يُقرأ سببُ عدم التسليم"
    assert any("delivery" in s.lower() or "attempt" in s.lower() for s in conn.statements)


@pytest.mark.asyncio
async def test_a_publisher_with_an_ack_does_mark_sent(monkeypatch):
    """**الشاهدُ الإيجابيّ: العلاجُ المشروع يمرّ.**

    بلا هذا يصير الشرطُ «بوّابةً لا تُغلَق بعملٍ صحيح» — أي لا يمكن لحدثٍ أن يُسلَّم
    أبداً، وهو عطلٌ آخرُ بثوب التشديد.
    """
    bus = _event_bus()
    monkeypatch.setattr(bus, "claim_event", _always_claims, raising=False)

    async def _acking_publish(subject: str, payload: bytes, msg_id: str | None = None) -> None:
        return None  # نجاحٌ بلا استثناء = إقرارٌ تمّ فحصُه في الناشر نفسِه

    worker = bus.OutboxWorker(pool=None, nats_publish_fn=_acking_publish)
    conn = _Conn()
    await worker._send_one(conn, _row())

    joined = " | ".join(conn.statements)
    assert "SET status = 'sent'" in joined, "حدثٌ مُقَرٌّ لم يُوسَم — البوّابةُ لا تُغلَق بعملٍ صحيح"


# ── الخاصّيّة الثالثة (C-19): إعادةُ تسليمِ الصفّ نفسِه تحمل معرّفَ الرسالة نفسَه ──────


class _RecordingJetStream:
    """سياقُ JetStream يسجّل كلّ نشرٍ ويُعيد PubAck — بديلُ وسيطٍ لا بديلُ قاعدة."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []

    async def publish(self, *args, **kwargs):
        from types import SimpleNamespace

        self.calls.append((args, kwargs))
        return SimpleNamespace(stream="sahool", seq=len(self.calls), duplicate=len(self.calls) > 1)


class _NatsConn:
    def __init__(self, js: _RecordingJetStream) -> None:
        self._js = js

    def jetstream(self) -> _RecordingJetStream:
        return self._js


@pytest.mark.asyncio
async def test_a_redelivered_outbox_row_carries_the_same_jetstream_msg_id(monkeypatch):
    """**C-19 مقيساً على المُرحِّل لا على الناشر وحدَه.**

    #1431 أضاف ``msg_id`` إلى ``make_jetstream_publisher`` ولم يمرّره المُرحِّل، فكان كلُّ
    نشرٍ بلا ``Nats-Msg-Id`` ولا تستطيع نافذةُ تكرار JetStream إسقاطَ النسخة الثانية.
    هنا الصفُّ نفسُه يُنشَر مرّتين عبر الناشر الحقيقيّ (تعطّلٌ بين PubAck وTX-2 يُبقيه
    غيرَ موسوم فيُعاد التقاطُه)، وصفٌّ ثانٍ للحدث نفسِه — والثلاثةُ تحمل ``event_id``.
    """
    from shared.broker_url import make_jetstream_publisher

    bus = _event_bus()
    monkeypatch.setattr(bus, "claim_event", _always_claims, raising=False)
    js = _RecordingJetStream()
    worker = bus.OutboxWorker(pool=None, nats_publish_fn=make_jetstream_publisher(_NatsConn(js)))
    row = _row()

    await worker._send_one(_Conn(), row)
    await worker._send_one(_Conn(), dict(row, retry_count=1))
    await worker._send_one(_Conn(), dict(row, outbox_id=2))

    assert len(js.calls) == 3
    headers = [kwargs.get("headers") or {} for _args, kwargs in js.calls]
    # OUTBOX-EVENT-INTEGRITY-01: the relay now also sends its trace headers; the identity
    # header is the one this test is about, and it must be the event id on every attempt.
    assert [h.get("Nats-Msg-Id") for h in headers] == [str(row["event_id"])] * 3, (
        "المُرحِّل ينشر بلا معرّفٍ ثابت — إعادةُ التسليم تُخزَّن مرّتين في JetStream"
    )


# ── مِرقاةٌ صغيرة ────────────────────────────────────────────────────────────────


async def _always_claims(conn, event_id):
    return True


def _row() -> dict:
    from datetime import UTC, datetime
    from uuid import uuid4

    return {
        "outbox_id": 1,
        "event_id": uuid4(),
        "event_type": "soil.observation.recorded",
        "entity_type": "observation",
        "entity_id": uuid4(),
        "tenant_id": uuid4(),
        "payload": {"value": 1},
        "occurred_at": datetime.now(UTC),
        "retry_count": 0,
        "nats_subject": "sahool.events.soil.observation.recorded",
    }


def _phase_reply(monkeypatch, **fields):
    import json
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(MAIN.parents[1]))
    from api import phase_runtime_workers as workers

    payload = {"stream": workers.STREAM_NAME, "seq": 7, **fields}
    return workers, SimpleNamespace(
        subject="asked", headers=None, data=json.dumps(payload).encode()
    )


_INVALID_SEQUENCES = [-1, 0, True, False, 1.0, "7", "bad", [1], {"n": 1}, None, 2**64]


@pytest.mark.parametrize("seq", _INVALID_SEQUENCES)
def test_phase_puback_requires_a_positive_uint64(monkeypatch, seq):
    workers, answer = _phase_reply(monkeypatch, seq=seq)
    with pytest.raises(workers.EventNotStoredError):
        workers._require_stored(answer, "asked")


@pytest.mark.parametrize(
    "error",
    [
        {},
        [],
        False,
        0,
        "",
        None,
        {"code": True, "err_code": 10054},
        {"code": "400", "err_code": 10097},
        {"code": 400, "err_code": 10054.0},
        {"code": 503, "err_code": 10054},
        {"code": 401, "err_code": 10097},
    ],
)
def test_malformed_refusal_neither_confirms_nor_exhausts_the_event(monkeypatch, error):
    from shared.broker_url import broker_unavailable

    workers, answer = _phase_reply(monkeypatch, error=error)
    with pytest.raises(workers.EventNotStoredError) as held:
        workers._require_stored(answer, "asked")
    assert broker_unavailable(held.value)


@pytest.mark.parametrize("seq", [1, 2**64 - 1])
def test_duplicate_phase_puback_is_still_a_success(monkeypatch, seq):
    workers, answer = _phase_reply(monkeypatch, seq=seq, duplicate=True)
    assert workers._require_stored(answer, "asked") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("seq", _INVALID_SEQUENCES)
async def test_shared_publisher_checks_sequence_before_confirming(seq):
    from types import SimpleNamespace

    from shared.broker_url import make_jetstream_publisher

    class InvalidSequence(_RecordingJetStream):
        async def publish(self, *args, **kwargs):
            return SimpleNamespace(stream="sahool", seq=seq, duplicate=True)

    publish = make_jetstream_publisher(_NatsConn(InvalidSequence()))
    with pytest.raises(RuntimeError, match="JETSTREAM_PUBACK_MISSING"):
        await publish("sahool.events.x", b"{}", msg_id="original")


@pytest.mark.parametrize("extra", [b'"seq":0,', b'"stream":"other",'])
def test_phase_puback_cannot_overwrite_earlier_fields(monkeypatch, extra):
    workers, answer = _phase_reply(monkeypatch)
    answer.data = b"{" + extra + answer.data[1:]
    with pytest.raises(workers.EventNotStoredError):
        workers._require_stored(answer, "asked")


@pytest.mark.parametrize(
    "data",
    [
        b'{"seq": 7}',  # stored, but nobody says where
        b'{"stream": null, "seq": 7}',
        b"[" * 200_000,  # too deep to read
        b'{"error": {"code": 400.0, "err_code": 10054, "description": "x"}}',
    ],
)
def test_an_answer_that_names_no_store_and_no_fault_leaves_the_event_waiting(monkeypatch, data):
    """Neither published nor a try spent: only the stream may say either."""
    from shared.broker_url import broker_unavailable

    workers, answer = _phase_reply(monkeypatch)
    answer.data = data
    with pytest.raises(workers.EventNotStoredError) as held:
        workers._require_stored(answer, "asked")
    assert broker_unavailable(held.value)


@pytest.mark.parametrize("more", [{"domain": "hub"}, {"domain": "hub", "val": "3", "batch": "b"}])
def test_an_answer_that_says_more_than_we_ask_is_still_a_store(monkeypatch, more):
    """A broker in a domain, or a newer one, adds fields of its own."""
    workers, answer = _phase_reply(monkeypatch, **more)
    assert workers._require_stored(answer, "asked") is None


@pytest.mark.parametrize("err_code", [10077, 10109, 10169])
def test_a_stream_that_is_full_or_sealed_is_no_fault_of_the_event(monkeypatch, err_code):
    workers, answer = _phase_reply(monkeypatch, error={"code": 400, "err_code": err_code})
    with pytest.raises(workers.EventNotStoredError):
        workers._require_stored(answer, "asked")


def test_the_name_of_the_stream_is_taken_as_written(monkeypatch):
    workers, answer = _phase_reply(monkeypatch)
    answer.data = answer.data.replace(
        workers.STREAM_NAME.encode(), workers.STREAM_NAME.swapcase().encode()
    )
    with pytest.raises(workers.EventNotStoredError, match="nats_stored_elsewhere"):
        workers._require_stored(answer, "asked")
