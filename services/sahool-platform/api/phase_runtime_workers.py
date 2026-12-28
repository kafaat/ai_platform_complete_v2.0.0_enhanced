"""Phase 9-12 runtime workers.

These workers turn the Phase 9-12 persistence tables from auditable facades into
runtime queues.  They are conservative by design: if an external dependency
(NATS, plugin executor, model serving backend, physical adapter) is not
configured, the worker records a blocked/retry state instead of pretending the
side effect happened.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from collections.abc import Iterable
from typing import Any

import asyncpg

from shared.broker_url import broker_unavailable, is_event_subject, valid_puback_sequence
from shared.nats_stream_contract import STREAM_NAME
from shared.runtime_worker_contracts import (
    RUNTIME_EVENT_ENVELOPE_COLUMNS,
    build_actuator_worker_action,
    build_model_promotion_action,
    build_model_rollback_action,
    build_outbox_action,
    build_plugin_worker_action,
    env_bool,
    has_plugin_sandbox_policy,
    parse_json_env,
    runtime_event_envelope,
    runtime_event_subject,
)
from shared.startup_retry import retry_startup_connect

Json = dict[str, Any]


def _json(value: Any) -> str:
    return json.dumps(value or {}, default=str, ensure_ascii=False)


async def _connect() -> asyncpg.Pool:
    database_url = os.getenv("JOBS_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("JOBS_DATABASE_URL is required for Phase runtime workers")
    # RESTART-POLICY-BYPASSES-DEPENDS-ON-HEALTH-01: a restart-policy restart does not
    # wait for Postgres; transient refusals are retried, configuration errors are not.
    return await retry_startup_connect(
        asyncpg.create_pool,
        dsn=database_url,
        min_size=1,
        max_size=int(os.getenv("WORKER_DB_POOL_MAX", "4")),
        startup_what="phase runtime worker database",
    )


async def _set_tenant(conn: Any, tenant_id: Any) -> None:
    if tenant_id:
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant_id))
        await conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant_id))


# ── WORKER-CLAIM-NOT-PINNED-BY-A-TRANSACTION-01 ─────────────────────────────
#
# `FOR UPDATE SKIP LOCKED` في اتّصالٍ بوضع autocommit **لا يُثبِّت مطالبة**: القفلُ
# يُحرَّر فور انتهاء عبارة `SELECT`، فيلتقط عاملٌ ثانٍ الصفوفَ نفسَها. والمقيس أنّ
# هذا الملفّ يحمل ستّةَ مواضع `SKIP LOCKED` و**صفرَ** `conn.transaction()`.
#
# وأخطرُها `run_actuator_once`: يطالِب ثمّ ينشر `sahool.actuator.dispatch.requested`
# — فالعطلُ ليس مجرّداً، بل **طلبُ إرسالٍ فيزيائيٍّ مرّتين للأمر نفسه**.
#
# والعلاجُ ليس إطالةَ المعاملة حتّى تشمل النشر: ذلك يُعيد نمطَ `event_bus.py` الذي
# يحبس الأقفالَ أثناء I/O شبكيّ. بل فصلٌ ثلاثيّ — TX-1 مطالبةٌ تُثبَّت بـcommit ·
# الشبكةُ خارج أيّ معاملة · TX-2 إنهاءٌ بـCAS على `claim_token`.
#
# **ولمَ رمزٌ ولا تكفي الحالة:** عند انتهاء الإجارة يُعيد عاملٌ ثانٍ المطالبة. فلو
# كان شرطُ الإنهاء `status='claimed'` وحدَه لأنهى الأوّلُ **مطالبةَ الثاني** ظانّاً
# أنّها مطالبتُه. الرمزُ يجعل الشرطَ هويّةً لا حالة.

_LEASE_SECONDS = int(os.getenv("WORKER_CLAIM_LEASE_SECONDS", "300"))


def _worker_identity() -> str:
    """هويّةٌ تُميّز العاملَ في السجلّ — للتشخيص لا للصحّة."""
    return f"{os.getenv('HOSTNAME', 'worker')}:{os.getpid()}"


async def claim_batch(
    conn: Any,
    *,
    table: str,
    columns: str,
    where: str,
    order_by: str = "created_at",
    batch_size: int,
    params: Iterable[Any] = (),
) -> list[Any]:
    """TX-1: يُطالِب دفعةً ويُثبِّتها بـcommit، ثمّ يُعيدها بـ``claim_token``.

    المطالبةُ والالتقاطُ في عبارةٍ واحدة داخل معاملةٍ صريحة: الصفوفُ المُختارة
    تُقفَل، تُوسَم، ثمّ يُغلَق كلُّ ذلك بـcommit **قبل أيّ عملٍ شبكيّ**. فما إن
    ينتهي هذا حتّى تكون الصفوفُ خارج نطاق `where` — لأنّ `claim_token` صار غيرَ
    فارغ — فلا يلتقطها عاملٌ ثانٍ.
    """
    extra = list(params)
    lease_arg = len(extra) + 1
    by_arg = len(extra) + 2
    limit_arg = len(extra) + 3
    rows = await conn.fetch(
        f"""
        WITH claimed AS (
            SELECT id FROM {table}
            WHERE ({where}) AND claim_token IS NULL
            ORDER BY {order_by}
            LIMIT ${limit_arg}
            FOR UPDATE SKIP LOCKED
        )
        UPDATE {table} AS t
        SET claim_token = gen_random_uuid(),
            claimed_by  = ${by_arg},
            lease_until = now() + make_interval(secs => ${lease_arg})
        FROM claimed
        WHERE t.id = claimed.id
        RETURNING {columns}, t.claim_token
        """,  # noqa: S608 - أسماءُ الجداول والأعمدة ثوابتُ نداءٍ داخليّة لا مُدخَلُ مستخدِم
        *extra,
        float(_LEASE_SECONDS),
        _worker_identity(),
        batch_size,
    )
    return list(rows)


async def finalize_claim(
    conn: Any, *, table: str, row_id: Any, claim_token: Any, assignments: str, params: Iterable[Any]
) -> bool:
    """TX-2: إنهاءٌ بـCAS على ``claim_token`` — يُرجِع هل كان الإنهاءُ لنا.

    ``False`` تعني أنّ إجارتَنا انتهت وأعاد عاملٌ آخرُ المطالبة، فلا نكتب فوق
    عمله. وهي حالةٌ متوقَّعة لا خطأ: العملُ سيُنجَز مرّةً واحدة — بيد الآخر.
    """
    extra = list(params)
    id_arg = len(extra) + 1
    token_arg = len(extra) + 2
    result = await conn.execute(
        f"""
        UPDATE {table}
        SET {assignments}, claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE id = ${id_arg} AND claim_token = ${token_arg}
        """,  # noqa: S608 - كما أعلاه
        *extra,
        row_id,
        claim_token,
    )
    return not str(result).endswith(" 0")


async def reclaim_expired(conn: Any, *, table: str) -> int:
    """يُعيد الصفوفَ التي انتهت إجارتُها إلى بِركة الالتقاط.

    بلا هذا يبقى صفٌّ مُطالَبٌ من عاملٍ انهار **مُطالَباً إلى الأبد** — فالمطالبةُ
    تصير قبراً لا إجارة. ولا يُلمَس ``status``: قد يكون العاملُ أتمّ عملَه ولم
    يُنهِ، فإعادةُ الحالة تُلغي ما وقع.
    """
    result = await conn.execute(
        f"""
        UPDATE {table}
        SET claim_token = NULL, claimed_by = NULL, lease_until = NULL
        WHERE claim_token IS NOT NULL AND lease_until < now()
        """  # noqa: S608 - كما أعلاه
    )
    return int(str(result).rsplit(" ", 1)[-1] or 0)


class EventsHeldError(ConnectionError):
    """The broker is out of reach and the events wait, with no attempt spent."""


class BrokerNotReachedError(ConnectionError):
    """No connection was made, so nothing was sent: only here is a second sending safe."""


class EventRefusedError(RuntimeError):
    """The server says in its own words that it did not take what was sent."""


#: Said by the server instead of taking the message. Any other error may come after it.
_NOT_TAKEN = ("permissions violation for publish", "maximum payload violation")


class EventNotStoredError(ConnectionError):
    """No proof that the declared stream stored the event, and nothing says that the event is at
    fault: it waits, as in an outage, and its ``Nats-Msg-Id`` drops a second copy."""


#: Where the outbox worker reads the stream's answers. Its credential may read nothing else, and
#: no other worker's may read this (nats/nats.conf).
OUTBOX_INBOX_PREFIX = "_INBOX_sahool-phase-runtime-outbox-worker"


#: The stream's own codes for "this message is too large" (its body, its header). Every other one is
#: about the stream, also when it is a 400: a sealed stream takes nothing until somebody opens it.
_EVENT_TOO_LARGE = (10054, 10097)

#: Event types whose last event no stream stored, the latest one last: they are claimed after the
#: others and in this order, so a long queue of one type keeps no other type waiting.
_UNSTORED_TYPES: dict[str, None] = {}


#: Longer than any event's name, far below the protocol line a server accepts (4096 bytes).
_MAX_SUBJECT = 512

#: What a server says about itself, not about the event it was sent.
_BROKER_STATE_ERRORS = (
    "shutdown",
    "maximum connections",
    "maximum account",
    "slow consumer",
    "authentication",
    "throttling",
)


def _refused_by_server(error: BaseException | None) -> bool:
    """Did the server name a fault of what was sent (too large, forbidden subject)?

    The client keeps the server's own words in a plain ``nats.errors.Error``; a lost connection
    or a rejected login has a type of its own.
    """
    words = str(error).lower()
    return type(error).__name__ == "Error" and not any(w in words for w in _BROKER_STATE_ERRORS)


def _failure_words(error: Exception) -> str:
    """For the log: only our own words and the server's are quoted, others can hold a secret."""
    said = f": {error}"[:200] if str(error).startswith("nats_") else ""
    return f"{type(error).__name__}{said}"


async def _open_reply_inbox(nc: Any) -> tuple[str, Any]:
    """An inbox the server lets this worker read, or an error raised before anything is sent."""
    before = nc.last_error
    inbox = nc.new_inbox()
    answers = await nc.subscribe(inbox, max_msgs=1)
    # As for a publish: the first PONG can come back before the server has read the line.
    await nc.flush(timeout=5)
    await nc.flush(timeout=5)
    if nc.last_error is not before and _refused_by_server(nc.last_error):
        # The broker's permissions are older than this worker: not the fault of any event.
        raise BrokerNotReachedError(f"nats_reply_inbox_refused: {nc.last_error}"[:200])
    return inbox, answers


def _unique_ack_fields(pairs: list[tuple[str, Any]]) -> Json:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous PubAck")
    return fields


def _require_stored(answer: Any, inbox: str) -> None:
    """Does the stream's answer (PubAck) say that the declared stream holds the event?"""
    if answer.subject != inbox:  # a stored message that a consumer was told to deliver here
        raise EventNotStoredError("nats_answer_is_not_to_us")
    if (answer.headers or {}).get("Status"):  # "503": nobody listens on this subject
        raise EventNotStoredError(f"nats_no_stream_answered: {answer.headers['Status']}")
    try:
        ack = json.loads(answer.data, object_pairs_hook=_unique_ack_fields)
        refusal, stream, seq = ack.get("error"), ack.get("stream"), ack.get("seq")
    except (ValueError, AttributeError, TypeError, RecursionError) as exc:
        raise EventNotStoredError("nats_answer_is_no_puback") from exc
    if "error" in ack:
        code = refusal.get("code") if isinstance(refusal, dict) else None
        err_code = refusal.get("err_code") if isinstance(refusal, dict) else None
        said = f"{code}: {refusal.get('description')}" if code else "unnamed"
        if (
            type(code) is int
            and code == 400
            and type(err_code) is int
            and err_code in _EVENT_TOO_LARGE
        ):
            raise EventRefusedError(f"nats_stream_refused_event: {said}"[:200])
        raise EventNotStoredError(f"nats_stream_cannot_store: {said}"[:200])
    if stream != STREAM_NAME:
        raise EventNotStoredError(f"nats_stored_elsewhere: {stream!r}"[:200])
    if not valid_puback_sequence(seq):
        raise EventNotStoredError("nats_invalid_puback_sequence")


async def _publish_nats(
    subject: str,
    payload: Json,
    *,
    msg_id: str | None = None,
    one_try: bool = False,
    stored: bool = False,
) -> None:
    """``stored`` returns only when the declared stream says it holds the event; it needs the
    reply inbox, which only the outbox worker's credential may read. ``one_try`` is for a caller
    whose row stays held: its next poll is the retry. By default the client keeps trying a broker
    that is down for two minutes, as long as the health check of the worker waits, and the claimed
    rows stay claimed meanwhile."""
    nats_url = os.getenv("NATS_URL") or os.getenv("SAHOOL_NATS_URL")
    action = build_outbox_action(
        nats_url=nats_url, event_type=subject.replace("sahool.", ""), attempts=0, max_attempts=1
    )
    if action["action"] != "publish_nats":
        raise BrokerNotReachedError(action["reason"] or "nats_not_ready")
    # The platform's client (2.10.0) sends any subject. The server drops the connection for a space
    # or a line break in it, which would read as an outage and hold every other event with it.
    # The prefix leaves only the shape to judge: not every worker's subject is an event's.
    if len(subject) > _MAX_SUBJECT or not is_event_subject(f"sahool.events.{subject}"):
        raise ValueError(f"nats_subject_invalid: {subject[:80]!r}")
    try:
        import nats  # type: ignore

        # `allow_reconnect` alone still retries a broker that does not answer sixty times.
        few = {"allow_reconnect": False, "max_reconnect_attempts": 1, "reconnect_time_wait": 0.5}
        # Only ``stored`` opens an inbox, so the prefix says nothing for the other workers.
        nc = await nats.connect(
            nats_url,
            connect_timeout=5,
            inbox_prefix=OUTBOX_INBOX_PREFIX,
            **(few if one_try else {}),
        )
    except Exception as exc:
        # No connection (broker down, refused credential, TLS, no client) is never the fault of
        # the event being sent. `shared.broker_url.broker_unavailable` reads this type.
        # Only the client's own words are quoted: a URL parser's error can repeat the credential.
        words = f": {exc}"[:160] if type(exc).__module__.startswith("nats.") else ""
        raise BrokerNotReachedError(f"nats_connect_failed: {type(exc).__name__}{words}") from exc
    try:
        if stored:
            inbox, answers = await _open_reply_inbox(nc)
        # The client keeps the last error it saw, also that of a first login that failed before
        # this connection was made: only what comes after this line is about the event.
        before = nc.last_error
        # Nats-Msg-Id = event_id, as the platform OutboxWorker does (event_bus.py). The sahool
        # stream drops a republish only inside its duplicate window (server default 120 s);
        # a republish after the 300 s lease expiry falls outside it. Per-user delivery is
        # still deduplicated by the notification receipt keyed on event_id.
        headers = {"Nats-Msg-Id": msg_id} if msg_id else None
        data = json.dumps(payload, default=str).encode("utf-8")
        # The client compares the payload alone with the limit; the server counts the header too,
        # and drops the connection, which would read as an outage.
        size = len(data) + len(f"NATS/1.0\r\nNats-Msg-Id: {msg_id}\r\n\r\n" if msg_id else "")
        if size > nc.max_payload:
            raise ValueError(f"nats_event_too_large: {size} > {nc.max_payload}")
        await nc.publish(subject, data, headers=headers, **({"reply": inbox} if stored else {}))
        # The client buffers the event but writes the PING of flush() at once, so the first PONG
        # comes back before the server has read the event. The second one comes after it.
        try:
            await nc.flush(timeout=5)
            await nc.flush(timeout=5)
        except Exception:
            if nc.last_error is before or not _refused_by_server(nc.last_error):
                raise
        if nc.last_error is not before and _refused_by_server(nc.last_error):
            taken = not any(words in str(nc.last_error).lower() for words in _NOT_TAKEN)
            kind = RuntimeError if taken else EventRefusedError
            raise kind(f"nats_refused_event: {nc.last_error}")
        if stored:
            try:
                answer = await answers.next_msg(timeout=5)
            except TimeoutError as exc:
                # With a consumer on the subject and no stream for it, nobody answers at all.
                raise EventNotStoredError("nats_no_answer") from exc
            _require_stored(answer, inbox)
    finally:
        await nc.close()


async def run_outbox_once(pool: asyncpg.Pool, *, batch_size: int = 25) -> int:
    """Relays the held runtime events; returns how many were settled.

    An unreachable broker is an outage, not the event's failure (ADR-0050): the claimed rows go
    back as they were, with no attempt spent, the next poll tries again, and `EventsHeldError`
    says so to the loop. An event that no stream stored holds only the events of its own type.
    """
    max_attempts = int(os.getenv("OUTBOX_MAX_ATTEMPTS", "5"))
    nats_url = os.getenv("NATS_URL") or os.getenv("SAHOOL_NATS_URL")
    async with pool.acquire() as conn:
        # TX-1: مطالبةٌ تُثبَّت بـcommit قبل أيّ نشرٍ شبكيّ.
        async with conn.transaction():
            await reclaim_expired(conn, table="runtime_event_outbox")
            rows = await claim_batch(
                conn,
                table="runtime_event_outbox",
                columns=RUNTIME_EVENT_ENVELOPE_COLUMNS["outbox"],
                where="status IN ('pending','failed') AND attempts < $1",
                order_by="array_position($2::text[], event_type) NULLS FIRST, created_at",
                batch_size=batch_size,
                params=(max_attempts, list(_UNSTORED_TYPES)),
            )

        processed = 0
        outage = None if nats_url else ConnectionError("nats_url_missing")
        unstored: dict[str, Exception] = {}
        for row in rows:
            held = None
            action = build_outbox_action(
                nats_url=nats_url,
                event_type=row["event_type"],
                attempts=int(row["attempts"] or 0),
                max_attempts=max_attempts,
            )
            try:
                # الشبكةُ خارج أيّ معاملة — لا أقفالَ محبوسةٌ أثناء I/O.
                held = outage or unstored.get(row["event_type"])
                if held is not None:
                    raise held
                if action["action"] != "publish_nats":
                    raise RuntimeError(action.get("reason") or "outbox_not_publishable")
                subject = action["receipt"]["subject"]
                await _publish_nats(
                    subject,
                    runtime_event_envelope(row),
                    msg_id=str(row["event_id"]),
                    one_try=True,
                    stored=True,
                )
                assignments = "status='published', attempts=attempts+1, published_at=now()"
                params: tuple[Any, ...] = ()
                _UNSTORED_TYPES.pop(row["event_type"], None)
            except Exception as exc:  # noqa: BLE001 — each event is settled on its own
                if broker_unavailable(exc):
                    held = exc
                    if isinstance(exc, EventNotStoredError):
                        unstored[row["event_type"]] = exc
                        _UNSTORED_TYPES.pop(row["event_type"], None)
                        _UNSTORED_TYPES[row["event_type"]] = None
                    else:
                        outage = exc
                    assignments, params = "attempts=attempts", ()
                else:
                    next_status = (
                        "dead_letter" if int(row["attempts"] or 0) + 1 >= max_attempts else "failed"
                    )
                    assignments = "status=$1, attempts=attempts+1"
                    params = (next_status,)
                    # The row keeps no reason.
                    logging.getLogger(__name__).error(
                        "runtime event %s: %s after attempt %s (%s)",
                        row["event_id"],
                        next_status,
                        int(row["attempts"] or 0) + 1,
                        _failure_words(exc),
                    )
            # TX-2: إنهاءٌ بـCAS — إن انتهت إجارتُنا فالصفُّ لغيرنا ولا نكتب فوقه.
            async with conn.transaction():
                await _set_tenant(conn, row["tenant_id"])
                await finalize_claim(
                    conn,
                    table="runtime_event_outbox",
                    row_id=row["id"],
                    claim_token=row["claim_token"],
                    assignments=assignments,
                    params=params,
                )
            processed += held is None
        outage = outage or next(iter(unstored.values()), None)
        if outage is not None:
            waiting = await conn.fetchval(
                "SELECT count(*) FROM runtime_event_outbox"
                " WHERE status IN ('pending','failed') AND attempts < $1",
                max_attempts,
            )
            raise EventsHeldError(f"{waiting} events held: {outage}") from outage
        return processed


#: Executions this process asked for and the server refused.
_REFUSED_EXECUTIONS: set[Any] = set()


async def run_plugin_once(pool: asyncpg.Pool, *, batch_size: int = 25) -> int:
    plugin_enabled = env_bool("PLUGIN_EXECUTION_ENABLED", False)
    executor_url = os.getenv("PLUGIN_EXECUTOR_URL")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await reclaim_expired(conn, table="marketplace_plugin_execution_runs")
            rows = await claim_batch(
                conn,
                table="marketplace_plugin_execution_runs",
                columns=(
                    "t.id, t.tenant_id, t.execution_id, t.decision, t.status, t.sandbox_policy"
                ),
                where="status IN ('planned','pending')",
                # As with the events below: a batch of refused ones must not hold the others.
                order_by=(
                    "id = ANY($1::uuid[]),"
                    " CASE WHEN id = ANY($1::uuid[]) THEN random() END, created_at"
                ),
                batch_size=batch_size,
                params=(list(_REFUSED_EXECUTIONS),),
            )

        outage = None
        for row in rows:
            action = build_plugin_worker_action(
                decision=str(row["decision"]),
                plugin_enabled=plugin_enabled,
                executor_url=executor_url,
                has_sandbox_policy=has_plugin_sandbox_policy(row["sandbox_policy"]),
            )
            send = action["action"] == "enqueue_external_executor"
            # كما في المُشغِّل: الإنهاءُ يسبق النشر، وCAS بوّابةٌ تمنع إرسالاً ثانياً.
            async with conn.transaction():
                await _set_tenant(conn, row["tenant_id"])
                owned = await finalize_claim(
                    conn,
                    table="marketplace_plugin_execution_runs",
                    row_id=row["id"],
                    claim_token=row["claim_token"],
                    assignments="status=$1",
                    params=(row["status"] if send and outage else action["status"],),
                )
            if owned and send and outage is None:
                try:
                    await _publish_nats(
                        "sahool.plugin.execution.requested",
                        {
                            "execution_id": row["execution_id"],
                            "tenant_id": str(row["tenant_id"]),
                            "executor": action["receipt"],
                        },
                        one_try=True,
                    )
                except (BrokerNotReachedError, EventRefusedError, ValueError) as exc:
                    # Never sent (a ValueError is found before sending), or not taken by the
                    # server, so it waits again. Any other error leaves the loop: the request may have
                    # been sent, and an execution is not asked for twice.
                    if isinstance(exc, BrokerNotReachedError):
                        outage = exc
                    elif row["id"] not in _REFUSED_EXECUTIONS:
                        # The row keeps no reason: said once by each process, not every poll.
                        _REFUSED_EXECUTIONS.add(row["id"])
                        logging.getLogger(__name__).error(
                            "plugin execution %s: not sent (%s)",
                            row["execution_id"],
                            _failure_words(exc),
                        )
                    async with conn.transaction():
                        await _set_tenant(conn, row["tenant_id"])
                        await conn.execute(
                            "UPDATE marketplace_plugin_execution_runs SET status=$1"
                            " WHERE id=$2 AND status=$3 AND claim_token IS NULL AND tenant_id=$4",
                            row["status"],
                            row["id"],
                            action["status"],
                            row["tenant_id"],
                        )

        async with conn.transaction():
            await reclaim_expired(conn, table="marketplace_plugin_runtime_events")
            event_rows = await claim_batch(
                conn,
                table="marketplace_plugin_runtime_events",
                columns=RUNTIME_EVENT_ENVELOPE_COLUMNS["plugin"] + ", t.status",
                where="status IN ('pending','failed')",
                # A refused event is tried without end: only after those not refused yet, and in
                # no fixed order, or a batch of refused ones holds every other event.
                order_by=(
                    "status = 'failed', CASE WHEN status = 'failed' THEN random() END, created_at"
                ),
                batch_size=batch_size,
            )

        for row in event_rows:
            try:
                if outage is not None:
                    raise outage  # one wait per poll, not one per event
                await _publish_nats(
                    runtime_event_subject(str(row["event_type"])),
                    runtime_event_envelope(row),
                    msg_id=str(row["event_id"]),
                    one_try=True,
                )
                assignments = "status='published'"
            except Exception as exc:  # noqa: BLE001 - every failed event is tried again
                outage = exc if broker_unavailable(exc) else None
                assignments = "status=status" if outage else "status='failed'"
                if outage is None and row["status"] != "failed":  # said once, not every poll
                    logging.getLogger(__name__).error(
                        "plugin event %s: failed (%s)", row["event_id"], _failure_words(exc)
                    )
            async with conn.transaction():
                await _set_tenant(conn, row["tenant_id"])
                await finalize_claim(
                    conn,
                    table="marketplace_plugin_runtime_events",
                    row_id=row["id"],
                    claim_token=row["claim_token"],
                    assignments=assignments,
                    params=(),
                )
        if outage is not None:
            waiting = await conn.fetchval(
                "SELECT count(*) FROM marketplace_plugin_runtime_events"
                " WHERE status IN ('pending','failed')"
            )
            raise EventsHeldError(
                f"plugin requests held ({waiting} events waiting): {outage}"
            ) from outage
        return len(rows) + len(event_rows)


async def _model_metadata(conn: Any, tenant_id: Any, model_id: str | None) -> dict[str, Any]:
    if not model_id:
        return {}
    row = await conn.fetchrow(
        "SELECT artifact_uri, artifact_hash FROM model_versions_runtime WHERE tenant_id=$1 AND model_id=$2",
        tenant_id,
        model_id,
    )
    return dict(row) if row else {}


_REFUSED_ROLLBACKS: set[Any] = set()


async def run_model_registry_once(pool: asyncpg.Pool, *, batch_size: int = 25) -> int:
    serving_enabled = env_bool("MODEL_SERVING_ENABLED", False)
    rollback_enabled = env_bool("MODEL_SERVING_ROLLBACK_ENABLED", False)
    serving_backend_url = os.getenv("MODEL_SERVING_BACKEND_URL")
    async with pool.acquire() as conn:
        processed, outage = 0, None
        # F-D04 (A-QUEUE-WITH-NO-TERMINAL-STATE-REPUBLISHES-FOREVER-01): the claim takes
        # only status='pending' rows (v288) and the release writes one terminal status —
        # requested | blocked | skipped — so a processed promotion is never claimed again,
        # neither re-blocked every cycle while serving is disabled nor requested again while
        # it is enabled. 'requested' ends the queue, not the promotion: the alias stays
        # pending_external_ack until an acknowledgement from the serving backend is recorded.
        async with conn.transaction():
            await reclaim_expired(conn, table="model_promotion_history_runtime")
            promotions = await claim_batch(
                conn,
                table="model_promotion_history_runtime",
                columns=(
                    "t.id, t.tenant_id, t.promotion_id, t.alias, t.decision, "
                    "t.target_model_id, t.previous_model_id, t.created_at"
                ),
                where="status='pending'",
                batch_size=batch_size,
            )

        for row in promotions:
            async with conn.transaction():
                await _set_tenant(conn, row["tenant_id"])
                metadata = await _model_metadata(conn, row["tenant_id"], row["target_model_id"])
            action = build_model_promotion_action(
                decision=str(row["decision"]),
                target_model_id=row["target_model_id"],
                artifact_uri=metadata.get("artifact_uri"),
                artifact_hash=metadata.get("artifact_hash"),
                serving_enabled=serving_enabled,
                serving_backend_url=serving_backend_url,
            )
            superseded_by = None
            if action["action"] == "request_serving_promotion":
                # One transaction locks the alias, decides and writes it (hospital review of
                # #1587): a transaction-scoped advisory lock on (tenant, alias) serialises the
                # workers even before the alias row exists, and FOR UPDATE on that row, with no
                # other filter, makes the platform writer's upsert wait for this commit. Under
                # the lock, a promotion older than the one the alias names is superseded: it
                # leaves the queue as skipped without writing the alias or publishing (Devin on
                # #1587: a retried older promotion must not overwrite a newer alias).
                async with conn.transaction():
                    await _set_tenant(conn, row["tenant_id"])
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                        f"model-serving-alias:{row['tenant_id']}:{row['alias']}",
                    )
                    current = await conn.fetchval(
                        "SELECT promotion_id FROM model_serving_aliases_runtime "
                        "WHERE tenant_id = $1 AND alias = $2 FOR UPDATE",
                        row["tenant_id"],
                        row["alias"],
                    )
                    if current is not None and current != row["promotion_id"]:
                        superseded_by = await conn.fetchval(
                            "SELECT promotion_id FROM model_promotion_history_runtime "
                            "WHERE tenant_id = $1 AND promotion_id = $2 "
                            "AND (created_at, id::text) > ($3::timestamptz, $4::text)",
                            row["tenant_id"],
                            current,
                            row["created_at"],
                            str(row["id"]),
                        )
                    if superseded_by is not None:
                        await finalize_claim(
                            conn,
                            table="model_promotion_history_runtime",
                            row_id=row["id"],
                            claim_token=row["claim_token"],
                            assignments="status=$1, status_reason=$2",
                            params=("skipped", f"superseded_by:{superseded_by}"),
                        )
                    else:
                        await conn.execute(
                            """
                            INSERT INTO model_serving_aliases_runtime (tenant_id, alias, model_id, previous_model_id, promotion_id, status)
                            VALUES ($1,$2,$3,$4,$5,'pending_external_ack')
                            ON CONFLICT (tenant_id, alias) DO UPDATE SET
                                model_id=EXCLUDED.model_id, previous_model_id=EXCLUDED.previous_model_id,
                                promotion_id=EXCLUDED.promotion_id, status='pending_external_ack', updated_at=now()
                            """,
                            row["tenant_id"],
                            row["alias"],
                            row["target_model_id"],
                            row["previous_model_id"],
                            row["promotion_id"],
                        )
            if action["action"] == "request_serving_promotion" and superseded_by is None:
                # The request is published while the row is still claimed and pending, and only
                # then marked requested. A broker that is down must not leave a row that is
                # terminal but never sent (Devin on #1587): on a failed publish the claim is
                # released with the row still pending, so a later cycle publishes it. Delivery
                # is at least once. Nats-Msg-Id is the queue row's id, stable across retries and
                # unique across tenants (promotion_id is unique only within a tenant), so the
                # stream drops a republish inside its duplicate window and never another
                # tenant's request.
                try:
                    if outage is not None:
                        raise outage  # one wait per poll, not one per promotion
                    await _publish_nats(
                        "sahool.model.promotion.requested",
                        {
                            "promotion_id": row["promotion_id"],
                            "alias": row["alias"],
                            "target_model_id": row["target_model_id"],
                        },
                        msg_id=f"model-promotion-requested:{row['id']}",
                        one_try=True,
                    )
                except Exception as exc:  # noqa: BLE001 - any failure means "not sent"
                    outage = exc if broker_unavailable(exc) else outage
                    released = ("pending", f"publish_failed:{type(exc.__cause__ or exc).__name__}")
                else:
                    released = ("requested", None)
                async with conn.transaction():
                    await _set_tenant(conn, row["tenant_id"])
                    await finalize_claim(
                        conn,
                        table="model_promotion_history_runtime",
                        row_id=row["id"],
                        claim_token=row["claim_token"],
                        assignments="status=$1, status_reason=$2",
                        params=released,
                    )
            elif action["action"] != "request_serving_promotion":
                async with conn.transaction():
                    await finalize_claim(
                        conn,
                        table="model_promotion_history_runtime",
                        row_id=row["id"],
                        claim_token=row["claim_token"],
                        assignments="status=$1, status_reason=$2",
                        params=(
                            "skipped" if action["action"] == "skip" else "blocked",
                            action.get("reason"),
                        ),
                    )
            processed += 1

        async with conn.transaction():
            await reclaim_expired(conn, table="model_rollback_history_runtime")
            rollbacks = await claim_batch(
                conn,
                table="model_rollback_history_runtime",
                columns=(
                    "t.id, t.tenant_id, t.rollback_id, t.alias, t.to_model_id, t.status,"
                    " t.created_at"
                ),
                where="status IN ('planned','pending')",
                batch_size=batch_size,
            )

        for row in rollbacks:
            action = build_model_rollback_action(
                rollback_enabled=rollback_enabled,
                serving_backend_url=serving_backend_url,
                to_model_id=row["to_model_id"],
            )
            status, overtaken_by = "blocked", None
            if action["action"] == "request_serving_rollback":
                # Held by an outage while a later promotion was recorded: sent now, it would undo
                # that promotion. The alias names the newest one, sent or not: one that is blocked,
                # as all are with promotions switched off, never reaches serving and undoes nothing.
                async with conn.transaction():
                    await _set_tenant(conn, row["tenant_id"])
                    overtaken_by = await conn.fetchval(
                        "SELECT p.promotion_id FROM model_serving_aliases_runtime a"
                        " JOIN model_promotion_history_runtime p"
                        " ON p.tenant_id = a.tenant_id AND p.promotion_id = a.promotion_id"
                        " WHERE a.tenant_id = $1 AND a.alias = $2 AND p.created_at > $3"
                        " AND p.status IN ('pending','requested')",
                        row["tenant_id"],
                        row["alias"],
                        row["created_at"],
                    )
            if overtaken_by is not None:
                status = "skipped"
                logging.getLogger(__name__).warning(
                    "model rollback %s: skipped, promotion %s is newer",
                    row["rollback_id"],
                    overtaken_by,
                )
            elif action["action"] == "request_serving_rollback":
                # Sent before it is settled, under one stable id, as a promotion is.
                try:
                    if outage is not None:
                        raise outage
                    await _publish_nats(
                        "sahool.model.rollback.requested",
                        {
                            "rollback_id": row["rollback_id"],
                            "alias": row["alias"],
                            "to_model_id": row["to_model_id"],
                        },
                        msg_id=f"model-rollback-requested:{row['id']}",
                        one_try=True,
                    )
                    status = "queued"
                except Exception as exc:  # noqa: BLE001 - any failure means "not sent"
                    outage = exc if broker_unavailable(exc) else outage
                    status = row["status"]
                    if outage is None and row["id"] not in _REFUSED_ROLLBACKS:
                        # The row keeps no reason: said once by each process, not every poll.
                        _REFUSED_ROLLBACKS.add(row["id"])
                        logging.getLogger(__name__).error(
                            "model rollback %s: not sent (%s)",
                            row["rollback_id"],
                            _failure_words(exc),
                        )
            async with conn.transaction():
                await _set_tenant(conn, row["tenant_id"])
                await finalize_claim(
                    conn,
                    table="model_rollback_history_runtime",
                    row_id=row["id"],
                    claim_token=row["claim_token"],
                    assignments="status=$1",
                    params=(status,),
                )
            processed += 1
        if outage is not None:
            raise EventsHeldError(f"model requests held: {outage}") from outage
        return processed


async def run_actuator_once(pool: asyncpg.Pool, *, batch_size: int = 25) -> int:
    physical_enabled = env_bool("PHYSICAL_ACTUATION_ENABLED", False)
    adapter_config = parse_json_env("ACTUATOR_ADAPTER_CONFIG_JSON")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await reclaim_expired(conn, table="iot_command_dispatch")
            rows = await claim_batch(
                conn,
                table="iot_command_dispatch",
                columns=(
                    "t.id, t.tenant_id, t.field_id, t.command_id, t.protocol, t.target_id, t.status"
                ),
                where="status IN ('pending','planned','queued','simulated','adapter_required')",
                batch_size=batch_size,
            )

        for row in rows:
            action = build_actuator_worker_action(
                physical_enabled=physical_enabled,
                protocol=str(row["protocol"]),
                target_id=str(row["target_id"]),
                adapter_config=adapter_config,
            )
            # **الإنهاءُ قبل النشر عمداً** — والترتيبُ هنا قرارُ سلامةٍ لا أسلوب:
            # لو نُشِر أوّلاً ثمّ سقط الإنهاء، لعادت الإجارةُ المنتهيةُ بالصفّ إلى
            # البِركة فيُنشَر **طلبُ إرسالٍ فيزيائيٍّ ثانٍ للأمر نفسه**. وبهذا
            # الترتيب يكون أسوأُ ما يقع فقدَ طلبٍ — وفقدُ طلبٍ أهونُ من تكراره
            # حين يكون الطلبُ حركةَ صمّامٍ أو مضخّة (fail-closed).
            async with conn.transaction():
                await _set_tenant(conn, row["tenant_id"])
                owned = await finalize_claim(
                    conn,
                    table="iot_command_dispatch",
                    row_id=row["id"],
                    claim_token=row["claim_token"],
                    assignments=(
                        "status=$1, physical_effect=$2, reason=$3, "
                        "adapter_receipt=$4::jsonb, updated_at=now()"
                    ),
                    params=(
                        action["status"],
                        bool(action["physical_effect"]),
                        action.get("reason"),
                        _json(action.get("receipt", {})),
                    ),
                )
            # CAS بوّابةٌ تسبق النشر: إن لم يكن الصفُّ لنا فالعملُ لغيرنا، ولا
            # نُطلِق أثراً فيزيائيّاً باسمِ مطالبةٍ انتهت.
            if owned and action["action"] == "request_adapter_dispatch":
                await _publish_nats(
                    "sahool.actuator.dispatch.requested",
                    {
                        "command_id": row["command_id"],
                        "protocol": row["protocol"],
                        "target_id": row["target_id"],
                    },
                )
        return len(rows)


class _RainChainChanged(Exception):
    """قيدٌ في سلسلة إعادة تسجيل المطر تغيّر بين القراءة والكتابة ⇒ تُرجَع السلسلة كلُّها."""


def _water_deficit_dedup_key(tenant_id: object, field_id: str, day: object, result: dict) -> str:
    """W2-02: one decision.water_deficit event per field and day — but a blocked outcome
    (``blocked:lineage_missing`` …) keeps its own key, so a later hourly run whose candidate
    is recorded is not dropped by ON CONFLICT behind the morning's block. A recorded proposal has
    the key of its decision: a balance that moved is proposed again on the same day."""
    key = f"water-deficit:{tenant_id}:{field_id}:{day}"
    status = str(result.get("status") or "")
    if status.startswith("blocked"):
        return f"{key}:{status}"
    return f"{key}:{result['decision_id']}" if "ledger_version" in result else key


async def run_water_ledger_once(pool: asyncpg.Pool, *, batch_size: int = 50) -> int:
    """WATER-LEDGER-AUTO: يحسب قيد دفتر المياه اليوميّ آليّاً لكلّ حقل بموسم نشط.

    الصدق التشغيليّ:
      • خلف راية ``WATER_LEDGER_AUTO_ENABLED`` (افتراضيّاً off — لا كتابة صامتة).
      • ET0 من محرّك الطقس حصراً والمطر من توقّع اليوم — تعذّرهما ⇒ تخطّي الحقل
        (لا صفر مُختلَق)، ويُعاد في الدورة التالية.
      • weather-7: ET0 بارتفاع الحقل (``fields.elevation_m``) — غيابه ⇒ تخطّي اليوم لا مستوى
        البحر؛ والمرجعُ ``validated`` وحده؛ ويُكتب نَسَبُ ET0 (الطريقة · الجودة · اللقطة)
        ومصدرُ المطر. مطرُ الأمس المتوقَّع يُعاد تسجيلُه من الأرشيف قبل أن يُبنى عليه اليوم.
      • الريّ من ``irrigation_runs`` المكتملة لليوم؛ تشغيلات بلا حجم ⇒ علم مُعلَن.
      • القيد اليدويّ سيّد: لا يُلمَس قيد يومٍ لم يكتبه العامل نفسه.
      • upsert idempotent على (field_id, ledger_date) — إعادة التشغيل تعيد الحساب
        بأحدث مدخلات اليوم لا تكرّر.
    """
    if not env_bool("WATER_LEDGER_AUTO_ENABLED", False):
        return 0
    import datetime as _dt

    # DAILY-WATER-LEDGER-UTC-DATE-VS-ADEN-FORECAST-DAY-01: «اليوم» يوم الحقل المحلّيّ لا يوم UTC.
    # كان ``date.today()`` (UTC على الخادم) يُقرَن بيوم توقّعاتٍ محلّيّ، فبين منتصف الليل UTC
    # ومنتصف الليل في عدن يُحسَب ETc والمطر في يومٍ خاطئ أو مرّتين. والريُّ يُجمَع بالتقويم نفسه.
    from zoneinfo import ZoneInfo

    from api.soil_enrichment import extract_texture, latest_lab_texture_row
    from api.water_ledger_auto import (
        AUTO_CREATED_BY,
        applied_water_hold,
        compute_daily_ledger_entry,
        forecast_day_for_ledger_date,
        gap_irrigation_by_day,
        manual_entry_takes_precedence,
        reported_irrigation,
        reported_rain,
        resolve_applied_water_status,
        stated_irrigation_by_day,
        stated_rain_by_day,
    )
    from api.water_ledger_compute import catch_up_past_days, lock_field_ledger
    from api.water_ledger_inputs import (
        RAIN_RECONCILE_WINDOW_DAYS,
        RAIN_SOURCE_FORECAST,
        balance_disagreement,
        calibrated_sensor_prior,
        daily_kc,
        et0_product_is_reference,
        et0_weather_inputs,
        field_elevation_m,
        irrigation_response,
        ledger_root_zone,
        observed_rain_by_date,
        rain_provenance,
        rain_reconcile_start,
        rebuild_rain_chain,
        withdrawn_anchors,
    )
    from api.weather_service_client import (
        get_et0_product,
        get_weather_forecast,
        get_weather_historical,
    )

    ledger_tz = os.getenv("WATER_LEDGER_TIMEZONE", "Asia/Aden")
    today = _dt.datetime.now(ZoneInfo(ledger_tz)).date()
    processed = 0

    async def read_reconcile_window(conn, field_id):
        return await conn.fetch(
            "SELECT ledger_date, depletion_mm, created_by, rain_source, rain_mm,"
            " etc_mm, irrigation_mm, decision, taw_mm, raw_mm, rain_provenance FROM water_ledger"
            " WHERE field_id=$1 AND ledger_date >= $2 AND ledger_date < $3"
            " ORDER BY ledger_date",
            field_id,
            today - _dt.timedelta(days=RAIN_RECONCILE_WINDOW_DAYS + 1),
            today,
        )

    async with pool.acquire() as conn:
        # DAILY-WATER-LEDGER-FIRST-50-FIELDS-ONLY-01: كان ``LIMIT 50`` بلا ترتيب يُعالج أوّل خمسين
        # حقلاً كيفما اتّفق، وتبقى البقيّةُ بلا دفترٍ بلا مؤشّر. صار تقسيماً بالمفتاح على ``field_id``
        # حتّى تُستنفَد الحقول، وموسمٌ نشطٌ واحدٌ لكلّ حقل (الأحدث زراعةً) — موسمان نشطان كانا
        # يكتبان القيدَ نفسه (field_id, ledger_date) مرّتين.
        last_field_id = ""
        while True:
            fields = await conn.fetch(
                """
                SELECT DISTINCT ON (f.field_id)
                       f.field_id, f.tenant_id, f.lat, f.lon, f.elevation_m,
                       f.crop AS field_crop, s.season_id, s.sowing_date, s.cultivar
                FROM fields f
                JOIN seasons s ON s.field_id = f.field_id AND s.status = 'active'
                WHERE f.lat IS NOT NULL AND f.lon IS NOT NULL AND f.field_id > $2
                ORDER BY f.field_id, s.sowing_date DESC NULLS LAST, s.season_id
                LIMIT $1
                """,
                batch_size,
                last_field_id,
            )
            if not fields:
                break
            last_field_id = fields[-1]["field_id"]
            for row in fields:
                field_id = row["field_id"]
                # weather-7: بلا ارتفاعٍ يحسب المحرّك PM عند مستوى البحر — تخطٍّ معلن لا قيدٌ خاطئ.
                elevation_m = field_elevation_m(row["elevation_m"])
                if elevation_m is None:
                    print(
                        json.dumps(
                            {
                                "worker": "water_ledger",
                                "field_id": field_id,
                                "skipped": "field_elevation_missing",
                            },
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                    continue

                async def settle_past_days(tenant=row["tenant_id"], field_id=field_id):
                    try:  # apart: whatever becomes of the past days, today is computed
                        async with conn.transaction():
                            await _set_tenant(conn, tenant)
                            await catch_up_past_days(conn, field_id=field_id)
                    except Exception as exc:  # noqa: BLE001 — the days stay as they were, and hold
                        logging.getLogger(__name__).warning(
                            "past ledger days of %s not settled: %s", field_id, type(exc).__name__
                        )

                await settle_past_days()
                try:
                    # WORKER-TENANT-GUC-SET-OUTSIDE-ANY-TRANSACTION-01: set_config(…, true) يعيش داخل
                    # معاملةٍ فقط؛ بلاها يزول قبل القراءة التالية (صفر صفوف تحت FORCE RLS). ثلاث معاملات
                    # قصيرة لكلّ حقل، كلٌّ يضبط المستأجر: القراءات · القيد · الحدث. الشبكة (الطقس وET0
                    # وجسر القرار) **خارج** أيّ معاملة: لا قفلَ صفٍّ ولا معاملةَ مفتوحة أثناء I/O، والقيد
                    # يُلتزَم قبل الجسر كما كان قبل الإصلاح (فشلُ الجسر لا يُرجِع قيدَ الدفتر).
                    async with conn.transaction():
                        await _set_tenant(conn, row["tenant_id"])
                        existing = await conn.fetchrow(
                            "SELECT created_by, irrigation_mm, irrigation_reported_by, rain_mm,"
                            " rain_source, rain_provenance"
                            " FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
                            field_id,
                            today,
                        )
                        if existing and manual_entry_takes_precedence(existing["created_by"]):
                            continue  # الإنسان سيّد الدفتر — لا كتابة فوق قيد يدويّ.
                        # weather-7: المطرُ المتوقَّع يُعاد تسجيله من الأرشيف حين يمتلئ. الأرشيف
                        # قد تتأخر بعض نماذجه أيامًا، فتُقرأ نافذة من القيود (ويوم قبلها مرساة) لا
                        # قيد الأمس وحده، ويُعاد فحصها حتى تتوفر قيمة بمصدر معلن.
                        window_rows = await read_reconcile_window(conn, field_id)
                        reconcile_from = rain_reconcile_start(window_rows, today, AUTO_CREATED_BY)
                        # Kc الطوريّ من بطاقة المحصول وتاريخ الزراعة — لا Kc منتصف الموسم كلَّ يوم ولا
                        # احتياطَ القمح. مجهولٌ ⇒ تخطٍّ مُعلَّل (لا قيدَ بمعاملٍ لا يمثّل الحقل).
                        crop_kc = daily_kc(row["field_crop"], row["sowing_date"], today)
                        if crop_kc is None:
                            print(
                                json.dumps(
                                    {
                                        "worker": "water_ledger",
                                        "field_id": field_id,
                                        "skipped": "crop_kc_unavailable",
                                    },
                                    ensure_ascii=False,
                                ),
                                flush=True,
                            )
                            continue

                    # مدخلات اليوم من خدمة الطقس؛ ET0 يُحسب في المحرّك حصراً (agro/et0) —
                    # لا نستهلك et0 المزوّد الخام. فشل أيّهما ⇒ تخطٍّ صادق لهذا اليوم.
                    # يومُ التوقّع الذي تاريخُه يومُ الدفتر لا ``days[0]`` أعمى: المزوّد يسمّي الأيّام
                    # بمنطقة الحقل، وقد تخالف WATER_LEDGER_TIMEZONE. لا تطابق ⇒ تخطٍّ لا قيدٌ بتاريخٍ خاطئ.
                    forecast = await get_weather_forecast(
                        float(row["lat"]), float(row["lon"]), days=2
                    )
                    day0 = forecast_day_for_ledger_date(forecast, today)
                    if day0 is None:
                        print(
                            json.dumps(
                                {
                                    "worker": "water_ledger",
                                    "field_id": field_id,
                                    "skipped": "forecast_day_not_ledger_date",
                                    "ledger_date": today.isoformat(),
                                },
                                ensure_ascii=False,
                            ),
                            flush=True,
                        )
                        continue
                    observed = {}
                    if reconcile_from is not None:
                        try:
                            observed = observed_rain_by_date(
                                await get_weather_historical(
                                    float(row["lat"]),
                                    float(row["lon"]),
                                    start_date=reconcile_from.isoformat(),
                                    end_date=(today - _dt.timedelta(days=1)).isoformat(),
                                    tenant_id=str(row["tenant_id"]),
                                )
                            )
                        except Exception as exc:  # noqa: BLE001 — أرشيفٌ غائب أو قيدٌ لا يُبنى ⇒ يبقى التوقّع معلَناً
                            # Declared, not silent: an archive that always fails would otherwise
                            # leave forecast rain booked forever with nothing in the logs.
                            print(
                                json.dumps(
                                    {
                                        "worker": "water_ledger",
                                        "skip": "rain_reconcile_unavailable",
                                        "error": type(exc).__name__,
                                    }
                                ),
                                flush=True,
                            )
                    t_max, t_min = day0.get("temp_max_c"), day0.get("temp_min_c")
                    # ميّز «هطول معلن = 0» عن «هطول مفقود» — الأخير يُفترَض 0 بإعلان لا صامتاً.
                    _precip = day0.get("precipitation_mm")
                    if t_max is None or t_min is None:
                        continue
                    # الرطوبة ومتوسّط الريح (محوَّلاً إلى 2م، FAO-56 Eq. 47) — لا قصوى اليوم.
                    et0 = await get_et0_product(
                        t_max_c=float(t_max),
                        t_min_c=float(t_min),
                        **et0_weather_inputs(day0),
                        lat_deg=float(row["lat"]),
                        elevation_m=elevation_m,
                        day_of_year=today.timetuple().tm_yday,
                        valid_time=today.isoformat(),
                        tenant_id=str(row["tenant_id"]),
                    )
                    et0_mm = et0.get("et0_mm")
                    if et0_mm is None:
                        continue

                    # المعاملة الثانية: سياق المستأجر من جديد (كان يزول بانتهاء الأولى)، ثمّ القيدُ وحده.
                    async with conn.transaction():
                        await _set_tenant(conn, row["tenant_id"])
                        await lock_field_ledger(conn, field_id)
                        # A report can arrive while weather I/O is outside the transaction.
                        # Read the authoritative values again under the same field lock as
                        # the report writers. Merely preserving the new report in the upsert
                        # while computing depletion from a stale one makes the ledger lie.
                        existing = await conn.fetchrow(
                            "SELECT created_by, irrigation_mm, irrigation_reported_by, rain_mm,"
                            " rain_source, rain_provenance"
                            " FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
                            field_id,
                            today,
                        )
                        if existing and manual_entry_takes_precedence(existing["created_by"]):
                            continue
                        reported_irrigation_mm = reported_irrigation(existing)
                        reported_rain_mm = reported_rain(existing)
                        rain_assumed_zero = _precip is None
                        rain_mm = float(_precip or 0.0)
                        if reported_rain_mm is not None:
                            rain_mm, rain_assumed_zero = reported_rain_mm, False
                        irr = await conn.fetchrow(
                            "SELECT COALESCE(SUM(volume_mm), 0) AS mm,"
                            " COUNT(*) FILTER (WHERE volume_mm IS NULL) AS untracked,"
                            " COUNT(*) AS runs"
                            " FROM irrigation_runs"
                            " WHERE field_id=$1 AND status='completed'"
                            " AND (started_at AT TIME ZONE $3)::date = $2",
                            field_id,
                            today,
                            ledger_tz,
                        )
                        # The earlier snapshot only selected archive dates to request.
                        # Corrections may have changed past rows and anchor evidence
                        # during that request. Rebuild only from the locked current
                        # window; newly uncovered archive dates await the next pass.
                        window_rows = await read_reconcile_window(conn, field_id)
                        # A stored day that starts from a calibrated reading keeps that start
                        # unless evidence that came in since shows it does not hold.
                        withdrawn = await withdrawn_anchors(
                            conn,
                            tenant_id=str(row["tenant_id"]),
                            field_id=field_id,
                            ledger_tz=ledger_tz,
                            rows=window_rows,
                        )
                        try:
                            rain_updates, _carry = rebuild_rain_chain(
                                window_rows, observed, today, AUTO_CREATED_BY, withdrawn=withdrawn
                            )
                        except Exception as exc:  # noqa: BLE001 — a row that cannot be rebuilt keeps its values
                            print(
                                json.dumps(
                                    {
                                        "worker": "water_ledger",
                                        "skip": "ledger_chain_rebuild_failed",
                                        "error": type(exc).__name__,
                                    }
                                ),
                                flush=True,
                            )
                            rain_updates = []
                        if rain_updates:
                            try:
                                # نقطةُ حفظ: سلسلةٌ تتغيّر بين الدورتين (قيدٌ صار يدويّاً أو تبدّل)
                                # تُرجَع كلُّها ولا تُرجِع قيدَ اليوم؛ يُبنى اليومُ عندئذٍ على المخزَّن.
                                async with conn.transaction():
                                    # ضبطُ المستأجر داخل نقطة الحفظ أيضاً: كلُّ معاملةٍ تربطه بنفسها.
                                    await _set_tenant(conn, row["tenant_id"])
                                    for upd in rain_updates:
                                        status = await conn.execute(
                                            "UPDATE water_ledger SET rain_mm=$3, rain_source=$4,"
                                            " depletion_mm=$5, deficit_mm=$6, confidence=$7,"
                                            " decision=$8, rain_provenance=$12::jsonb, updated_at=now()"
                                            " WHERE field_id=$1 AND ledger_date=$2"
                                            " AND created_by=$9"
                                            " AND rain_source IS NOT DISTINCT FROM $10"
                                            " AND depletion_mm IS NOT DISTINCT FROM $11"
                                            " AND rain_provenance IS NOT DISTINCT FROM $13::jsonb",
                                            field_id,
                                            upd["ledger_date"],
                                            upd["rain_mm"],
                                            upd["rain_source"],
                                            upd["depletion_mm"],
                                            upd["deficit_mm"],
                                            upd["confidence"],
                                            upd["decision"],
                                            AUTO_CREATED_BY,
                                            upd["expected_rain_source"],
                                            upd["expected_depletion_mm"],
                                            _json(upd["rain_provenance"])
                                            if upd["rain_provenance"] is not None
                                            else None,
                                            _json(upd["expected_rain_provenance"])
                                            if upd["expected_rain_provenance"] is not None
                                            else None,
                                        )
                                        if not str(status).endswith(" 1"):
                                            raise _RainChainChanged(str(upd["ledger_date"]))
                            except _RainChainChanged:
                                pass
                            else:
                                # The rain changed what the days after it rest on, skipped days
                                # between them included. Today starts from the balance as stored.
                                await settle_past_days()
                        # Reconciliation or a concurrent earlier-day correction may
                        # have changed the latest prior, the skipped days, and their water.
                        # Derive all three together after rebuilding, never from the
                        # pre-weather snapshot (including when a rebuild was refused).
                        # W1-13: a report or the farm-ledger projection can open a row the worker
                        # never computes (an earlier day, or a today the worker skipped). It holds
                        # the day's water and no balance; read as the prior day it would restart
                        # the chain from field capacity. So would a person's note without a
                        # balance (a moisture, a stage). The prior balance is the latest row that
                        # has one; any other row in between is a skipped day.
                        prev = await conn.fetchrow(
                            "SELECT depletion_mm, ledger_date, irrigation_mm FROM water_ledger"
                            " WHERE field_id=$1 AND ledger_date < $2"
                            " AND depletion_mm IS NOT NULL"
                            " AND NOT (created_by IS NOT DISTINCT FROM $3 AND decision IS NULL)"
                            " ORDER BY ledger_date DESC LIMIT 1",
                            field_id,
                            today,
                            AUTO_CREATED_BY,
                        )
                        prev_depletion = (
                            float(prev["depletion_mm"])
                            if prev and prev["depletion_mm"] is not None
                            else None
                        )
                        # DAILY-WATER-LEDGER-SKIPPED-DAYS-DROP-CONSUMPTION-01: أيّامٌ بلا قيدٍ بين
                        # آخر قيدٍ واليوم يُقدَّر استهلاكُها ويُطرَح ريُّها المسجَّل (لا تُسقَط).
                        # يوماً بيوم (لا مجموعاً): القصُّ بعد كلّ يوم، وريٌّ مجهولٌ في يومٍ متخطّى
                        # يُعلَن ولا يُعَدّ صفراً (مراجعة Copilot على #1342).
                        missing_days = 0
                        gap_irrigation_mm: list[float] = []
                        gap_unobserved = gap_untracked = False
                        if prev and prev["ledger_date"] is not None:
                            missing_days = max((today - prev["ledger_date"]).days - 1, 0)
                        if missing_days:
                            gap_rows = await conn.fetch(
                                "SELECT (started_at AT TIME ZONE $4)::date AS d,"
                                " COALESCE(SUM(volume_mm), 0) AS mm,"
                                " COUNT(*) FILTER (WHERE volume_mm IS NULL) AS untracked,"
                                " COUNT(*) AS runs"
                                " FROM irrigation_runs"
                                " WHERE field_id=$1 AND status='completed'"
                                " AND (started_at AT TIME ZONE $4)::date > $2"
                                " AND (started_at AT TIME ZONE $4)::date < $3"
                                " GROUP BY 1",
                                field_id,
                                prev["ledger_date"],
                                today,
                                ledger_tz,
                            )
                            # The water a person stated on a skipped day, or that was reported
                            # on its uncomputed row, is that day's total, as on its own day. So
                            # is the rain a person stated.
                            gap_days = await conn.fetch(
                                "SELECT ledger_date, irrigation_mm, irrigation_reported_by,"
                                " created_by, rain_mm, rain_source, rain_provenance"
                                " FROM water_ledger"
                                " WHERE field_id=$1 AND ledger_date > $2 AND ledger_date < $3",
                                field_id,
                                prev["ledger_date"],
                                today,
                            )
                            gap_irrigation_mm, gap_unobserved, gap_untracked = (
                                gap_irrigation_by_day(
                                    gap_rows,
                                    prev["ledger_date"],
                                    today,
                                    stated_irrigation_by_day(gap_days),
                                    stated_rain_by_day(gap_days),
                                )
                            )
                        # نسيج مخبريّ معتمَد إن وُجد ⇒ TAW أدقّ؛ وإلّا fallback مُعلَن المصدر.
                        # W1-03: المخزن القانونيّ (soil_lab_results) أوّلاً، والقديم موسوماً.
                        soil_row = await latest_lab_texture_row(conn, field_id)
                        texture = extract_texture(soil_row["result"]) if soil_row else None
                        kc = crop_kc.kc
                        zone = await ledger_root_zone(
                            conn,
                            tenant_id=str(row["tenant_id"]),
                            field_id=field_id,
                            season_id=str(row["season_id"]) if row["season_id"] else None,
                            crop_kc=crop_kc,
                            variety=row["cultivar"],
                            texture=texture,
                            etc_mm_day=kc * float(et0_mm),
                        )
                        applied_mm = (
                            reported_irrigation_mm
                            if reported_irrigation_mm is not None
                            else float(irr["mm"] or 0.0)
                        )
                        # SM-05: a reading from yesterday under an approved calibration is the
                        # measured prior depletion; it replaces the carried chain and the
                        # estimate of skipped days. Without one the chain stands, as before.
                        sensor_prior, sensor_trace = await calibrated_sensor_prior(
                            conn,
                            tenant_id=str(row["tenant_id"]),
                            field_id=field_id,
                            ledger_date=today,
                            ledger_tz=ledger_tz,
                            zone=zone,
                        )
                        drift = {"disagrees": False}
                        response = {"checked": False}
                        prev_is_yesterday = bool(
                            prev and prev["ledger_date"] == today - _dt.timedelta(days=1)
                        )
                        if sensor_prior is not None and prev_is_yesterday:
                            # Yesterday's carried value, before the sensor replaces it. Only
                            # yesterday's own row describes the moment the probe read: an older
                            # balance has days of unbooked use between it and the reading, and
                            # comparing the two would flag a disagreement that is only the gap.
                            drift = balance_disagreement(
                                prev_depletion,
                                sensor_prior,
                                sensor_trace.get("uncertainty_mm"),
                                taw_mm=zone["taw_mm"],
                            )
                            # SM-07: yesterday was irrigated, so the same comparison is the
                            # soil's response to that water.
                            response = irrigation_response(prev["irrigation_mm"], drift)
                        if sensor_prior is not None:
                            logging.getLogger(__name__).info(
                                "water ledger %s %s: prior depletion %.2f mm from %s under %s",
                                field_id,
                                today,
                                sensor_prior,
                                sensor_trace.get("observation_id"),
                                sensor_trace.get("calibration_id"),
                            )
                            prev_depletion = sensor_prior
                            missing_days, gap_irrigation_mm = 0, []
                            gap_unobserved = gap_untracked = False
                        entry = compute_daily_ledger_entry(
                            prior_from_calibrated_sensor=sensor_prior is not None,
                            calibrated_sensor_disagrees=bool(drift.get("disagrees")),
                            irrigation_response=response.get("verdict"),
                            calibrated_sensor_notes=sensor_trace["day_notes"],
                            prev_depletion_mm=prev_depletion,
                            taw_mm=zone["taw_mm"],
                            raw_mm=zone["raw_mm"],
                            et0_mm=float(et0_mm),
                            kc=kc,
                            rain_mm=rain_mm,
                            irrigation_mm=applied_mm,
                            # A reported figure is the day's measured total: neither flag applies.
                            irrigation_volume_untracked=bool(irr["untracked"])
                            and reported_irrigation_mm is None,
                            irrigation_unobserved=not int(irr["runs"] or 0)
                            and reported_irrigation_mm is None,
                            rain_assumed_zero=rain_assumed_zero,
                            et0_reference_unavailable=not et0_product_is_reference(et0),
                            root_zone_texture_fallback=zone["root_zone_texture_fallback"],
                            depletion_fraction_default=zone["depletion_fraction_default"],
                            depletion_fraction_expert=zone.get("depletion_fraction_expert"),
                            depletion_fraction_expert_unread=zone.get(
                                "depletion_fraction_expert_unread", False
                            ),
                            missing_prior_days=missing_days,
                            missing_days_irrigation_mm=gap_irrigation_mm,
                            missing_days_irrigation_unobserved=gap_unobserved,
                            missing_days_irrigation_untracked=gap_untracked,
                        )
                        # The WHERE keeps a row another writer took between the read above and
                        # this write (a manual entry, an as-applied reconciliation): no row is
                        # returned, nothing is written, and the bridge does not run on it.
                        stored = await conn.fetchval(
                            """
                            INSERT INTO water_ledger
                              (tenant_id, field_id, ledger_date, et0_mm, kc, etc_mm, rain_mm,
                               irrigation_mm, depletion_mm, deficit_mm, stage, decision,
                               confidence, created_by, et0_method, et0_quality,
                               weather_snapshot_id, rain_source, taw_mm, raw_mm, rain_provenance,
                               created_at, updated_at)
                            VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                                    $13, $14, $15, $16, $17, $18, $19, $20, $21::jsonb, now(), now())
                            ON CONFLICT (field_id, ledger_date) DO UPDATE SET
                              et0_mm = EXCLUDED.et0_mm, kc = EXCLUDED.kc, etc_mm = EXCLUDED.etc_mm,
                              rain_mm = CASE WHEN water_ledger.rain_provenance ? 'stated_at'
                                THEN water_ledger.rain_mm ELSE EXCLUDED.rain_mm END,
                              irrigation_mm = CASE
                                WHEN water_ledger.irrigation_reported_by IS NOT NULL
                                THEN water_ledger.irrigation_mm
                                ELSE EXCLUDED.irrigation_mm END,
                              depletion_mm = EXCLUDED.depletion_mm, deficit_mm = EXCLUDED.deficit_mm,
                              stage = EXCLUDED.stage, decision = EXCLUDED.decision,
                              confidence = EXCLUDED.confidence, et0_method = EXCLUDED.et0_method,
                              taw_mm = EXCLUDED.taw_mm, raw_mm = EXCLUDED.raw_mm,
                              et0_quality = EXCLUDED.et0_quality,
                              weather_snapshot_id = EXCLUDED.weather_snapshot_id,
                              rain_source = CASE WHEN water_ledger.rain_provenance ? 'stated_at'
                                THEN NULL ELSE EXCLUDED.rain_source END,
                              rain_provenance = CASE WHEN water_ledger.rain_provenance ? 'stated_at'
                                THEN water_ledger.rain_provenance ELSE EXCLUDED.rain_provenance END,
                              updated_at = now()
                            WHERE water_ledger.created_by = EXCLUDED.created_by
                            RETURNING water_ledger.xmin::text
                            """,
                            str(row["tenant_id"]),
                            field_id,
                            today,
                            float(et0_mm),
                            kc,
                            entry["etc_mm"],
                            rain_mm,
                            applied_mm,
                            entry["depletion_mm"],
                            entry["deficit_mm"],
                            crop_kc.stage,
                            entry["decision"],
                            entry["confidence"],
                            AUTO_CREATED_BY,
                            et0.get("method"),
                            et0.get("quality_status"),
                            et0.get("weather_snapshot_id"),
                            RAIN_SOURCE_FORECAST,
                            zone["taw_mm"],
                            zone["raw_mm"],
                            _json(rain_provenance(forecast, today, day0)),
                        )
                        if stored is None:
                            continue  # الإنسان سيّد الدفتر — كُتِب القيد بعد قراءتنا.
                        processed += 1
                    # Governed bridge: candidate creation is deterministic and default-off.
                    from api.water_decision_bridge import (
                        bridge_enabled,
                        last_proposal,
                        process_water_deficit,
                    )

                    applied_hold = previous = None
                    if bridge_enabled():
                        # A person may have corrected the row since it was stored above. Any write
                        # changes its ``xmin``: the figures held here are then no longer the row's,
                        # and nothing is proposed from them. The next pass starts from the row.
                        async with conn.transaction():
                            await _set_tenant(conn, row["tenant_id"])
                            await lock_field_ledger(conn, field_id)
                            current = await conn.fetchval(
                                "SELECT xmin::text FROM water_ledger"
                                " WHERE field_id=$1 AND ledger_date=$2",
                                field_id,
                                today,
                            )
                            if current != stored:
                                print(
                                    json.dumps(
                                        {
                                            "worker": "water_ledger",
                                            "field_id": str(field_id),
                                            "skip": "ledger_row_changed_before_bridge",
                                        }
                                    ),
                                    flush=True,
                                )
                                continue
                            # The day's own notes do not know water that is in no row.
                            applied_status = await resolve_applied_water_status(
                                conn, field_id, entry
                            )
                            applied_hold = await applied_water_hold(conn, field_id, applied_status)
                            previous = await last_proposal(
                                conn,
                                tenant_id=str(row["tenant_id"]),
                                field_id=field_id,
                                ledger_date=today,
                            )
                        # A correction made while the service below is being asked is not seen here;
                        # the version the proposal keeps is compared before its depth is executed.
                        entry = {**entry, "applied_water_status": applied_status}
                    bridge_result = await process_water_deficit(
                        tenant_id=str(row["tenant_id"]),
                        field_id=field_id,
                        season_id=str(row["season_id"]) if row["season_id"] else None,
                        ledger_date=today,
                        entry={
                            **entry,
                            "taw_mm": zone["taw_mm"],
                            "raw_mm": zone["raw_mm"],
                        },
                        # W2-02: the season's crop and cultivar for the AC-1 lineage.
                        crop=row["field_crop"],
                        cultivar_id=row["cultivar"],
                        previous=previous,
                    )
                    if bridge_result.get("status") not in {
                        "disabled",
                        "below_threshold",
                        "already_proposed",
                    }:
                        async with conn.transaction():
                            await _set_tenant(conn, row["tenant_id"])
                            await conn.execute(
                                """INSERT INTO events
                                     (event_type, entity_type, entity_id, tenant_id, actor_id, payload,
                                      dedup_key, source, occurred_at)
                                   VALUES ($1, 'field', $2::text, $3::uuid, $4, $5::jsonb, $6, 'scheduler', now())
                                   ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO NOTHING""",
                                "decision.water_deficit",
                                field_id,
                                str(row["tenant_id"]),
                                "water-ledger-governed-bridge",
                                json.dumps(
                                    {
                                        **bridge_result,
                                        "field_id": field_id,
                                        "applied_water_hold": applied_hold,
                                        "season_id": str(row["season_id"])
                                        if row["season_id"]
                                        else None,
                                        "ledger_date": today.isoformat(),
                                        "deficit_mm": entry["deficit_mm"],
                                    }
                                ),
                                _water_deficit_dedup_key(
                                    row["tenant_id"], field_id, today, bridge_result
                                ),
                            )

                except Exception as exc:  # noqa: BLE001 — تخطٍّ لكلّ حقل مُعلَّل، لا انهيار الدفعة
                    print(
                        json.dumps(
                            {
                                "worker": "water_ledger",
                                "field_id": field_id,
                                "skipped": str(exc)[:200],
                            },
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
            if len(fields) < batch_size:
                break
    return processed


async def loop_worker(kind: str) -> None:
    # CT-03 (تدقيق الحاويات V21): هويّة الخدمة إلزاميّة — نرفض الإقلاع قبل أيّ اتّصال متى
    # فُعّل جسر عجز الماء في الإنتاج وكان SAHOOL_AGENT_TOKEN فارغاً، كي لا يحاول عاملٌ
    # مجهول الهويّة دفع مرشّحات قرار محكومة إلى decision-service (الرسالة لا تطبع التوكن).
    if kind == "water_ledger":
        from api.water_decision_bridge import water_ledger_identity_startup_error

        identity_error = water_ledger_identity_startup_error()
        if identity_error:
            raise RuntimeError(identity_error)
        from api.water_decision_bridge import bridge_enabled as water_bridge_enabled

        if water_bridge_enabled():
            # W2-02 (decision-9): a bridge that can never carry AC-1 lineage does not start.
            from api.agronomic_context_composer import agronomic_context_startup_error

            if ac1_error := agronomic_context_startup_error():
                raise RuntimeError(ac1_error)
    pool = await _connect()
    interval = float(os.getenv("WORKER_POLL_SECONDS", "5"))
    runners = {
        "outbox": run_outbox_once,
        "plugin": run_plugin_once,
        "model": run_model_registry_once,
        "actuator": run_actuator_once,
        "water_ledger": run_water_ledger_once,
    }
    if kind not in runners:
        raise SystemExit(f"unknown worker kind {kind}; choose one of {', '.join(runners)}")
    # CT-06 (تدقيق الحاويات V21 §2.1): نبضة كلّ دورة تُثبِت أنّ حلقة المعالجة تتحرّك — يقرؤها
    # healthcheck الحاوية (حداثة + حالة) بدل مجرّد وجود متغيّر بيئة. خطأ المُشغّل يُسجَّل في
    # النبضة ثمّ يُعاد رفعه فتتقادم النبضة وتُعاد الحاوية (لا إخفاء لتوقّف وظيفيّ).
    from api.worker_heartbeat import HeartbeatState

    hb = HeartbeatState(worker_name=f"phase-runtime-{kind}")
    hb.write()
    try:
        while True:
            try:
                processed = await runners[kind](pool)
            except EventsHeldError as exc:
                hb.mark_outage(str(exc))
                hb.write()
                print(json.dumps({"worker": kind, "outage": str(exc)}), flush=True)
                await asyncio.sleep(interval)
                continue
            except Exception as exc:  # noqa: BLE001 — نُسجّل الفشل في النبضة ثمّ نُعيد رفعه
                hb.mark_error(str(exc))
                hb.write()
                raise
            hb.mark_poll(processed)
            hb.write()
            print(json.dumps({"worker": kind, "processed": processed}), flush=True)
            await asyncio.sleep(interval)
    finally:
        await pool.close()


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["outbox", "plugin", "model", "actuator", "water_ledger"])
    args = parser.parse_args(list(argv) if argv is not None else None)
    asyncio.run(loop_worker(args.kind))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
