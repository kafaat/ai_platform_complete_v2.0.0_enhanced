"""
services/sahool-platform/api/event_bus.py — Reliable Event Emission

⚠ ملاحظة منهجيّة عن المستند الخارجي (Event Ingestion Gateway):
   المستند الخارجي اقترح:
       await write_to_postgis(event)
       await publish_event(event)   # NATS
       await enqueue_event(event)   # Redis

   هذا النمط له ٣ مشاكل حقيقيّة:
       ١. لو فشل NATS بعد write_to_postgis → divergence (DB له، NATS لا)
       ٢. لو فشل Redis بعد NATS → triple-write inconsistency
       ٣. asyncpg.connect() في كل call → connection leak

   الحلّ الصحيح (Outbox Pattern):
       INSERT events + INSERT outbox  (نفس الـtransaction → atomic)
                          ↓
                worker منفصل يقرأ outbox → NATS → mark sent

   النتيجة: at-least-once delivery مضمونة، لا divergence ممكن.

ما يفعله هذا الملف:
   ١. EventBus.emit() — يُدخِل event + outbox row في transaction واحد
   ٢. OutboxWorker — background task يقرأ outbox ويُرسل لـNATS
   ٣. helper functions للـcommon events (field.created, etc.)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager as _asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

from .feature_registry import is_enabled

if TYPE_CHECKING:
    import asyncpg

logger = logging.getLogger(__name__)


# ─── H2: علم نشر NATS (feature flag، default OFF) ──────────────────
# إطار «implemented-but-off-by-default»: الأحداث تُسجَّل دائماً في events+event_outbox
# (record_decision_only، ذرّيّ لا يُفقَد)؛ هذا العلم يحرس **تشغيل ناشر NATS فقط**
# (OutboxWorker → NATS). OFF (افتراضيّ) ⇒ لا يُشغَّل الناشر، الأحداث تبقى في outbox
# بصدق (publishers يتيمون آمنون). ON ⇒ يُشغَّل الناشر فيُسلّم (publish_event). ليس علم
# راوتر ⇒ خارج feature_registry.FEATURE_FLAGS. **ON env-unverified** (يحتاج NATS حيّاً).
NATS_PUBLISHERS_FLAG = "FEATURE_NATS_PUBLISHERS"


def nats_publishers_enabled() -> bool:
    """هل ناشرو NATS مُفعَّلون؟ default OFF — الأحداث تبقى في outbox (record_decision_only)."""
    return is_enabled(NATS_PUBLISHERS_FLAG, os.getenv(NATS_PUBLISHERS_FLAG))


# ─── Outbox retry backoff (pure) ────────────────────────────────

# أساس وسقف التراجع الأسّيّ (exponential backoff) للـoutbox. القيم module-level
# كي تتطابق دالّة بايثون النقيّة `outbox_backoff_seconds` مع بوّابة الزمن في SQL
# (انظر OutboxWorker._process_batch). تغييرهما هنا يغيّر السلوكين معاً.
OUTBOX_BACKOFF_BASE_SECONDS: float = 2.0
OUTBOX_BACKOFF_MAX_SECONDS: float = 3600.0  # سقف ساعة واحدة


def outbox_backoff_seconds(
    retry_count: int,
    base: float = OUTBOX_BACKOFF_BASE_SECONDS,
    cap: float = OUTBOX_BACKOFF_MAX_SECONDS,
) -> float:
    """تأخير التراجع الأسّيّ (بالثواني) قبل إعادة محاولة صفّ outbox فاشل.

    الصيغة: ``min(cap, base * 2**retry_count)`` — نقيّة، حتميّة، بلا آثار جانبيّة.

    ``retry_count`` هنا هو عدد المحاولات الفاشلة السابقة (العمود
    ``event_outbox.retry_count``). صفٌّ لم يُحاوَل بعد (retry_count=0) يحصل على
    أصغر تأخير = ``base`` ثانية، لكن البوّابة الزمنيّة في SELECT تتجاوزه عملياً
    عندما يكون ``last_attempt_at IS NULL`` (محاولة فوريّة، سلوك غير متغيّر).

    الجدول الافتراضيّ (base=2s, cap=3600s):
        retry_count=0 →    2s
        retry_count=1 →    4s
        retry_count=2 →    8s
        retry_count=3 →   16s
        retry_count=4 →   32s
        retry_count=5 →   64s
        ...
        retry_count=11 → 4096s → يُقصّ إلى 3600s (السقف)
    وكلّ ما بعده مُثبَّت عند 3600s (ساعة).
    """
    if retry_count < 0:
        retry_count = 0
    return min(cap, base * (2.0**retry_count))


def dead_letter_summary(rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    """يُشكّل ملخّص DLQ من صفوف خام (pure) — لا قاعدة بيانات، قابل للاختبار offline.

    ``rows`` صفوف الأحداث الميّتة (status='failed' AND retry_count>=max). يُرجع
    عدّاً + عيّنة (أوّل 50) مُشكَّلة بمفاتيح ثابتة، فيبقى تشكيل الخرج منفصلاً عن
    تنفيذ الـSQL ويمكن اختباره بلا خدمات.
    """
    rows = rows or []

    def _shape(r: dict[str, Any]) -> dict[str, Any]:
        last = r.get("last_attempt_at")
        return {
            "outbox_id": r.get("outbox_id"),
            "event_id": str(r["event_id"]) if r.get("event_id") is not None else None,
            "nats_subject": r.get("nats_subject"),
            "retry_count": r.get("retry_count"),
            "last_error": r.get("last_error"),
            "last_attempt_at": last.isoformat() if hasattr(last, "isoformat") else last,
        }

    return {
        "total": len(rows),
        "sample": [_shape(r) for r in rows[:50]],
    }


# ─── Outbox backlog signal (W3-01: /readyz + /metrics) ──────────

#: محاولاتُ صفّ outbox قبل أن يصير «ميّتاً» (DLQ) — القيمةُ الافتراضيّة لـOutboxWorker نفسها،
#: مسمّاةً هنا كي يَعُدّ مؤشّرُ التراكم الصفوفَ الميّتة بالحدّ الذي يستعمله العامل.
OUTBOX_MAX_RETRIES: int = 5

# ─── Event identity and trace on the wire (OUTBOX-EVENT-INTEGRITY-01) ──────────

#: Upper bound of the relay's pause while the broker is unreachable. The pause doubles from
#: the poll interval per consecutive outage batch and never exceeds this, so recovery is
#: noticed within this many seconds of the broker coming back.
OUTBOX_OUTAGE_PAUSE_MAX_SECONDS: float = 15.0

#: Header names the relay sets on every published event (besides ``Nats-Msg-Id`` =
#: ``event_id``, set by the publisher). Values are strings; an absent thread is omitted.
EVENT_HEADER_EVENT_ID = "Sahool-Event-Id"
EVENT_HEADER_SCHEMA_VERSION = "Sahool-Schema-Version"
EVENT_HEADER_CORRELATION_ID = "Sahool-Correlation-Id"
EVENT_HEADER_CAUSATION_ID = "Sahool-Causation-Id"

#: ``OutboxWorker._send_one`` outcomes the batch loop acts on.
OUTCOME_PUBLISHED = "published"
OUTCOME_SKIPPED = "skipped"
OUTCOME_BROKER_UNAVAILABLE = "broker_unavailable"
OUTCOME_SUBJECT_HELD = "subject_held"
OUTCOME_SUBJECT_UNCONFIRMED = "subject_unconfirmed"  # held too, but the stream did not answer

#: ``last_error`` prefix of a row held because the stream does not take its subject. The backlog
#: signal reads it back, so /readyz and /metrics see the hold whichever process relays.
SUBJECT_HOLD_REASON = "SUBJECT_NOT_COVERED"

#: How long that mark counts in the backlog signal. The relay renews it at every check that still
#: finds the subject excluded (at most ``OUTBOX_OUTAGE_PAUSE_MAX_SECONDS`` apart), so the number
#: stays while it is true. Once nobody can check (the broker down, the relay off) it is no longer
#: known and falls to 0 after this long; the outage has its own signals. Shorter than the 2 minutes
#: ``SahoolOutboxSubjectNotCovered`` waits, so an old mark alone never fires it.
OUTBOX_SUBJECT_HOLD_FRESH_SECONDS: float = 3 * OUTBOX_OUTAGE_PAUSE_MAX_SECONDS

#: Renews the mark on the first held row of each subject still excluded: one statement for all of
#: them, no attempt spent, and never a row that is leased or locked by someone else.
_OUTBOX_RENEW_HOLD_SQL = """
WITH first AS (
    SELECT DISTINCT ON (nats_subject) outbox_id FROM event_outbox
    WHERE status IN ('pending', 'failed') AND retry_count < $1
      AND nats_subject = ANY ($2::text[])
      AND (lease_until IS NULL OR lease_until <= NOW())
    ORDER BY nats_subject, outbox_id
), free AS (
    SELECT o.outbox_id FROM event_outbox o
    WHERE o.outbox_id IN (SELECT outbox_id FROM first)
      AND o.status IN ('pending', 'failed')
      AND (o.lease_until IS NULL OR o.lease_until <= NOW())
    ORDER BY o.outbox_id
    FOR UPDATE OF o SKIP LOCKED
)
UPDATE event_outbox o
SET last_attempt_at = NOW(),
    last_error = $3::text || ': the sahool stream does not take ' || o.nats_subject
FROM free WHERE o.outbox_id = free.outbox_id
"""


#: Serialises the claim transaction across relays (see ``OutboxWorker._process_batch``).
_OUTBOX_CLAIM_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('sahool.event_outbox.claim'))"

#: Bounds of the claim transaction, set locally in it (milliseconds). The claim must be
#: serialised to keep order, so a relay that hangs inside it would stop every other one; the
#: server ends such a session after the idle bound and the lock goes with it. A statement of
#: the claim is bounded too, generously (300k held rows take about 3 s without v318). A relay
#: waits for the lock a little longer than the idle bound, then gives its turn up and polls
#: again, so it never sits on a pooled connection. JIT is off for the claim: the planner prices
#: the events lookup of a missing key for every held row, and compiling the statement then costs
#: ten times what running it does (30k held rows: 0.65 s with JIT, 0.05 s without).
OUTBOX_CLAIM_IDLE_TIMEOUT_MS = 5_000
OUTBOX_CLAIM_STATEMENT_TIMEOUT_MS = 30_000
OUTBOX_CLAIM_LOCK_TIMEOUT_MS = 10_000

_OUTBOX_CLAIM_BOUNDS_SQL = """
SELECT set_config('idle_in_transaction_session_timeout', $1::text, true),
       set_config('statement_timeout', $2::text, true),
       set_config('lock_timeout', $3::text, true),
       set_config('jit', 'off', true)
"""

#: Rows a claim round may find locked by a foreign session before it gives the turn up: each
#: round leaves those aggregates out and looks at the next ready rows.
OUTBOX_CLAIM_ROUNDS = 5


def _is_lock_timeout(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == "55P03"


def _outbox_claim_sql(keyed: bool, skip_aggregates: bool) -> str:
    """The claim (pure): which rows may this relay take now, oldest first?

    $1 attempts limit, $2 batch size, $3/$4 backoff cap/base, $5 aggregates left out, $6 subjects
    on hold: their rows are not ready, so they and what follows them in their aggregates wait,
    and they take no place in the batch.
    One output row per candidate; ``missing`` > 0 means it, or an earlier row of its aggregate,
    could not be locked, so it is not taken.
    """
    from_events = "e.tenant_id::text || ':' || e.entity_type || ':' || e.entity_id"
    if keyed:
        # NULL only for a row written by an emitter that did not know the column (in flight
        # while v318 was applied, or between v18 and v318 of a manifest re-run): the same key
        # is computed from events, for those rows only.
        key = (
            f"COALESCE(o.aggregate_key, (SELECT {from_events} FROM events e "  # noqa: S608
            "WHERE e.event_id = o.event_id), 'outbox:' || o.outbox_id::text)"
        )
        joined = ""
    else:
        key = from_events
        joined = "JOIN events e ON e.event_id = o.event_id"
    left_out = f"AND NOT ({key} = ANY ($5::text[]))" if skip_aggregates else "AND $5::text[] = '{}'"
    return f"""
        WITH held AS (
            SELECT o.outbox_id, {key} AS aggregate,
                   (o.last_attempt_at IS NULL
                    OR o.last_attempt_at <= NOW() - make_interval(
                           secs => LEAST($3::float8, $4::float8 * power(2, o.retry_count))))
                   AND (o.lease_until IS NULL OR o.lease_until <= NOW())
                   AND NOT (o.nats_subject = ANY ($6::text[])) AS ready
            FROM event_outbox o {joined}
            WHERE o.status IN ('pending', 'failed') AND o.retry_count < $1 {left_out}
        ), prefix AS (
            SELECT outbox_id, aggregate,
                   count(*) FILTER (WHERE NOT ready) OVER (
                        PARTITION BY aggregate ORDER BY outbox_id
                        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                   ) AS blocked
            FROM held
        ), pick AS MATERIALIZED (
            SELECT outbox_id, aggregate FROM prefix
            WHERE blocked = 0 ORDER BY outbox_id LIMIT $2
        ), locked AS MATERIALIZED (
            SELECT o.outbox_id FROM event_outbox o
            WHERE o.outbox_id IN (SELECT outbox_id FROM pick)
              AND o.status IN ('pending', 'failed') AND o.retry_count < $1
              AND (o.lease_until IS NULL OR o.lease_until <= NOW())
            ORDER BY o.outbox_id
            FOR UPDATE OF o SKIP LOCKED
        )
        SELECT p.outbox_id, p.aggregate,
               count(*) FILTER (WHERE l.outbox_id IS NULL) OVER (
                    PARTITION BY p.aggregate ORDER BY p.outbox_id
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
               ) AS missing
        FROM pick p LEFT JOIN locked l ON l.outbox_id = p.outbox_id
        ORDER BY p.outbox_id
    """  # noqa: S608 — fixed fragments, no input


_OUTBOX_KEY_PROBE_SQL = """
SELECT EXISTS (
    SELECT 1 FROM pg_attribute
    WHERE attrelid = to_regclass('event_outbox') AND attname = 'aggregate_key'
      AND NOT attisdropped
)
"""
_OUTBOX_KEY_STATE: tuple[bool, float] | None = None


async def _outbox_has_aggregate_key(conn) -> bool:
    """Has v318 added ``event_outbox.aggregate_key``? Positive answers are kept."""
    global _OUTBOX_KEY_STATE
    state = _OUTBOX_KEY_STATE
    now = time.monotonic()
    if state is not None and (state[0] or now - state[1] < _EMIT_THREADS_RECHECK_SECONDS):
        return state[0]
    keyed = bool(await conn.fetchval(_OUTBOX_KEY_PROBE_SQL))
    _OUTBOX_KEY_STATE = (keyed, now)
    return keyed


def _row_aggregate_key(row: Any) -> str:
    parts = []
    for key in ("tenant_id", "entity_type", "entity_id"):
        try:
            parts.append(str(row[key]))
        except (KeyError, IndexError):
            return f"outbox:{row['outbox_id']}"
    return ":".join(parts)


def _broker_unavailable(exc: BaseException) -> bool:
    from shared.broker_url import broker_unavailable

    return broker_unavailable(exc)


def _subject_not_covered(exc: BaseException) -> bool:
    from shared.broker_url import SubjectNotCoveredError

    return isinstance(exc, SubjectNotCoveredError)


def _subject_unconfirmed(exc: BaseException) -> bool:
    from shared.broker_url import SubjectUnconfirmedError

    return isinstance(exc, SubjectUnconfirmedError)


def failure_disposition(
    exc: BaseException, retry_count: int, max_retries: int
) -> tuple[int, str] | None:
    """What one failed publish does to its row (pure): ``(retry_count, status)`` to store.

    ``None`` = not the event's fault: the broker or its stream is away, or the live stream does
    not take a valid event subject. Hold the row, its attempts are not touched, for any duration.
    Everything else is the event's own failure and walks it toward the dead letter.
    """
    if _broker_unavailable(exc):
        return None
    if _subject_not_covered(exc):
        return None
    spent = retry_count + 1
    return spent, "failed" if spent >= max_retries else "pending"


def _accepts_headers(fn) -> bool:
    """Does the injected publisher take ``headers=``? Older test doubles do not."""
    import inspect

    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "headers" or p.kind is p.VAR_KEYWORD for p in params)


def outbox_envelope(row: Any) -> dict[str, Any]:
    """The JSON body the relay publishes for one outbox row (pure).

    Threads come from the ``events`` columns (v318); a row written before v318, or by a
    writer that put them in the payload, falls back to the payload keys (C-18 decoded once).
    """
    payload = _decode_jsonb(row["payload"])
    from_payload = payload if isinstance(payload, dict) else {}

    def _get(key: str) -> Any:
        try:
            return row[key]
        except (KeyError, IndexError):
            return None

    schema_version = _get("schema_version")
    return {
        "event_id": str(row["event_id"]),
        "event_type": row["event_type"],
        "schema_version": int(schema_version) if schema_version is not None else 1,
        "entity_type": row["entity_type"],
        "entity_id": str(row["entity_id"]),
        "tenant_id": str(row["tenant_id"]),
        "payload": payload,
        "correlation_id": _get("correlation_id") or from_payload.get("correlation_id"),
        "causation_id": _get("causation_id") or from_payload.get("causation_id"),
        "occurred_at": row["occurred_at"].isoformat() if row["occurred_at"] else None,
    }


def outbox_headers(envelope: dict[str, Any]) -> dict[str, str]:
    """NATS headers for an envelope (pure): identity, schema version and the two threads."""
    headers = {
        EVENT_HEADER_EVENT_ID: str(envelope["event_id"]),
        EVENT_HEADER_SCHEMA_VERSION: str(envelope["schema_version"]),
    }
    if envelope.get("correlation_id"):
        headers[EVENT_HEADER_CORRELATION_ID] = str(envelope["correlation_id"])
    if envelope.get("causation_id"):
        headers[EVENT_HEADER_CAUSATION_ID] = str(envelope["causation_id"])
    return headers


#: ``WHERE status IN ('pending','failed')`` يطابق شرطَ الفهرس الجزئيّ ``idx_outbox_pending`` (v11)
#: فلا يمسح المسبارُ صفوفَ ``sent`` المتراكمة في كلّ فحص جاهزيّة أو كشط.
#: عابرٌ للمستأجرين بالتصميم (كالعامل): يُقرأ بمسبح الوظائف. ودورٌ مقيَّدٌ بـRLS (v72) يرى صفر
#: صفوفٍ بلا سياق مستأجِر، فيُعلَن ذلك نطاقاً (`scope`) بدل أن يُقرأ الصفرُ «لا تراكم».
OUTBOX_BACKLOG_SQL = """
SELECT
    count(*) FILTER (WHERE status IN ('pending', 'failed') AND retry_count < $1) AS held,
    count(*) FILTER (WHERE status = 'failed' AND retry_count >= $1) AS dead_letter,
    EXTRACT(EPOCH FROM (now() - min(created_at) FILTER (
        WHERE status IN ('pending', 'failed') AND retry_count < $1
    )))::float8 AS oldest_held_age_seconds,
    count(*) FILTER (WHERE status IN ('pending', 'failed') AND retry_count < $1
        AND nats_subject IN (
            SELECT h.nats_subject FROM event_outbox h
            WHERE h.status IN ('pending', 'failed') AND h.retry_count < $1
              AND starts_with(h.last_error, $2)
              AND h.last_attempt_at > now() - make_interval(secs => $3::float8)
        )) AS held_subject_not_covered,
    (SELECT r.rolsuper OR r.rolbypassrls FROM pg_roles r WHERE r.rolname = current_user)
        AS sees_all_tenants
FROM event_outbox
WHERE status IN ('pending', 'failed')
"""


def outbox_backlog_summary(row: dict[str, Any] | None, *, flag_enabled: bool) -> dict[str, Any]:
    """يُشكّل إشارة التراكم من صفّ ``OUTBOX_BACKLOG_SQL`` (pure).

    ``held`` = أحداثٌ لم تُنشَر بعد وما زالت قابلةً للإعادة. والعلمُ مطفأ ⇒ هذه **ستُعاد كلُّها**
    إلى NATS لحظةَ تفعيله، فيُعلَن ذلك تحذيراً صريحاً: تفعيلُ العلم ليس «بدءاً من الآن».
    """
    row = row or {}
    held = int(row.get("held") or 0)
    dead = int(row.get("dead_letter") or 0)
    uncovered = int(row.get("held_subject_not_covered") or 0)
    age = row.get("oldest_held_age_seconds")
    age = None if age is None else round(float(age), 1)
    scope = "all_tenants" if row.get("sees_all_tenants") else "tenant_scoped_undercount"
    warnings: list[str] = []
    if held and not flag_enabled:
        warnings.append(
            f"{NATS_PUBLISHERS_FLAG} is off: enabling it will replay {held} held event(s) "
            f"to NATS (oldest {age}s old); consumers must tolerate the replay"
        )
    elif held:
        warnings.append(f"relay is draining {held} held event(s) (oldest {age}s old)")
    if uncovered:
        warnings.append(
            f"{uncovered} held event(s) have a subject the live sahool stream does not take "
            f"(last checked within {OUTBOX_SUBJECT_HOLD_FRESH_SECONDS:.0f} s): its "
            "subjects differ from the declared ones; nothing is lost and no attempt is spent, they "
            "are delivered in order once the stream takes them again"
        )
    if dead:
        warnings.append(
            f"{dead} event(s) exhausted {OUTBOX_MAX_RETRIES} attempts (dead letter); "
            "inspect and requeue via /api/v1/admin/events/dead-letter"
        )
    if scope != "all_tenants":
        warnings.append(
            "probe role is subject to RLS (event_outbox v72): counts exclude other tenants; "
            "configure JOBS_DATABASE_URL"
        )
    return {
        "status": "ok",
        "held": held,
        "held_subject_not_covered": uncovered,
        "dead_letter": dead,
        "oldest_held_age_seconds": age,
        "scope": scope,
        "replay_on_enable": held if not flag_enabled else 0,
        "warnings": warnings,
    }


async def outbox_backlog(conn, *, flag_enabled: bool) -> dict[str, Any]:
    """يقرأ تراكم ``event_outbox`` (عدد المعلَّق وأقدمه والميّت) — قراءةٌ لا كتابة."""
    row = await conn.fetchrow(
        OUTBOX_BACKLOG_SQL,
        OUTBOX_MAX_RETRIES,
        SUBJECT_HOLD_REASON,
        OUTBOX_SUBJECT_HOLD_FRESH_SECONDS,
    )
    return outbox_backlog_summary(dict(row) if row is not None else None, flag_enabled=flag_enabled)


#: The second outbox (v106): phase 9 execution plans and autonomy cycles (``persist_runtime_event``),
#: sent by ``phase_runtime_workers``. Plugin events have a table of their own and are not counted
#: here. ``failed`` is tried again; ``dead_letter`` is final, and only the worker's log has the cause.
#: ``sees_all_tenants``: a role past row security, or one to whom a policy opens every row
#: (v113) and no restrictive one closes any.
RUNTIME_OUTBOX_SQL = """
SELECT
    count(*) FILTER (WHERE status <> 'dead_letter') AS held,
    count(*) FILTER (WHERE status = 'dead_letter') AS dead_letter,
    EXTRACT(EPOCH FROM (now() - min(created_at) FILTER (WHERE status <> 'dead_letter')))::float8
        AS oldest_held_age_seconds,
    NOT row_security_active('runtime_event_outbox') OR (
        SELECT bool_or(p.polpermissive AND pg_get_expr(p.polqual, p.polrelid) = 'true')
            AND bool_and(p.polpermissive OR pg_get_expr(p.polqual, p.polrelid) = 'true')
        FROM pg_policy p
        WHERE p.polrelid = 'runtime_event_outbox'::regclass AND p.polcmd IN ('*', 'r')
          AND EXISTS (SELECT 1 FROM unnest(p.polroles) AS r(id)
                      WHERE r.id = 0 OR pg_has_role(r.id, 'USAGE'))
    ) AS sees_all_tenants
FROM runtime_event_outbox
WHERE status IN ('pending', 'failed', 'dead_letter')
"""


async def runtime_outbox_backlog(conn) -> dict[str, Any]:
    """What waits in ``runtime_event_outbox``, and what was given up. It only reads."""
    row = await conn.fetchrow(RUNTIME_OUTBOX_SQL)
    age = row["oldest_held_age_seconds"]
    return {
        "status": "ok",
        "held": row["held"],
        "dead_letter": row["dead_letter"],
        "oldest_held_age_seconds": None if age is None else round(age, 1),
        "scope": "all_tenants" if row["sees_all_tenants"] else "tenant_scoped_undercount",
    }


#: سقفُ مسبار التراكم (الاستعارةُ والاستعلامُ معاً) كي لا يُعلِّق قاعدةٌ بطيئة الجاهزيّةَ أو الكشط.
OUTBOX_BACKLOG_TIMEOUT_SECONDS: float = 2.0


#: عمرُ نتيجة المسبار المخبّأة. ``/readyz`` و``/metrics`` غير مُصادَقَين، ومسبحُ الوظائف
#: (max_size=4) يتقاسمه الـrelay ومهامُّ الخلفيّة؛ فيضانُ طلباتٍ بلا خبء كان سيحجز اتّصالاته كلّها.
OUTBOX_BACKLOG_CACHE_SECONDS: float = 5.0

#: (المفتاح، وقتُ القياس بساعةٍ رتيبة، النتيجة) — آخرُ قياس، يُقرأ ما دام أحدثَ من العمر أعلاه.
_BACKLOG_CACHE: tuple[tuple[int, bool], float, dict[str, Any]] | None = None
#: قفلُ «طائرةٍ واحدة»: طلباتٌ متزامنة على خبءٍ قديم تنتظر قياساً واحداً لا تفتح كلٌّ اتّصالاً.
_BACKLOG_LOCK: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None


def _backlog_lock() -> asyncio.Lock:
    """قفلٌ لكلّ حلقة أحداث (حلقاتُ الاختبار تتبدّل، وقفلُ asyncio مربوطٌ بحلقته)."""
    global _BACKLOG_LOCK
    loop = asyncio.get_running_loop()
    if _BACKLOG_LOCK is None or _BACKLOG_LOCK[0] is not loop:
        _BACKLOG_LOCK = (loop, asyncio.Lock())
    return _BACKLOG_LOCK[1]


def _cached_backlog(key: tuple[int, bool], max_age: float) -> dict[str, Any] | None:
    cached = _BACKLOG_CACHE
    if cached is None or cached[0] != key or time.monotonic() - cached[1] >= max_age:
        return None
    return dict(cached[2])


async def _probe_outbox_backlog_uncached(pool, *, flag: bool, timeout: float) -> dict[str, Any]:
    started = time.monotonic()

    async def _probe(read) -> dict[str, Any]:
        async def _read() -> dict[str, Any]:
            async with pool.acquire() as conn:
                return await read(conn)

        try:
            left = timeout - (time.monotonic() - started)
            return await asyncio.wait_for(_read(), timeout=left)
        except Exception as exc:  # noqa: BLE001 — إشارةٌ للرصد، لا تُسقط المسبار
            logger.warning("outbox backlog probe failed: %s", type(exc).__name__)
            return {"status": "error", "error": type(exc).__name__}

    # One after the other, inside one limit: a second outbox that cannot be read takes nothing from
    # what is known of the first, and the probe never holds two connections.
    result = await _probe(lambda conn: outbox_backlog(conn, flag_enabled=flag))
    return {**result, "runtime": await _probe(runtime_outbox_backlog)}


async def probe_outbox_backlog(
    timeout: float = OUTBOX_BACKLOG_TIMEOUT_SECONDS,
    *,
    max_age: float = OUTBOX_BACKLOG_CACHE_SECONDS,
) -> dict[str, Any]:
    """مسبارُ ``/readyz`` و``/metrics``: التراكم بمسبح الوظائف (عابرٌ للمستأجرين كالعامل نفسه).

    يُحَلّ المسبحُ هنا لا في الموجِّه: الموجِّهاتُ تخدم طلباتِ مستأجِر ولا تلمس مسبحَ المهامّ
    (``test_routers_do_not_write_through_the_jobs_pool``). وأيُّ فشلٍ إشارةٌ لا انهيار.
    النتيجةُ (ومنها الخطأ) تُخبَّأ ``max_age`` ثانيةً بساعةٍ رتيبة وبطائرةٍ واحدة، فلا يستعير
    المسبارُ من مسبح الوظائف أكثرَ من اتّصالٍ واحد كلَّ ``max_age`` مهما كثرت الطلبات.
    """
    global _BACKLOG_CACHE
    from api import main as platform_main

    pool = platform_main._JOBS_POOL or platform_main._DB_POOL
    if pool is None:
        return {"status": "disabled"}
    flag = nats_publishers_enabled()
    key = (id(pool), flag)
    hit = _cached_backlog(key, max_age)
    if hit is not None:
        return hit
    async with _backlog_lock():
        hit = _cached_backlog(key, max_age)  # قاسَه منتظِرٌ قبلنا
        if hit is not None:
            return hit
        result = await _probe_outbox_backlog_uncached(pool, flag=flag, timeout=timeout)
        _BACKLOG_CACHE = (key, time.monotonic(), result)
        return dict(result)


# ─── Event types (catalog) ──────────────────────────────────────


class EventType(str, Enum):  # noqa: UP042 (intentional str-mixin for JSON/Pydantic value serialization)
    # Field lifecycle
    FIELD_CREATED = "field.created"
    FIELD_UPDATED = "field.updated"
    FIELD_GEOMETRY_CHANGED = "field.geometry_changed"
    # استرجاع حدود الحقل لمراجعة سابقة (revert) — يُصدَر عند POST استرجاع الحدود في
    # fields.py؛ حدث مستقلّ عن التغيير العاديّ ليُتتبَّع/يُدقَّق في مجرى الأحداث.
    FIELD_GEOMETRY_REVERTED = "field.geometry_reverted"
    # طلب تحديث صور الأقمار للحقل (زرّ «تحديث صور الأقمار» / مسار manual.refresh) — يُصدَر
    # عند نقطة POST /imagery/refresh بعد استدعاء raster (imagery/best + process-from-stac)،
    # مرساةً لفعل حقيقيّ (طلب معالجة مُستهدَفة) يجعله متتبَّعاً/مدقَّقاً في مجرى الأحداث.
    FIELD_IMAGERY_REFRESH_REQUESTED = "field.imagery.refresh_requested"
    # عند نقطة POST /imagery/backfill (بوّابة المنصّة تحقن X-Agent-Token وتمرّر إلى
    # raster) — طلب سلسلة تاريخيّة (24m/3y/5y) يُتتبَّع/يُدقَّق في مجرى الأحداث.
    FIELD_IMAGERY_BACKFILL_REQUESTED = "field.imagery.backfill_requested"
    # دمج آليّ لتعديل offline متعارض غير متقاطع (Auto-merge L3) — تدقيق صريح.
    OFFLINE_MERGE_AUTO = "offline.merge.auto"
    FIELD_DELETED = "field.deleted"
    # تبدّل الحالة القانونيّة الموحّدة (Canonical Field State) — صلاحيّة القرار/نمط
    # التنفيذ تغيّرا بعد تغيّر مدخلات (موسم/تربة/طقس). يستهلكه وكيل الإشعارات (تغذية حيّة).
    FIELD_STATE_CHANGED = "field.state_changed"

    # Lifecycle transitions (state machine)
    LIFECYCLE_TRANSITIONED = "lifecycle.transitioned"

    # Season
    SEASON_CREATED = "season.created"
    SEASON_CLOSED = "season.closed"
    SEASON_UPDATED = "season.updated"

    # Activity (عمليّة حقليّة عامّة — تكمّل أحداث operation.* المحدّدة)
    ACTIVITY_RECORDED = "activity.recorded"

    # Alerts (تنبيهات زراعيّة) — تجعل التنبيهات تفاعليّة عبر الأحداث بدل المسح الدوريّ.
    # يستهلكها وكيل الإشعارات (sahool.events.>) لبثّ فوريّ عبر WebSocket/القنوات.
    ALERT_CREATED = "alert.created"
    ALERT_ACKNOWLEDGED = "alert.acknowledged"

    # إيصال تسليم الإشعار (إغلاق دورة الإشعار) — يُصدَر عند إدامة/تحديث حالة تسليم
    # تنبيه عبر قناة (queued/sent/failed/delivered). يجعل «هل وصل؟» متتبَّعاً/مدقَّقاً
    # في مجرى الأحداث الموحّد. يُستهلَك للبثّ الحيّ (WebSocket) وإعادة المحاولة.
    NOTIFICATION_DELIVERED = "notification.delivered"

    # توصية: حدث عند توليد توصية (C1/C2) — يجعلها متتبَّعة/مدقَّقة في مجرى الأحداث
    # الموحّد والإعادة، ويصل البثّ الحيّ. يُصدَر عبر outbox ضمن معاملة التخزين.
    RECOMMENDATION_CREATED = "recommendation.created"

    # أمر عمل (FOES): حدث عند تثبيت أمر عمل مُشتقّ من توصية (persist-first). يُصدَر
    # **فقط** بعد إدراج صفّ work_orders فعليّاً (لا حدث بلا تثبيت — «لا أحداث مُخترَعة»)
    # عبر outbox ضمن معاملة الكتابة، مرآةً لـRECOMMENDATION_CREATED. best-effort (غير
    # حرج): فشل الإصدار لا يكسر استجابة إنشاء أمر العمل (الصفّ مُثبَّت سلفاً).
    WORK_ORDER_CREATED = "work_order.created"

    # توزيع القرار (FOES) — تدقيق نقاط كتابة decision_dispatch (خلف علم تشغيليّ، H3).
    # تجعل سجلّ القرار/التنفيذ متتبَّعاً في مجرى الأحداث الموحّد بدل كتابة صامتة.
    DISPATCH_DECISION_RECORDED = "dispatch.decision.recorded"
    DISPATCH_EXECUTION_RECORDED = "dispatch.execution.recorded"

    # توحيد نَسَب التنفيذ (PR #396): ربط معرّف عالميّ موحّد (lin_) بمرجع قائم
    # (decision/dispatch/command/execution/outcome) **فوق** المعرّفات القائمة دون إعادة
    # تسمية — يجعل ربط السلسلة متتبَّعاً/مدقَّقاً. يُصدَر عبر outbox خلف FEATURE_UNIFIED_LINEAGE.
    LINEAGE_LINKED = "lineage.linked"

    # سلسلة النَّسَب المُدامة (Decision→Outcome→Evidence→Learning, P0-1/P0-3): إدامة
    # رأس القرار (decision_record) ونتيجته الميدانيّة (outcome_record) بمعرّف موحّد —
    # تجعل القرار وأثره متتبَّعَين/مدقَّقَين للتراكم المعرفيّ بدل حساب عابر يُنسى.
    DECISION_RECORDED = "decision.recorded"
    OUTCOME_MEASURED = "outcome.measured"

    # معايرة إقليميّة مُدارة DB-backed (البند 3): إدامة قيم معايرة مُتحقَّقة لكلّ
    # مستأجِر×منطقة بدل تعديل الكود — تجعل التغيير متتبَّعاً/مدقَّقاً في مجرى الأحداث.
    CALIBRATION_OVERRIDE_SET = "calibration.override.set"
    # سجلّ تدقيق المعايرة (v84): قيد append-only لكلّ تغيير معايرة (override_set/
    # reverted/adaptation_applied) مع لقطة القيم قبل/بعد — يجعل التغيير متتبَّعاً/مدقَّقاً.
    CALIBRATION_AUDIT_RECORDED = "calibration.audit.recorded"

    # تغطية أحداث نقاط الكتابة (إكمال CDES P0-2): تجعل تحديثات المهامّ/المزارع/جداول
    # الريّ تفاعليّة (بثّ حيّ للواجهة عبر وكيل الإشعارات) بدل مسح دوريّ.
    TASK_UPDATED = "task.updated"
    # إنشاء مهمّة (جسر الطقس→مهمّة: tasks/from-operation-plan) — يُصدِره _emit_domain_event.
    TASK_CREATED = "task.created"
    FARM_CREATED = "farm.created"
    FARM_SETTING_CHANGED = "farm.setting_changed"
    IRRIGATION_SCHEDULE_CREATED = "irrigation.schedule.created"
    # أحداث الصمّامات (تسجيل + تغيير حالة) — لازمة لنقاط /irrigation/valves.
    IRRIGATION_VALVE_REGISTERED = "irrigation.valve.registered"
    IRRIGATION_VALVE_STATE_CHANGED = "irrigation.valve.state_changed"
    # IRR-F01 Gate B: نيّة إرسال الحجز عبر outbox القائم (dispatch_requested لا dispatched؛
    # التسليم الفعليّ للـexecution_request يتمّ عبر عامل outbox القائم + decision-service).
    IRRIGATION_RESERVATION_DISPATCH_REQUESTED = "irrigation.reservation.dispatch_requested"
    IRRIGATION_RESERVATION_DISPATCH_FAILED = "irrigation.reservation.dispatch_failed"
    # IRR-DISPATCH-PARTIAL-TERMINAL-RECOVERY-01: سجلّ استرداد مجموعة طرفيّة جزئيّاً — يُعلن
    # الأعضاء المُحرَّرين والمحجوزين للمطابقة (reconciliation) في سجلّ واحد لكلّ مجموعة.
    IRRIGATION_RESERVATION_PARTIALLY_TERMINAL_RECOVERED = (
        "irrigation.reservation.partially_terminal_recovered"
    )
    # المرحلة 2: مخزون/معدّات/مرجعيّة/دورة زراعيّة.
    INVENTORY_ITEM_CREATED = "inventory.item.created"
    INVENTORY_BATCH_ADDED = "inventory.batch.added"
    EQUIPMENT_CREATED = "equipment.created"
    MAINTENANCE_LOGGED = "equipment.maintenance.logged"
    MASTER_DATA_CREATED = "master_data.created"
    CROP_ROTATION_ADDED = "crop_rotation.added"

    # Operations
    PLANTING_STARTED = "operation.planting.started"
    PLANTING_COMPLETED = "operation.planting.completed"
    IRRIGATION_STARTED = "operation.irrigation.started"
    IRRIGATION_COMPLETED = "operation.irrigation.completed"
    FERTILIZER_APPLIED = "operation.fertilizer.applied"
    PESTICIDE_APPLIED = "operation.pesticide.applied"
    HARVEST_STARTED = "operation.harvest.started"
    HARVEST_COMPLETED = "operation.harvest.completed"

    # TrueUp (yield calibration)
    TRUEUP_APPLIED = "trueup.applied"

    # Sensors / Remote sensing
    NDVI_OBSERVATION = "remote_sensing.ndvi.observed"
    SOIL_SAMPLE_RECORDED = "soil.sample.recorded"
    SOIL_LAB_RESULT_PUBLISHED = "soil.lab.result.published"
    WEATHER_RAIN = "weather.rain"
    MOISTURE_LOW = "weather.moisture.low"

    # AI suggestions (NOT decisions — human-in-loop)
    AI_SUGGESTION = "ai.suggestion.generated"
    AI_ANOMALY_DETECTED = "ai.anomaly.detected"

    # Supply-chain traceability (farm-to-market) — v65
    HARVEST_LOT_CREATED = "harvest.lot.created"
    YIELD_MAP_INGESTED = "yield_map.ingested"
    CUSTODY_EVENT_RECORDED = "harvest.custody.recorded"


class EventSource(str, Enum):  # noqa: UP042 (intentional str-mixin for JSON/Pydantic value serialization)
    MOBILE = "mobile"
    WEB = "web"
    EDGE = "edge"
    SCHEDULER = "scheduler"
    SYSTEM = "system"
    AI = "ai"
    SENSOR = "sensor"


@dataclass
class EmittedEvent:
    event_id: str | None  # None إن كان duplicate
    was_duplicate: bool
    outbox_id: int | None = None


# ─── EventBus ───────────────────────────────────────────────────

_EMIT_EVENT_LEGACY_SQL = """
SELECT emit_event(
    $1::text,           -- event_type
    $2::text,           -- entity_type
    $3::text,           -- entity_id (نصّيّ منذ v18 — معرّفات الحقول نصّيّة)
    $4::uuid,           -- tenant_id
    $5::jsonb,          -- payload
    $6::text,           -- source
    $7::text,           -- actor_id
    $8::uuid,           -- command_id
    $9::timestamptz     -- occurred_at
)
"""

#: v318: the same nine arguments, the two trace threads stored in ``events``, and the scope
#: that tells apart the events one command causes on one entity.
_EMIT_EVENT_WITH_THREADS_SQL = """
SELECT emit_event_with_threads(
    $1::text, $2::text, $3::text, $4::uuid, $5::jsonb, $6::text, $7::text, $8::uuid,
    $9::timestamptz, $10::text, $11::text, $12::text
)
"""

_EMIT_THREADS_PROBE_SQL = """
SELECT EXISTS (
    SELECT 1 FROM pg_proc
    WHERE proname = 'emit_event_with_threads' AND 'p_dedup_scope' = ANY (proargnames)
)
"""

#: Positive answers are kept for the process (a migration is not rolled back under a running
#: platform); a negative one is re-asked after this many seconds, so applying v318 under a
#: running platform starts storing threads without a restart.
_EMIT_THREADS_RECHECK_SECONDS: float = 60.0
_EMIT_THREADS_STATE: tuple[bool, float] | None = None


async def _emit_event_takes_threads(conn) -> bool:
    """Does this database's ``emit_event`` take the trace threads (v318)?

    OUTBOX-EVENT-INTEGRITY-01 rollout order: code that calls the v318 form on a
    database still at v18 would fail every emission. So the form is chosen by what the
    database has, read from the catalog (a read, inside the caller's transaction).
    """
    global _EMIT_THREADS_STATE
    state = _EMIT_THREADS_STATE
    now = time.monotonic()
    if state is not None and (state[0] or now - state[1] < _EMIT_THREADS_RECHECK_SECONDS):
        return state[0]
    takes = bool(await conn.fetchval(_EMIT_THREADS_PROBE_SQL))
    if not takes and state is None:
        logger.warning(
            "emit_event has no trace-thread arguments (v318 not applied): events are "
            "recorded, correlation_id/causation_id are not stored"
        )
    _EMIT_THREADS_STATE = (takes, now)
    return takes


class EventBus:
    """
    Atomically emits events:
        - INSERT into events
        - INSERT into event_outbox  (same transaction)
        - OutboxWorker handles NATS publish asynchronously

    Idempotency (OUTBOX-EVENT-INTEGRITY-01, v318): هويّةُ الحدث معرّفٌ ثابت لا يومٌ ولا
                 محتوى. ``command_id`` نفسُه + النوعُ والكيانُ نفسُهما = الحدثُ نفسُه مُعاداً
                 → UNIQUE INDEX يرفضه و``was_duplicate=True``. وأمرٌ يُحدِث عدّةَ أحداثٍ من نوعٍ
                 واحدٍ على كيانٍ واحد يُميّزها بـ``dedup_scope`` (هدف الانتقال أو العمليّة). بلا
                 ``command_id`` كلُّ نداءٍ حدثٌ جديد (فـ«فتحٌ» ثانٍ مشروع في اليوم نفسِه يُسجَّل
                 ويُنشَر)، فالمُنادي لا يُصدِر إلّا إذا وقعت الكتابةُ فعلاً. وإعادةُ نشرِ الحدث
                 نفسِه تُسقِطها نافذةُ التكرار في JetStream (``Nats-Msg-Id`` = ``event_id``) ثمّ
                 إيصالاتُ كلّ مستهلك.
    """

    def __init__(self, pool: asyncpg.Pool, conn=None):
        import asyncpg as _ap  # noqa: F401

        self.pool = pool
        self._conn = conn

    @_asynccontextmanager
    async def _acquire(self):
        """conn من tenant_connection (RLS مُطبَّق) أو من الـpool (توافق خلفي).

        مسار الطلب يمرّر conn دائماً (main.py يُنشئ EventBus بـconn من
        tenant_connection)، فيُطبَّق app.current_tenant. مسار الـpool احتياطيّ
        خلفيّ بلا سياق مستأجِر؛ تحت الدور المُقيَّد (NOBYPASSRLS/FORCE RLS) إن
        استُعمل خلفيّاً يحتاج دوراً خدميّاً مخصّصاً (BYPASSRLS).
        """
        if getattr(self, "_conn", None) is not None:
            yield self._conn
        else:
            async with self.pool.acquire() as c:
                yield c

    async def emit(
        self,
        event_type: EventType,
        entity_type: str,
        entity_id: str,
        tenant_id: str,
        payload: dict[str, Any],
        source: EventSource = EventSource.SYSTEM,
        actor_id: str | None = None,
        command_id: str | None = None,
        occurred_at: datetime | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
        dedup_scope: str | None = None,
    ) -> EmittedEvent:
        """يُصدر event عبر emit_event SQL function (atomic).

        التوحيد: يُبنى الحدث عبر EventEnvelope (العقد الموحّد) ويُتحقَّق منه قبل أن
        يلمس القاعدة — فما يُصدَر موحّد الشكل ومُلتقِط خيط التتبّع (correlation/
        causation من core.correlation). صدق: المظروف غير الصالح يُرفَض بـValueError
        (لا إصدار صامت لحدثٍ مشوَّه).

        correlation_id/causation_id: خيطا التتبّع. لا يُحقَنان في payload؛ يُخزَّنان في
        عمودَي ``events`` (v318) ويحملهما الـrelay ترويساتٍ إلى NATS. على قاعدةٍ لم تُطبَّق
        عليها v318 بعد يُستدعى توقيعُ الوسائط التسعة القديم (الحدثُ لا يضيع؛ الخيطان
        وحدهما لا يُخزَّنان) — انظر ``_emit_event_takes_threads``.

        dedup_scope: يدخل هويّةَ الحدث مع ``command_id`` فقط، ولا أثر له بدونه.
        """
        from core.event_schema import new_event, validate_envelope

        envelope = new_event(
            event_type.value,
            entity_type,
            entity_id,
            tenant_id,
            payload=payload,
            source=source.value,
            actor_id=actor_id,
            command_id=command_id,
            correlation_id=correlation_id,
            causation_id=causation_id,
        )
        errors = validate_envelope(envelope)
        if errors:
            raise ValueError(f"مظروف حدث غير صالح: {'; '.join(errors)}")
        args = envelope.to_emit_args()

        async with self._acquire() as conn:
            command_uuid = uuid.UUID(args["command_id"]) if args["command_id"] else None
            if await _emit_event_takes_threads(conn):
                # ``entity_type`` (validated in the envelope above) is passed by name so the
                # entity-type contract guard reads this call like every other emitter.
                event_id = await conn.fetchval(
                    _EMIT_EVENT_WITH_THREADS_SQL,
                    args["event_type"],
                    entity_type,
                    str(args["entity_id"]),
                    uuid.UUID(args["tenant_id"]),
                    json.dumps(args["payload"]),
                    args["source"],
                    args["actor_id"],
                    command_uuid,
                    occurred_at,
                    envelope.correlation_id,
                    envelope.causation_id,
                    dedup_scope,
                )
            else:
                event_id = await conn.fetchval(
                    _EMIT_EVENT_LEGACY_SQL,
                    args["event_type"],
                    entity_type,
                    str(args["entity_id"]),
                    uuid.UUID(args["tenant_id"]),
                    json.dumps(args["payload"]),
                    args["source"],
                    args["actor_id"],
                    command_uuid,
                    occurred_at,
                )

            if event_id is None:
                # Duplicate — already emitted
                logger.debug(f"event duplicate (skipped): {event_type.value} on {entity_id}")
                return EmittedEvent(event_id=None, was_duplicate=True)

            return EmittedEvent(event_id=str(event_id), was_duplicate=False)

    async def query_entity_history(
        self,
        entity_type: str,
        entity_id: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """أقدم ``limit`` حدثاً فقط (صفحة أولى تصاعديّة) — توافقٌ خلفيّ.

        **ليس التاريخ كلّه** حين يتجاوز المجرى ``limit``: للصفحات التالية أو لأحدث N
        استعمل ``query_entity_history_page``، ولإعادة البناء ``EventReplay.read_full_history``.
        """
        page = await self.query_entity_history_page(entity_type, entity_id, limit=limit)
        return page["events"]

    async def query_entity_history_page(
        self,
        entity_type: str,
        entity_id: str,
        *,
        limit: int = 100,
        cursor: str | None = None,
        order: str = "asc",
    ) -> dict[str, Any]:
        """صفحة من تاريخ كيان بمؤشّر keyset على (occurred_at, seq) — لا OFFSET (C-13).

        ``order="asc"`` من الأقدم (لإعادة البناء)، و``"desc"`` أحدث N أوّلاً. ``seq``
        (v63، IDENTITY) فريدٌ فيكسر تعادل occurred_at، فالمؤشّر يستأنف بلا تكرار ولا ثغرة
        حتّى مع إدراجاتٍ جديدة. يُرجع ``{"events", "next_cursor", "order"}``؛ ``next_cursor``
        يكون ``None`` فقط حين لا صفوف بعد هذه الصفحة (يُجلَب limit+1 للحكم).
        """
        if order not in ("asc", "desc"):
            raise ValueError(f"order غير معروف: {order!r}")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("limit يجب أن يكون عدداً صحيحاً")
        if not 1 <= limit <= HISTORY_PAGE_MAX:
            raise ValueError(f"limit خارج المدى 1..{HISTORY_PAGE_MAX}: {limit}")
        after = decode_history_cursor(cursor, order) if cursor else None
        cols = (
            "SELECT event_id, event_type, schema_version, payload, source, actor_id,"
            " command_id, occurred_at, recorded_at, seq FROM events"
            " WHERE entity_type = $1 AND entity_id = $2"
        )
        if order == "asc":
            keyset = " AND (occurred_at, seq) > ($4::timestamptz, $5::bigint)" if after else ""
            sql = f"{cols}{keyset} ORDER BY occurred_at ASC, seq ASC LIMIT $3"
        else:
            keyset = " AND (occurred_at, seq) < ($4::timestamptz, $5::bigint)" if after else ""
            sql = f"{cols}{keyset} ORDER BY occurred_at DESC, seq DESC LIMIT $3"
        args: list[Any] = [entity_type, entity_id, limit + 1]  # نصّيّ منذ v18
        if after:
            args.extend(after)
        async with self._acquire() as conn:
            rows = await conn.fetch(sql, *args)
        more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = (
            encode_history_cursor(rows[-1]["occurred_at"], rows[-1]["seq"], order)
            if more and rows
            else None
        )
        return {
            "events": [_history_row(r) for r in rows],
            "next_cursor": next_cursor,
            "order": order,
        }


#: سقف حجم صفحة التاريخ — يفرضه الموجّه (422) والناقل (ValueError) معاً (C-21).
HISTORY_PAGE_MAX: int = 1000


class InvalidHistoryCursor(ValueError):
    """مؤشّر تاريخ غير صالح (مشوَّه، أو لاتّجاهٍ غير المطلوب)."""


def encode_history_cursor(occurred_at: datetime, seq: int, order: str) -> str:
    """مؤشّر معتم (base64url لـJSON) لموضع (occurred_at, seq) واتّجاه القراءة."""
    import base64

    raw = json.dumps(
        {"v": 1, "o": order, "t": occurred_at.isoformat(), "s": int(seq)},
        separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_history_cursor(cursor: str, order: str) -> tuple[datetime, int]:
    """يفكّ مؤشّراً إلى (occurred_at, seq) أو يرفع ``InvalidHistoryCursor``."""
    import base64
    import binascii

    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        if not isinstance(data, dict) or data.get("v") != 1:
            raise InvalidHistoryCursor("نسخة مؤشّر غير معروفة")
        ts = datetime.fromisoformat(data["t"])
        seq = data["s"]
        if isinstance(seq, bool) or not isinstance(seq, int) or ts.tzinfo is None:
            raise InvalidHistoryCursor("مؤشّر مشوَّه")
    except InvalidHistoryCursor:
        raise
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError) as exc:
        raise InvalidHistoryCursor("مؤشّر مشوَّه") from exc
    if data.get("o") != order:
        raise InvalidHistoryCursor("المؤشّر صادرٌ لاتّجاه قراءة آخر")
    return ts, seq


def _history_row(r: Any) -> dict[str, Any]:
    return {
        "event_id": str(r["event_id"]),
        "event_type": r["event_type"],
        # INT خام (v11)؛ ربطه بنسخة المرقّيات النصّيّة في event_upcasting (C-17).
        "schema_version": r["schema_version"],
        "payload": _decode_jsonb(r["payload"]),
        "source": r["source"],
        "actor_id": r["actor_id"],
        "command_id": str(r["command_id"]) if r["command_id"] else None,
        "occurred_at": r["occurred_at"].isoformat() if r["occurred_at"] else None,
        "recorded_at": r["recorded_at"].isoformat() if r["recorded_at"] else None,
        "seq": r["seq"],  # مؤشّر الترتيب الحتميّ (v63) — كاسر تعادل occurred_at
    }


def _decode_jsonb(value: Any) -> Any:
    """jsonb يصل نصّاً عبر asyncpg بلا codec، وقاموساً مع codec — يُفكّ مرّة واحدة."""
    if isinstance(value, (str, bytes, bytearray)):
        return json.loads(value)
    return value


# ─── Idempotent consumption (processed_events dedup) ────────────

# وسم المُستهلِك الافتراضيّ في processed_events.consumer — مُستهلِك relay الـoutbox.
OUTBOX_CONSUMER_NAME: str = "outbox_relay"


def claim_is_first(insert_status: str | None) -> bool:
    """هل المطالبة (claim) هي أوّل استهلاك للحدث؟ — نقيّة، حتميّة، بلا قاعدة.

    asyncpg ``conn.execute`` يُرجع وسماً نصّيّاً مثل ``"INSERT 0 1"`` (نُسِخ صفّ واحد)
    أو ``"INSERT 0 0"`` (تعارض على الـPK ⇒ DO NOTHING، لم يُدرَج شيء). نفصل تفسير
    rowcount عن تنفيذ الـSQL كي يُختبَر offline:

      • أُدرِج صفّ (rowcount ≥ 1)  ⇒ أوّل استهلاك  ⇒ True  (طبّق الأثر الجانبيّ).
      • تعارض (rowcount = 0)      ⇒ عولِج سابقاً  ⇒ False (تخطَّ — لا أثر مزدوج).

    أيّ وسم غير مفهوم (None/خالٍ/مشوَّه) يُعامَل **محافِظاً** كأوّل استهلاك (True):
    أثر جانبيّ مُعاد (at-least-once) أأمن من ابتلاع صامت لحدث لم يُعالَج قطّ.
    """
    if not insert_status:
        return True
    try:
        count = int(str(insert_status).rsplit(" ", 1)[-1])
    except (ValueError, IndexError):
        return True
    return count >= 1


async def claim_event(conn, event_id, consumer: str = OUTBOX_CONSUMER_NAME) -> bool:
    """يُطالِب حدثاً للاستهلاك مرّةً واحدة عبر processed_events (idempotency key).

    INSERT … ON CONFLICT (event_id) DO NOTHING داخل **معاملة المُستدعي** (لا معاملة
    جديدة هنا) — كي تُثبَّت المطالبة والأثر الجانبيّ معاً أو يُرجَعا معاً (ذرّيّة).
    يُرجع True إن كانت أوّل مطالبة (طبّق الأثر) أو False إن عولِج سابقاً (تخطَّ).

    DB-less: المُستدعي يقرّر استدعاءها (المرسِل يفعل ذلك فقط حين توفّر conn حقيقيّ).
    قابلة للاختبار بـconn زائف يُرجع وسم INSERT.
    """
    status = await conn.execute(
        """
        INSERT INTO processed_events (event_id, consumer)
        VALUES ($1::uuid, $2)
        ON CONFLICT (event_id) DO NOTHING
        """,
        str(event_id),
        consumer,
    )
    return claim_is_first(status)


async def event_already_claimed(conn, event_id) -> bool:
    """أسبق لهذا الحدث استهلاكٌ مُثبَّت؟ — **قراءةٌ لا كتابة**، ولا معاملةَ تلزمها.

    **لمَ فحصٌ قرائيٌّ منفصلٌ عن `claim_event`:** بعد فصل النشر عن المعاملة
    (`WORKER-CLAIM-NOT-PINNED-BY-A-TRANSACTION-01`) صارت كتابةُ المطالبة تقع **بعد**
    النشر — وإلّا وقع الابتلاع: حدثٌ «مُعالَج» في `processed_events` ولم يُنشَر قطّ.
    لكنّ نقلَ الكتابةِ وحدَها كان يُسقِط ثابتاً قائماً ومُختبَراً: صفٌّ ثانٍ يحمل
    `event_id` سبق نشرُه كان يُنشَر مرّةً ثانية (مقيس: `2 == 1` في
    `test_send_one_duplicate_event_skips_publish_no_double_side_effect`).

    فالفصلُ هنا بين **السؤال** و**الادّعاء**: هذا يسأل قبل النشر، و`claim_event`
    يدّعي بعده. والسؤالُ لا يحجز شيئاً، فلا يُبتلَع حدثٌ إن فشل النشر بعده.

    **وحدُّه مُعلَن:** بين القراءة والنشر نافذةُ سباق — عاملان يقرآن «لم يُطالَب» معاً
    فينشران معاً. لا يُغلِقها إلّا قفلٌ يُحمَل أثناء I/O، وهو العطلُ الذي نُصلِحه.
    فالضمانةُ تبقى **at-least-once** ويحسمها المستهلك بـ`event_id`؛ وما يمنعه هذا
    الفحصُ هو إعادةُ التسليم المتسلسلة — وهي الحالةُ الشائعة (صفّ مُعاد جدولته).
    """
    return bool(
        await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM processed_events WHERE event_id = $1::uuid)",
            str(event_id),
        )
    )


# ─── OutboxWorker (background task) ─────────────────────────────


@dataclass
class _SubjectHold:
    refusals: int  # consecutive, sets the pause before the next check
    next_check: float  # time.monotonic()
    released: bool = False  # the claim may take its rows: covered again, or on trial
    tried_at: float = float("-inf")  # its last trial while the stream gave no answer


class OutboxWorker:
    """
    يقرأ event_outbox باستمرار ويُرسل إلى NATS.

    Usage:
        worker = OutboxWorker(pool, nats_client)
        asyncio.create_task(worker.run())   # background

    Retry policy: exponential backoff (max 5 retries → mark 'failed').

    OUTBOX-EVENT-INTEGRITY-01 — what the relay guarantees, and where:
      * **Outage ≠ poison.** A failure that says the broker or its stream is away
        (``shared.broker_url.broker_unavailable``) does not spend the event's attempts: the
        row keeps its ``retry_count``, its lease is released, the rest of the batch is
        released unattempted, and the worker pauses with a bounded doubling pause
        (``outage_pause_max_sec``). An outage of any length dead-letters nothing; recovery
        publishes the held rows. Only event-specific failures count toward the dead letter.
      * **An uncovered subject is held, alone.** The declared stream takes every event subject,
        so one the live stream refuses is a topology fault: its rows keep their attempts, and
        they and their successors in the same aggregate are left out of the claim until the
        stream says it takes the subject again. That question is one request for all held
        subjects, at most ``outage_pause_max_sec`` apart, so their number costs the rest
        nothing. The same holds for a subject another stream acknowledged. When the stream gives
        no answer the acknowledgement decides instead: one held subject at a time is tried by
        publishing it, and after a refusal the next one waits ``outage_pause_max_sec``. Only a
        subject that is not an event subject at all (``shared.broker_url.is_event_subject``)
        is the event's own fault.
      * **Order per aggregate, by outbox_id.** A row is claimed only when every earlier held
        row (lower ``outbox_id``, not sent, not dead) of the same (tenant, entity_type,
        entity_id) is claimed with it; the consecutive ready rows of one aggregate may share
        a batch, and the first one not delivered gives the rest back. ``outbox_id`` is given
        at insert, not at commit: of two concurrent transactions on one aggregate, the one
        that commits first is published first even if its row has the higher id. A
        dead-lettered row stops blocking its successors.
      * **One claimer at a time, for a bounded time** (``OUTBOX_CLAIM_*``): order needs the
        claim serialised, so a relay hung inside it holds the others up until the server ends
        its session, at most ``OUTBOX_CLAIM_IDLE_TIMEOUT_MS`` after its last statement.
      * **At least once.** A crash between PubAck and the mark publishes the event again;
        JetStream drops that copy inside its duplicate window, a consumer's own receipts
        after it. ``processed_events`` is written and read by this relay only.
      * **Identity and threads on the wire.** ``Nats-Msg-Id`` = ``event_id``; the
        envelope and the headers carry ``schema_version``, ``correlation_id`` and
        ``causation_id`` (``EVENT_HEADER_*``).
    """

    def __init__(
        self,
        pool: asyncpg.Pool,
        nats_publish_fn,  # async callable(subject, payload_bytes, msg_id=None[, headers=None])
        batch_size: int = 50,
        poll_interval_sec: float = 1.0,
        max_retries: int = OUTBOX_MAX_RETRIES,
        outage_pause_max_sec: float = OUTBOX_OUTAGE_PAUSE_MAX_SECONDS,
    ):
        self.pool = pool
        self.publish = nats_publish_fn
        self.batch_size = batch_size
        self.poll_interval = poll_interval_sec
        self.max_retries = max_retries
        self.outage_pause_max = outage_pause_max_sec
        #: consecutive batches that met an unreachable broker (0 = healthy).
        self.outage_streak = 0
        #: subjects the live stream does not take.
        self._held_subjects: dict[str, _SubjectHold] = {}
        #: which of these subjects does the stream not take? (the publisher's ``uncovered``).
        #: A publisher that cannot say has its held subjects tried again when their check is due.
        self._uncovered = getattr(nats_publish_fn, "uncovered", None)
        self._try_anyway = getattr(nats_publish_fn, "try_anyway", None)
        #: questions in a row the stream left unanswered, and when to ask again after one.
        self._unanswered = 0
        self._ask_after = float("-inf")
        #: the held subject on trial meanwhile, and when the next trial may start.
        self._on_trial: str | None = None
        self._next_trial = float("-inf")
        self._last_batch = 0  # rows claimed by the last batch
        self._publish_takes_headers = _accepts_headers(nats_publish_fn)
        self._running = False
        #: هويّةُ هذا العامل في `claimed_by` — للتشخيص لا للصحّة (الصحّةُ بالرمز).
        self._worker_id = f"outbox-{uuid.uuid4().hex[:12]}"

    #: مدّةُ الإجارة: سقفٌ لِما يُحتجَز صفٌّ إن مات عاملُه بين النشر والإنهاء.
    #: أقصرُ منها يسمح لعاملٍ ثانٍ بالنشر بينما الأوّلُ ما زال ينشر (تكرارٌ زائد)؛
    #: أطولُ منها يُجمّد الصفَّ بعد موتٍ حقيقيّ. قِيست مهلةُ النشر بخمس ثوانٍ في
    #: `_start_outbox_worker`، فستّون ضعفُها باثني عشر — هامشٌ لإعادة محاولةٍ داخليّة.
    #: وهي مدّةُ **نشرٍ واحد** لا دُفعة: تُجدَّد قبل نشر كلّ صفّ (`_renew_lease_if_held`)،
    #: وإلّا أنفقت الدُّفعةُ التسلسليّة إجارةَ آخرِ صفوفها قبل أن يبدأ نشرُه.
    LEASE_SECONDS = 60

    async def run(self):
        """Main loop — يتوقّف عند stop() أو cancel."""
        self._running = True
        logger.info("OutboxWorker started")
        while self._running:
            try:
                processed = await self._process_batch()
                if self.outage_streak:
                    await asyncio.sleep(self.outage_pause())
                elif processed == 0:
                    await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.exception(f"OutboxWorker error: {e}")
                await asyncio.sleep(self.poll_interval * 2)
        logger.info("OutboxWorker stopped")

    def stop(self):
        self._running = False

    def outage_pause(self) -> float:
        """Pause after the broker was found unreachable: doubles per streak, bounded."""
        return self._pause(self.outage_streak)

    def _pause(self, streak: int) -> float:
        if streak <= 0:
            return 0.0
        return min(self.outage_pause_max, self.poll_interval * (2.0 ** min(streak - 1, 30)))

    def subjects_on_hold(self) -> list[str]:
        """Subjects the claim leaves out: refused, and not known to be taken again."""
        now = time.monotonic()
        return sorted(
            subject
            for subject, hold in self._held_subjects.items()
            if not hold.released and (self._uncovered is not None or hold.next_check > now)
        )

    def _hold_subject(self, subject: str) -> None:
        known = self._held_subjects.get(subject)
        refusals = known.refusals + 1 if known else 1
        pause = self._pause(refusals)
        now = time.monotonic()
        tried_at = known.tried_at if known else float("-inf")
        self._held_subjects[subject] = _SubjectHold(refusals, now + pause, tried_at=tried_at)
        if subject == self._on_trial:
            self._on_trial, self._next_trial = None, now + self.outage_pause_max
        logger.warning(
            "outbox subject held (%s): not taken by the sahool stream: %s; its events wait with "
            "their attempts kept, next check in %.1fs",
            SUBJECT_HOLD_REASON,
            subject,
            pause,
        )

    async def _recheck_held_subjects(self) -> None:
        """Asks the stream, once for all of them, about the held subjects when a check is due.

        Called before each claim and between the publishes of a batch, so slow acknowledgements
        do not put it off past the life of the marks it renews.

        Nothing is published to find out: with anyone subscribed to ``sahool.events.>`` an
        uncovered publish waits out its 5 s timeout, and a dozen held subjects then took every
        batch from the healthy events. Without an answer they stay held, and ``_choose_trial``
        takes over until there is one.
        """
        if self._uncovered is None or not self._held_subjects:
            return
        now = time.monotonic()
        held = sorted(s for s, h in self._held_subjects.items() if not h.released)
        if now < self._ask_after or all(self._held_subjects[s].next_check > now for s in held):
            return
        refused = await self._uncovered(held)
        now = time.monotonic()
        if refused is None:
            self._unanswered += 1
            self._ask_after = now + self._pause(self._unanswered)
            return
        self._unanswered, self._ask_after = 0, float("-inf")
        still = [s for s in held if s in refused]
        for subject in held:
            hold = self._held_subjects[subject]
            hold.released = subject not in refused
            hold.refusals += subject in refused
            hold.next_check = now + self._pause(hold.refusals)
        if len(still) < len(held):
            logger.info(
                "outbox subjects taken again by the sahool stream: %s",
                ", ".join(s for s in held if s not in refused),
            )
        if not still:
            return
        logger.warning(
            "outbox subjects still held (%s): the sahool stream does not take %s",
            SUBJECT_HOLD_REASON,
            ", ".join(still),
        )
        await self._renew_hold_marks(still)

    def _choose_trial(self) -> None:
        """While the stream gives no answer: which held subject may be published to find out?

        One at a time, those never tried first. A delivery ends its hold and lets the next one
        follow at once; a refusal, which can cost the publish timeout, ends the turn for all of
        them for ``outage_pause_max``. A subject with no row to send just now (in backoff, behind
        another held subject) passes its turn on.
        """
        subject = self._on_trial
        if subject is not None:
            hold = self._held_subjects.get(subject)
            if hold is not None and hold.released:
                if self._last_batch >= self.batch_size:
                    return  # older events filled the batch; its turn is still to come
                hold.released = not self._unanswered
            self._on_trial = None
        now = time.monotonic()
        if self._try_anyway is None or not self._unanswered or now < self._next_trial:
            return
        waiting = [s for s, h in self._held_subjects.items() if not h.released]
        if waiting:
            subject = min(waiting, key=lambda s: (self._held_subjects[s].tried_at, s))
            self._held_subjects[subject].released = True
            self._held_subjects[subject].tried_at = now
            self._try_anyway(subject)
            self._on_trial = subject

    async def _renew_hold_marks(self, subjects: list[str]) -> None:
        async with self._borrow(None) as conn:
            await conn.execute(
                _OUTBOX_RENEW_HOLD_SQL, self.max_retries, subjects, SUBJECT_HOLD_REASON
            )

    async def _process_batch(self) -> int:
        """يأخذ batch من الـpending events ويرسلها.

        يستعير اتّصالاً من الـpool **لـTX-1 وحدَها** (التقاطٌ ووسمٌ بـ`claim_token`
        ثمّ commit)، ثمّ يُعيده إلى المسبح **قبل** أيّ نشرٍ على الشبكة. ما يمنع
        الإرسالَ المزدوج بين العمّال هو الرمزُ المُثبَّت والإجارة، لا قفلٌ ولا معاملةٌ
        ولا اتّصالٌ محتجَز — والنشرُ وخطواتُ القاعدة القصيرة حوله في `_send_one`.

        **ولمَ يُعاد الاتّصالُ قبل الحلقة**
        (`OUTBOX-BATCH-HOLDS-A-POOLED-CONNECTION-ACROSS-THE-NETWORK-01`): كانت الحلقةُ قد خرجت من `conn.transaction()` ولم تخرج من `pool.acquire()`،
        فبقي اتّصالُ المسبح مستعاراً طوال نشر الدُّفعة تسلسليّاً — ٥٠ نشراً على الشبكة.
        فتباطؤُ الوسيط يحبس اتّصالاً لا يحتاجه أحدٌ أثناء الانتظار، ومسبحٌ صغير يجوع.

        عابر للمستأجِرين بالتصميم: لا يُضبط app.current_tenant هنا قصداً (يُرسِل
        أحداث كلّ المستأجِرين). تحت الدور المُقيَّد (sahool_app: NOBYPASSRLS, FORCE
        RLS) سيُرجع هذا صفر صفوف؛ لذا يحتاج هذا العامل دوراً خدميّاً مخصّصاً
        (BYPASSRLS) عند نشر الدور المُقيَّد — متابعة نشر، لا تغيير سلوك هنا.
        """
        await self._recheck_held_subjects()
        self._choose_trial()
        self._last_batch = 0
        async with self.pool.acquire() as conn:
            token = uuid.uuid4()
            # ── TX-1: الإجارةُ تُثبَّت بـcommit، ثمّ تُغلَق المعاملة قبل أيّ شبكة ──
            # `WORKER-CLAIM-NOT-PINNED-BY-A-TRANSACTION-01`: كانت المعاملةُ تلفّ
            # الدُّفعةَ كلَّها فتحبس أقفالَ الصفوف **أثناء النشر**. الأقفالُ هنا لا
            # تُحتجَز إلّا لحظةَ الوسم بالرمز؛ ما يحمي بعدها هو `claim_token` لا القفل.
            #
            # OUTBOX-EVENT-INTEGRITY-01. One claimer at a time: the ready prefix of each
            # aggregate is computed from a snapshot, so two relays claiming at once could each
            # take a different stretch of one aggregate. The lock is held for this transaction
            # only (milliseconds), never across the network, and only ids cross the wire in it:
            # the server can always end a session that stops here (`OUTBOX_CLAIM_*`).
            try:
                async with conn.transaction():
                    await conn.execute(
                        _OUTBOX_CLAIM_BOUNDS_SQL,
                        str(OUTBOX_CLAIM_IDLE_TIMEOUT_MS),
                        str(OUTBOX_CLAIM_STATEMENT_TIMEOUT_MS),
                        str(OUTBOX_CLAIM_LOCK_TIMEOUT_MS),
                    )
                    await conn.fetchval(_OUTBOX_CLAIM_LOCK_SQL)
                    ids = await self._claimable_ids(conn)
                    if not ids:
                        return 0
                    # الوسمُ بالرمز داخل TX-1: بعد الـcommit تصير المطالبةُ **مُثبَّتة**
                    # بالبيانات لا بالقفل، فيجوز إغلاقُ المعاملة والخروجُ إلى الشبكة.
                    await conn.execute(
                        """
                        UPDATE event_outbox
                        SET claim_token = $1, claimed_by = $2,
                            lease_until = NOW() + make_interval(secs => $3::float8)
                        WHERE outbox_id = ANY($4::bigint[])
                        """,
                        token,
                        self._worker_id,
                        float(self.LEASE_SECONDS),
                        ids,
                    )
            except Exception as exc:  # noqa: BLE001 — only the lock's own timeout is handled
                if not _is_lock_timeout(exc):
                    raise
                logger.warning(
                    "outbox claim gave its turn up: no lock within %s ms",
                    OUTBOX_CLAIM_LOCK_TIMEOUT_MS,
                )
                return 0
            rows = await conn.fetch(
                """
                SELECT o.outbox_id, o.event_id, o.nats_subject, o.retry_count,
                       e.event_type, e.entity_type, e.entity_id, e.tenant_id,
                       e.payload, e.occurred_at, e.schema_version,
                       -- v318 columns read through to_jsonb so a database not yet at v318 still
                       -- relays (NULL threads) instead of failing the query.
                       to_jsonb(e) ->> 'correlation_id' AS correlation_id,
                       to_jsonb(e) ->> 'causation_id' AS causation_id
                FROM event_outbox o
                JOIN events e ON e.event_id = o.event_id
                WHERE o.outbox_id = ANY($1::bigint[]) AND o.claim_token = $2
                ORDER BY o.outbox_id
                """,
                ids,
                token,
            )

        # ── الشبكةُ خارج كلّ معاملة **وخارج المسبح**: لا قفلَ صفٍّ ولا معاملةٌ مفتوحةٌ ولا
        # اتّصالٌ مستعارٌ أثناء I/O. `None` يعني «استعِر لكلّ خطوة قاعدةٍ قصيرة وأعِد».
        return await self._send_batch(rows, token)

    async def _send_batch(self, rows, token) -> int:
        """Publishes the leased rows in order; returns how many were dealt with.

        A batch may hold several consecutive rows of one aggregate (its ready prefix, in
        outbox_id order). Once one of them is not delivered here (it failed, or its lease was
        lost to another relay), the rest of that aggregate in this batch is given back
        unattempted: a later event never overtakes an earlier one. The same goes for every
        other row of a subject the stream has just refused.
        """
        stopped: set[str] = set()
        refused: set[str] = set()
        held_back = []
        self._last_batch = len(rows)
        for index, row in enumerate(rows):
            await self._recheck_held_subjects()
            key = _row_aggregate_key(row)
            if key in stopped or row["nats_subject"] in refused:
                stopped.add(key)
                held_back.append(row)
                continue
            outcome = await self._send_one(None, row, token)
            if outcome == OUTCOME_BROKER_UNAVAILABLE:
                # The broker is down: the rest of the batch is not attempted (each would only
                # wait out its own timeout) and goes back to the pool now, not at lease expiry.
                await self._release_unattempted(held_back + list(rows[index + 1 :]), token)
                self.outage_streak += 1
                return index + 1
            if outcome == OUTCOME_SUBJECT_HELD:
                self.outage_streak = 0  # the stream answered: this is no outage
            if outcome in (OUTCOME_SUBJECT_HELD, OUTCOME_SUBJECT_UNCONFIRMED):
                refused.add(row["nats_subject"])
                self._hold_subject(row["nats_subject"])
            if outcome == OUTCOME_PUBLISHED:
                self.outage_streak = 0
                if self._held_subjects.pop(row["nats_subject"], None):
                    logger.info("outbox subject resumed: %s", row["nats_subject"])
            elif outcome != OUTCOME_SKIPPED:
                stopped.add(key)
        await self._release_unattempted(held_back, token)

        return len(rows)

    async def _claimable_ids(self, conn) -> list[int]:
        """The rows to lease, oldest first: a ready and lockable PREFIX of each aggregate.

        A row is claimable when it and every earlier held row of its aggregate are ready (not
        leased, not waiting out a backoff: TRUE backoff, the SQL form of
        ``outbox_backoff_seconds``; a row never attempted is ready at once) and were locked
        here. Dead rows (retry_count >= limit) are not held and do not block. With v318 the
        window reads event_outbox.aggregate_key only: the held set, never the events history
        (the per-row anti-join took 422 s on 30k held rows). Before v318 the aggregate is read
        from events, the same rule.

        A row some other session has locked (an operator, a late lease renewal) keeps its
        aggregate back, never the others: when nothing else was takeable, the next round
        leaves those aggregates out.
        """
        keyed = await _outbox_has_aggregate_key(conn)
        left_out: list[str] = []
        for _ in range(OUTBOX_CLAIM_ROUNDS):
            found = await conn.fetch(
                _outbox_claim_sql(keyed, bool(left_out)),
                self.max_retries,
                self.batch_size,
                OUTBOX_BACKOFF_MAX_SECONDS,
                OUTBOX_BACKOFF_BASE_SECONDS,
                left_out,
                self.subjects_on_hold(),
            )
            ids = [r["outbox_id"] for r in found if not r["missing"]]
            if ids or not found:
                return ids
            left_out = sorted(set(left_out) | {r["aggregate"] for r in found})
        return []

    async def _release_unattempted(self, rows, claim_token) -> None:
        """Releases the leases of claimed rows that were not attempted — CAS on the token."""
        ids = [r["outbox_id"] for r in rows]
        if not ids or claim_token is None:
            return
        async with self._borrow(None) as conn:
            await conn.execute(
                """
                UPDATE event_outbox
                SET claim_token = NULL, claimed_by = NULL, lease_until = NULL
                WHERE outbox_id = ANY($1::bigint[]) AND claim_token = $2
                """,
                ids,
                claim_token,
            )

    async def _send_one(self, lent, row, claim_token=None):
        """يرسل event واحد إلى NATS مع retry tracking + تعاضُد استهلاك (idempotent).

        التعاضُد (P1): تسليم الـoutbox at-least-once (صفّ مُرسَل قبيل تعطّل قبل وسمه
        'sent' يُعاد). والمطالبةُ عبر processed_events تقع **بعد** النشر (TX-2) لا قبله —
        التفصيلُ أدناه، والسببُ أنّ تثبيتَها قبله يُنتِج «معالَجاً بلا نشر».

        **الترتيبُ تغيّر مع `v233`، ومعه الضمانة** — والوصفُ هنا يصف ما يقع الآن لا
        ما كان. كان النشرُ داخل SAVEPOINT مع المطالبة والوسم، فكانت الأقفالُ محتجَزةً
        أثناء I/O الشبكة (`WORKER-CLAIM-NOT-PINNED-BY-A-TRANSACTION-01`). صار:

          TX-1 (في `_process_batch`): التقاطٌ ووسمٌ بـ`claim_token` ثمّ **commit**،
              ثمّ يُعاد اتّصالُ المسبح قبل أيّ نشر.
          تجديد: `lease_until` يُمدَّد بشرط الرمز لحظةَ بدء نشر **هذا** الصفّ؛ فقدُه
              ⇒ لا نشر (`_renew_lease_if_held`).
          الشبكة: `publish` خارج كلّ معاملة — لا قفلَ صفٍّ ولا اتّصالٌ محبوس.
          TX-2: `claim_event` + وسمُ 'sent' بشرط `claim_token` (CAS).

        وكلُّ خطوة قاعدةٍ تستعير اتّصالاً بـ`_borrow` وتُعيده؛ `lent` المُمرَّر (غيرُ
        `None`) يُستعمَل كما هو للمُستدعي المباشر.

        **وما تغيّر في الضمانة صراحةً:** لم تعد المطالبةُ والنشرُ ذرّيَّين. تعطّلٌ بين
        النشر وTX-2 يترك صفّاً منشوراً غيرَ موسوم، فتنقضي إجارتُه ويُعاد نشرُه —
        **at-least-once**، يحسمه المستهلك بـ`event_id`. وهذا أخفُّ من البديل: لو
        ثُبِّتت المطالبةُ قبل النشر بـcommit لكان تعطّلٌ بينهما يُنتِج «معالَجاً بلا
        نشر» أي **فقدَ حدث**. فالمطالبةُ (`processed_events`) بقيت في TX-2 بعد النشر.

        **ولمَ رمزٌ ولا تكفي الحالة:** إجارةٌ تنقضي أثناء نشرٍ بطيء يلتقطها عاملٌ ثانٍ؛
        فلو كان الإنهاءُ بالحالة وحدَها لوسَم الأوّلُ (المتأخّر) صفّاً صار لغيره.

        السجلّ الجنائيّ (v19.5-4): كلّ محاولة (نجاح/تخطٍّ/فشل) تُلحِق صفّاً في
        outbox_delivery_attempts (attempt_no = retry_count+1) داخل نفس معاملة تحديث
        الحالة (ذرّيّ)، لكن fail-safe: فشل التسجيل لا يكسر التسليم (راجع
        _record_delivery_attempt).
        """
        attempt_no = row["retry_count"] + 1
        envelope = outbox_envelope(row)
        headers = outbox_headers(envelope)

        try:
            async with self._borrow(lent) as conn:
                # ── تجديدُ الإجارة قبل النشر لا عند الالتقاط وحدَه ─────────────────
                # `OUTBOX-LEASE-IS-GRANTED-TO-A-WHOLE-BATCH-BUT-SPENT-SERIALLY-01`:
                # الإجارةُ تُمنَح للدُّفعة كلِّها في TX-1 وتُنفَق تسلسليّاً، فقد تنقضي
                # إجارةُ آخرِ الصفوف قبل أن يبدأ نشرُها بلا أن يبطؤ نشرٌ مفرد. فتُجدَّد
                # هنا بـCAS على الرمز — ومَن فقدها (التقطه عاملٌ آخر) لا ينشر أصلاً.
                if not await self._renew_lease_if_held(conn, row, claim_token):
                    return
                # ── تعاضُدٌ قبل الأثر: **سؤالٌ** لا ادّعاء ────────────────────────
                # صفٌّ ثانٍ يحمل `event_id` سبق نشرُه لا يُنشَر ثانيةً. الفحصُ قرائيٌّ
                # (`event_already_claimed`) فلا يحجز شيئاً — وكتابةُ المطالبة تبقى بعد
                # النشر كي لا يُبتلَع حدثٌ فشل نشرُه. حدُّ الفحص مُعلَنٌ عند الدالّة.
                if await event_already_claimed(conn, row["event_id"]):
                    async with conn.transaction():
                        if not await self._mark_sent_if_lease_held(conn, row, claim_token):
                            return
                        await self._record_delivery_attempt(
                            conn,
                            row,
                            attempt_no=attempt_no,
                            outcome="skipped",
                            error=None,
                        )
                    return OUTCOME_SKIPPED

            # **النشرُ خارج كلّ معاملة وبلا اتّصالٍ مستعار** — جوهرُ
            # `WORKER-CLAIM-NOT-PINNED-BY-A-TRANSACTION-01` و
            # `OUTBOX-BATCH-HOLDS-A-POOLED-CONNECTION-ACROSS-THE-NETWORK-01`: لا قفلَ صفٍّ
            # ولا معاملةٌ مفتوحةٌ ولا اتّصالُ مسبحٍ محتجَزٌ أثناء I/O الشبكة. ما يحمي
            # الصفَّ هنا `claim_token` المُثبَّت في TX-1 والمُجدَّد أعلاه.
            #
            # **ومعرّفُ الرسالة هو `event_id`** (C-19): هويّةُ الحدث الثابتة (`events.event_id`
            # المفتاح الأساسيّ، v11) لا `outbox_id` ولا رمزُ الإجارة — فإعادةُ نشرِ الصفِّ
            # نفسِه بعد تعطّلٍ بين PubAck وTX-2، أو صفٌّ ثانٍ للحدث نفسِه، تحمل المعرّفَ
            # ذاتَه فتُسقطها نافذةُ تكرار JetStream. نافذةٌ محدودة زمنيّاً: تُضيّق التكرار
            # ولا تمنحه exactly-once؛ وبعدها يحسمه المستهلكُ بإيصالاته هو.
            body = json.dumps(envelope).encode()
            if self._publish_takes_headers:
                await self.publish(
                    row["nats_subject"], body, msg_id=str(row["event_id"]), headers=headers
                )
            else:
                await self.publish(row["nats_subject"], body, msg_id=str(row["event_id"]))

            # ── TX-2: الإنهاءُ بـCAS على الرمز ──────────────────────────────────
            # **ولمَ رمزٌ ولا تكفي الحالة:** لو انقضت الإجارةُ أثناء نشري فالتقط صفّاً
            # عاملٌ ثانٍ ونشره، فإنهائي بالحالة وحدَها كان سيسم صفّاً يملكه غيري.
            # `claim_token = $2` يجعل الإنهاء يخصّ صاحبَه — ومَن فقد إجارتَه لا يكتب.
            async with self._borrow(lent) as conn, conn.transaction():
                await claim_event(conn, row["event_id"])
                if not await self._mark_sent_if_lease_held(conn, row, claim_token):
                    # فُقِدت الإجارة: عاملٌ آخرُ يملك الصفَّ الآن. لا نكتب حالتَه ولا
                    # نُسجّل محاولةً باسمه — والحدثُ منشورٌ مرّتين، وهو at-least-once
                    # يحسمه المستهلك بـ`event_id`.
                    return
                await self._record_delivery_attempt(
                    conn,
                    row,
                    attempt_no=attempt_no,
                    outcome="published",
                    error=None,
                )
            return OUTCOME_PUBLISHED
        except Exception as e:
            err_msg = f"{type(e).__name__}: {str(e)[:200]}"
            verdict = failure_disposition(e, row["retry_count"], self.max_retries)
            if verdict is None:
                if _subject_not_covered(e):
                    await self._hold(lent, row, claim_token, str(e))
                    if _subject_unconfirmed(e):
                        return OUTCOME_SUBJECT_UNCONFIRMED
                    return OUTCOME_SUBJECT_HELD
                await self._hold(lent, row, claim_token, f"BROKER_UNAVAILABLE: {err_msg}")
                return OUTCOME_BROKER_UNAVAILABLE
            new_retry, new_status = verdict
            # اتّصالٌ يُستعار لخطوة الإسناد وحدَها ويُعاد — لا يمتدّ عبر الشبكة.
            async with self._borrow(lent) as conn:
                failed_mark = await conn.execute(
                    """
                    UPDATE event_outbox
                    SET retry_count = $1, last_attempt_at = NOW(),
                        last_error = $2, status = $3,
                        claim_token = NULL, claimed_by = NULL, lease_until = NULL
                    WHERE outbox_id = $4 AND claim_token IS NOT DISTINCT FROM $5
                    """,
                    new_retry,
                    err_msg,
                    new_status,
                    row["outbox_id"],
                    claim_token,
                )
                if str(failed_mark).endswith(" 0"):
                    logger.warning(
                        "outbox lease lost before failure attribution: outbox_id=%s event_id=%s",
                        row["outbox_id"],
                        row["event_id"],
                    )
                    return
                # السجلّ الجنائيّ: صفّ محاولة فاشلة (attempt_no = new_retry المُتزايد) مع
                # نصّ الخطأ — يُثبَّت مع تحديث retry أعلاه (خارج SAVEPOINT، لا يُتراجَع عنه).
                await self._record_delivery_attempt(
                    conn, row, attempt_no=new_retry, outcome="failed", error=err_msg
                )
            if new_status == "failed":
                # حدث ميّت (DLQ): استُنفدت المحاولات. تصعيد ERROR ليلتقطه الرصد/التنبيه
                # — يبقى في event_outbox (status='failed') لإعادة جدولته عبر
                # requeue_dead_letter بعد إصلاح السبب (راجع v_event_dead_letter).
                # exc_info مرّة واحدة عند النفاد (لا في كلّ محاولة) — يحفظ stack
                # trace للسبب الجذريّ دون إغراق السجلّات.
                logger.error(
                    "DEAD_LETTER outbox_id=%s event=%s بعد %s محاولة: %s",
                    row["outbox_id"],
                    row["event_type"],
                    self.max_retries,
                    err_msg,
                    exc_info=True,
                )
            else:
                logger.warning(f"outbox send failed ({new_retry}/{self.max_retries}): {err_msg}")

    async def _hold(self, lent, row, claim_token, msg: str) -> None:
        """Not this event's fault: keep the row as it is and give it back (CAS on the token).

        ``retry_count`` and ``status`` are not touched, so an outage or a narrowed stream never
        walks the row toward the dead letter. ``last_attempt_at`` is set so the row's own
        backoff gate applies; the failure is recorded for the forensic trail.
        """
        async with self._borrow(lent) as conn:
            held = await conn.execute(
                """
                UPDATE event_outbox
                SET last_attempt_at = NOW(), last_error = $1,
                    claim_token = NULL, claimed_by = NULL, lease_until = NULL
                WHERE outbox_id = $2 AND claim_token IS NOT DISTINCT FROM $3
                """,
                msg,
                row["outbox_id"],
                claim_token,
            )
            if not str(held).endswith(" 0"):
                await self._record_delivery_attempt(
                    conn, row, attempt_no=row["retry_count"] + 1, outcome="failed", error=msg
                )
        logger.warning(
            "outbox relay held, attempts kept: outbox_id=%s %s",
            row["outbox_id"],
            msg,
        )

    async def _mark_sent_if_lease_held(self, conn, row, claim_token) -> bool:
        """وسمُ الصفّ ``'sent'`` **بشرط الرمز** (CAS) — False إن فُقِدت الإجارة.

        **ولمَ رمزٌ ولا تكفي الحالة:** لو انقضت الإجارةُ أثناء نشري فالتقط الصفَّ
        عاملٌ ثانٍ ونشره، فإنهائي بالحالة وحدَها كان سيسم صفّاً يملكه غيري.
        شرطُ الرمز في ``WHERE`` يجعل الإنهاء يخصّ صاحبَه — ومَن فقد إجارتَه لا يكتب.
        والمقارنةُ غيرُ المُميِّزة للعدم (لا ``=``) كي يعمل المسارُ بلا إجارة
        (رمزٌ خالٍ) أيضاً، وهو ما يفعله الاستدعاءُ المباشر.

        **ولا يُكتَب نصُّ الشرط هنا نثراً:** الشاهدُ يعدّ وروداتِه في جسمَي الدالّتين،
        فذِكرُه في سطرٍ وثائقيٍّ يُبقي العدَّ صحيحاً بعد إزالته من الـSQL — أي يُبطِل
        التكذيب. قِيس ذلك: الطفرةُ نجت حتّى حُذِف النصُّ من هنا.

        **ودالّةٌ واحدةٌ لا نسختان:** كان الـSQL مكرّراً في مسارَي «نُشِر» و«تُخُطّي»،
        فصار نصُّه يتكرّر في الملفّ — و`guard_mutation_guard` رفض الزرعَ لأنّ مرساةَ
        الطفرة لم تعد وحيدة (`سلسلة الطفرة تتكرّر 2 مرّات`). التكرارُ لم يكن خطأً
        دلاليّاً، لكنّه أعمى أداةَ التكذيب — فالتوحيدُ يخدم الاثنين معاً.
        """
        marked = await conn.execute(
            """
            UPDATE event_outbox
            SET status = 'sent', sent_at = NOW(), last_error = NULL,
                claim_token = NULL, claimed_by = NULL, lease_until = NULL
            WHERE outbox_id = $1 AND claim_token IS NOT DISTINCT FROM $2
            """,
            row["outbox_id"],
            claim_token,
        )
        if marked.endswith(" 0"):
            # صمتٌ هنا كان سيُخفي سبباً حقيقيّاً لبقاء صفٍّ بلا وسم.
            logger.warning(
                "outbox lease lost before finish: outbox_id=%s event_id=%s",
                row["outbox_id"],
                row["event_id"],
            )
            return False
        return True

    @_asynccontextmanager
    async def _borrow(self, lent):
        """اتّصالٌ لخطوة قاعدةٍ **قصيرة** واحدة — المُعار إن مُرِّر، وإلّا من المسبح ويُعاد.

        `OUTBOX-BATCH-HOLDS-A-POOLED-CONNECTION-ACROSS-THE-NETWORK-01`: `_process_batch`
        يُمرِّر `None` فيُستعار الاتّصالُ لكلّ خطوةٍ (تجديد · TX-2 · إسناد فشل) ويُعاد
        قبل النشر وبعده، فلا يُحتجَز أثناء الشبكة. والمُستدعي المباشر الذي يُمرِّر
        اتّصالاً يحتفظ بسلوكه القديم: يُستعمَل ما أعاره ولا يُلمَس المسبح.
        """
        if lent is not None:
            yield lent
        else:
            async with self.pool.acquire() as c:
                yield c

    async def _renew_lease_if_held(self, conn, row, claim_token) -> bool:
        """يُمدّد إجارةَ الصفّ **لحظةَ بدء نشره** بشرط الرمز — False إن فُقِدت.

        `OUTBOX-LEASE-IS-GRANTED-TO-A-WHOLE-BATCH-BUT-SPENT-SERIALLY-01`: TX-1 تمنح
        `LEASE_SECONDS` للدُّفعة كلِّها دفعةً واحدة، والنشرُ تسلسليّ — فخمسون صفّاً
        بثانيتين لكلٍّ تستهلك ~١٠٠ث من إجارةِ ٦٠ث قبل أن يبدأ آخرُها. فتُجدَّد هنا
        لكلّ صفٍّ قبل نشره: المدّةُ تحكم **نشراً واحداً** لا انتظارَ الدور.

        وتجديدٌ لم يمسّ صفّاً يعني أنّ الإجارة انقضت والتقطه عاملٌ آخر (رمزٌ غيرُ
        رمزي) أو أنهاه: لا يُنشَر من هنا — ذاك صاحبُه الآن. والضمانةُ تبقى
        at-least-once، وشرطا الإنهاء والإسناد بالرمز باقيان كما هما.

        بلا رمز (استدعاءٌ مباشرٌ بلا إجارة) لا إجارةَ تُجدَّد: يمرّ كما كان.
        """
        if claim_token is None:
            return True
        renewed = await conn.execute(
            """
            UPDATE event_outbox
            SET lease_until = NOW() + make_interval(secs => $1::float8)
            WHERE outbox_id = $2 AND claim_token IS NOT DISTINCT FROM $3
            """,
            float(self.LEASE_SECONDS),
            row["outbox_id"],
            claim_token,
        )
        if str(renewed).endswith(" 0"):
            logger.warning(
                "outbox lease lost before publish: outbox_id=%s event_id=%s",
                row["outbox_id"],
                row["event_id"],
            )
            return False
        return True

    async def _record_delivery_attempt(
        self, conn, row, *, attempt_no: int, outcome: str, error: str | None
    ) -> None:
        """يُلحِق صفّاً في outbox_delivery_attempts (سجلّ جنائيّ append-only، v19.5-4).

        صفّ لكلّ محاولة تسليم فردية (طابع زمنيّ/موضوع/نتيجة/خطأ) — يكمّل حالة
        event_outbox المُجمَّعة (retry_count + last_error الواحد) بأثر لا يُدهَس؛ فبعد
        المحاولة #3 يبقى خطأ #2 مرئيّاً للتشخيص (DLQ).

        ذرّيّ لكن fail-safe: الإدراج داخل SAVEPOINT متداخل (conn.transaction())، فإن
        فشل (مثلاً قبل تطبيق هجرة v140) يُرجَع SAVEPOINT وحده — لا يُفسِد معاملة
        التسليم (وسم 'sent'/retry يبقى مُثبَّتاً) ولا يُرفَع الاستثناء. التسجيل مساعِد
        رصديّ، فشله لا يُبطل تسليماً تمّ فعلاً.
        """
        tenant_id = row["tenant_id"]
        try:
            async with conn.transaction():  # SAVEPOINT معزول: فشل التسجيل لا يكسر التسليم
                await conn.execute(
                    """
                    INSERT INTO outbox_delivery_attempts
                        (outbox_id, tenant_id, attempt_no, subject, outcome, error)
                    VALUES ($1, $2::uuid, $3, $4, $5, $6)
                    """,
                    row["outbox_id"],
                    str(tenant_id) if tenant_id is not None else None,
                    attempt_no,
                    row["nats_subject"],
                    outcome,
                    error,
                )
        except Exception as log_exc:  # noqa: BLE001 — رصديّ فقط، لا يُبطل التسليم
            logger.warning(
                "outbox delivery-attempt log insert failed (non-fatal) outbox_id=%s: %s",
                row["outbox_id"],
                log_exc,
            )

    # ─── Dead-letter (DLQ) inspect / requeue ────────────────────

    async def list_dead_letter(self, conn, limit: int = 500) -> dict[str, Any]:
        """يُحصي الصفوف الميّتة (status='failed' AND retry_count>=max) ويُرجع عيّنة.

        صفّ ميّت = استُنفدت محاولاته فلم يعد SELECT الرئيسيّ يلتقطه. الـSQL أدنويّ
        (فلتر + ترتيب + حدّ)؛ تشكيل الخرج عبر dead_letter_summary النقيّة.
        """
        recs = await conn.fetch(
            """
            SELECT outbox_id, event_id, nats_subject, retry_count,
                   last_error, last_attempt_at
            FROM event_outbox
            WHERE status = 'failed' AND retry_count >= $1
            ORDER BY last_attempt_at DESC NULLS LAST
            LIMIT $2
            """,
            self.max_retries,
            limit,
        )
        return dead_letter_summary([dict(r) for r in recs])

    async def requeue_dead_letter(self, conn, outbox_id: int | None = None) -> int:
        """يعيد جدولة الصفوف الميّتة → pending (retry_count=0, last_attempt_at=NULL).

        ``outbox_id`` محدّد ⇒ صفّ واحد، أو None ⇒ كلّ الصفوف الميّتة. يُرجع عدد
        الصفوف المُعاد جدولتها كي يلتقطها العامل في الدورة التالية فوراً.
        """
        if outbox_id is not None:
            status = await conn.execute(
                """
                UPDATE event_outbox
                SET status = 'pending', retry_count = 0,
                    last_attempt_at = NULL, last_error = NULL
                WHERE outbox_id = $1 AND status = 'failed' AND retry_count >= $2
                """,
                outbox_id,
                self.max_retries,
            )
        else:
            status = await conn.execute(
                """
                UPDATE event_outbox
                SET status = 'pending', retry_count = 0,
                    last_attempt_at = NULL, last_error = NULL
                WHERE status = 'failed' AND retry_count >= $1
                """,
                self.max_retries,
            )
        # asyncpg execute يُرجع نصّاً مثل "UPDATE 3" — استخرج العدد.
        try:
            return int(str(status).rsplit(" ", 1)[-1])
        except (ValueError, IndexError):
            return 0
