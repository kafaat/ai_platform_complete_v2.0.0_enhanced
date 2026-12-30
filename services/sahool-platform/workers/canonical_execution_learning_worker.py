#!/usr/bin/env python3
"""Registered event worker for irrigation closure and season learning.

Consumes identifiers-only events from NATS JetStream. All truth is loaded from
PostgreSQL under ``app.current_tenant``; retries are safe through stable event IDs
and database uniqueness constraints. This worker never auto-promotes a model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

# ``CONTAINER-COMMAND-PATH-NOT-IN-IMAGE-01``: هذا الملفّ كان في ``scripts/workers/`` بجذر
# المستودع، و``services/sahool-platform/Dockerfile`` ينسخ ``shared/`` و
# ``services/sahool-platform/`` فقط — فلم يكن في الصورة أصلاً، والحاوية تموت عند الإقلاع
# و``restart: unless-stopped`` يُعيدها إلى الأبد.
#
# ونسخُه كما كان **لم يكن ليكفي**: الصورة تنسخ **محتويات** جذر الخدمة إلى ``/app``، فـ
# ``api/`` تسكن ``/app/api``؛ بينما ``parents[2]`` كان يُنتِج ``/app`` ثمّ يبحث عن
# ``/app/services/sahool-platform`` — مسارٌ لا وجود له في الصورة. إصلاحٌ يبدو ناجحاً ويظلّ مكسوراً.
#
# فسكن العامل **تحت جذر الخدمة**: عندها ``parents[1]`` هو جذر الخدمة في الموضعين معاً —
# ``services/sahool-platform`` في المستودع، و``/app`` في الصورة. الشكلان يتطابقان، فالتعبير
# الواحد يصحّ فيهما بلا فرعٍ لبيئة.
API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from api.canonical_nutrient_ledger import (  # noqa: E402  (import after sys.path insertion)
    CanonicalNutrientLedger,
    NutrientBalance,
    ledger_inconsistencies,
)
from api.canonical_phenology_state import (  # noqa: E402  (import after sys.path insertion)
    CanonicalPhenologyState,
    PhenologyEvidenceScope,
    PhenologyObservation,
    RemoteSensingStageEvidence,
)
from api.canonical_salinity_state import (  # noqa: E402  (import after sys.path insertion)
    CanonicalSalinityState,
)
from api.irrigation_closed_loop_runtime import (  # noqa: E402  (import after sys.path insertion)
    record_automatic_execution_outcome,
    record_manual_execution_outcome,
)
from api.learning_feedback import (  # noqa: E402  (import after sys.path insertion)
    process_season_closed_event,
)
from api.persisted_canonical_repositories import (  # noqa: E402  (import after sys.path insertion)
    decode_jsonb,
    persist_nutrient_projection,
    persist_phenology_projection,
    persist_salinity_projection,
    validate_water_claim,
)

import shared  # noqa: E402,F401  masks the secrets of this process in its log

LOGGER = logging.getLogger("canonical-execution-learning-worker")
SUBJECTS = (
    "sahool.events.irrigation.execution.completed",
    "sahool.events.season.closed",
    "sahool.events.agronomy.projection.requested",
)
SUBJECT_PREFIX = "sahool.events."
_DURABLE_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")

# Bounded redelivery + dead letter. A "blocked" irrigation finalize (reconciliation or
# depletion measurements not visible yet) used to be acked, and a validation error was
# term'ed with only a log line: either way the event was gone for good. Now a not-ready or
# transient outcome is nak'ed with an exponential delay keyed on JetStream's own
# ``num_delivered``; on the MAX_DELIVERIES-th delivery, or on a permanent validation error,
# the original envelope and the reason are published to DLQ_SUBJECT before ``term``. If
# that publish fails the message is nak'ed instead of term'ed, so nothing is dropped
# silently. 20 deliveries at 5 s doubling to a 15 min cap span roughly three hours.
DLQ_SUBJECT = "sahool.dlq.canonical_execution_learning"
MAX_DELIVERIES = 20
NAK_BASE_DELAY_SECONDS = 5.0
NAK_MAX_DELAY_SECONDS = 900.0
# Server-side backstop on consumers this worker creates. A few deliveries above
# MAX_DELIVERIES so a failed dead-letter publish on the last delivery still gets retried;
# an existing durable keeps its stored config (nats-py only applies ``config`` on create).
CONSUMER_MAX_DELIVER = MAX_DELIVERIES + 3
HANDOFF_TIMEOUT_SECONDS = 60.0
HANDOFF_RETRY_SECONDS = 0.25
CLEANUP_TIMEOUT_SECONDS = 5.0


def durable_for_subject(base: str, subject: str) -> str:
    """Return this subject's own durable consumer name.

    A JetStream durable consumer binds to exactly ONE subscription. Subscribing a
    second subject under the same durable name is refused by the server — measured
    against nats-server v2.10.22 with nats-py:

        nats.js.errors.Error: nats: JetStream.Error consumer is already bound to
        a subscription

    That raise happened on the *second* iteration of the subscribe loop, before the
    worker reached its idle loop, so the worker never processed a single event. Its
    ``--preflight`` passed throughout: preflight checks that a stream covers each
    subject, which it does, and says nothing about consumer binding.

    The suffix is derived from the whole subject (dots → dashes) rather than from its
    last token: ``season.closed`` and a future ``irrigation.closed`` share a last
    token, and that collision would reinstate the identical crash under a name that
    merely looks distinct. Subjects are unique, so full-subject suffixes are too.

    No migration is owed to any deployment: the shared-name consumer could never be
    created for more than one subject, and the worker it belonged to never started.
    """
    suffix = _DURABLE_UNSAFE.sub("-", subject.removeprefix(SUBJECT_PREFIX)).strip("-")
    if not suffix:
        raise ValueError(f"subject yields no durable suffix: {subject!r}")
    return f"{base}-{suffix}"


def consumer_config() -> Any:
    """Config for a durable this worker creates: bounded ``max_deliver`` (never unlimited)."""
    try:
        from nats.js.api import ConsumerConfig
    except ImportError:  # no client library: nothing can be created anyway
        return None
    return ConsumerConfig(max_deliver=CONSUMER_MAX_DELIVER)


def _handoff_timeout(value: Any) -> float:
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("CANONICAL_LEARNING_HANDOFF_TIMEOUT_SECONDS must be finite and positive")
    return timeout


async def subscribe_subjects(
    js: Any,
    *,
    durable_base: str,
    callback: Any,
    handoff_timeout: float = HANDOFF_TIMEOUT_SECONDS,
) -> dict[str, str]:
    """Bind stable durables, waiting briefly for a previous single instance to leave.

    The wait does not grant concurrent-replica support. The previous owner must
    release its consumers within the budget; no consumer is deleted or renamed.
    A failed or cancelled attempt removes only subscriptions it acquired itself.
    """
    from nats.js.errors import Error as JetStreamError

    budget = asyncio.timeout(_handoff_timeout(handoff_timeout))
    bound: dict[str, str] = {}
    subscriptions: list[Any] = []
    try:
        async with budget:
            for subject in SUBJECTS:
                durable = durable_for_subject(durable_base, subject)
                waiting_logged = False
                while True:
                    try:
                        subscription = await js.subscribe(
                            subject,
                            durable=durable,
                            cb=callback,
                            manual_ack=True,
                            config=consumer_config(),
                        )
                        break
                    except JetStreamError as exc:
                        # nats-py reports this client-side refusal as the base Error.
                        # Authentication/configuration/API errors must still fail now.
                        if type(exc) is not JetStreamError or exc.args != (
                            "consumer is already bound to a subscription",
                        ):
                            raise
                        if not waiting_logged:
                            LOGGER.info("waiting for previous owner of durable %s", durable)
                            waiting_logged = True
                        await asyncio.sleep(HANDOFF_RETRY_SECONDS)
                subscriptions.append(subscription)
                bound[subject] = durable
                LOGGER.info("subscribed %s as durable %s", subject, durable)
    except BaseException:
        # Unsubscribe, not drain: startup cancellation must not await an arbitrary
        # business callback. Unacked deliveries remain in the durable for redelivery.
        for subscription in reversed(subscriptions):
            try:
                await asyncio.wait_for(subscription.unsubscribe(), CLEANUP_TIMEOUT_SECONDS)
            except Exception:
                LOGGER.exception("could not remove a partial worker subscription")
        raise
    return bound


async def _tenant_transaction(pool: Any, tenant_id: str):
    conn = await pool.acquire()
    tx = conn.transaction()
    await tx.start()
    try:
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
        return conn, tx
    except Exception:
        await tx.rollback()
        await pool.release(conn)
        raise


def _dt(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _date(value: Any) -> date:
    return date.fromisoformat(str(value))


def nutrient_ledger_from_payload(
    payload: dict[str, Any],
) -> tuple[CanonicalNutrientLedger | None, list[str]]:
    """Rebuild a stored nutrient ledger and re-validate it with the builder's rules.

    Returns ``(ledger, [])`` only when the payload is well-formed AND internally
    consistent (``ledger_inconsistencies``); otherwise ``(None, problems)``.
    """
    try:
        data = dict(payload)
        data.update(
            as_of=_dt(data["as_of"]),
            balances=tuple(NutrientBalance(**x) for x in data.get("balances", [])),
            verified_operation_ids=tuple(data.get("verified_operation_ids", [])),
            limitations=tuple(data.get("limitations", [])),
            evidence_digests=tuple(data.get("evidence_digests", [])),
        )
        ledger = CanonicalNutrientLedger(**data)
        problems = ledger_inconsistencies(ledger)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None, ["MALFORMED_NUTRIENT_PAYLOAD"]
    return (None, problems) if problems else (ledger, [])


def _phenology_evidence(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("scope"), dict):
        raise ValueError("phenology evidence scope required")
    return {
        **data,
        "scope": PhenologyEvidenceScope(**data["scope"]),
        "observed_at": _dt(data["observed_at"]),
    }


async def _persist_requested_phenology(
    conn: Any, row: Any, tenant_id: str, payload: dict[str, Any], evidence: Any
) -> tuple[bool, str | None]:
    """The tenant-scoped queue binds the subject; the repository rebuilds the claim."""
    for key in ("tenant_id", "field_id", "season_id"):
        if payload.get(key) != str(row[key]):
            raise ValueError("phenology projection does not match queued scope")
    if str(row["tenant_id"]) != tenant_id:
        raise ValueError("phenology projection does not match event tenant")
    payload = {
        **payload,
        "as_of": _dt(payload["as_of"]),
        "sowing_date": _date(payload["sowing_date"]),
        "observation_ids": tuple(payload.get("observation_ids", [])),
        "evidence_digests": tuple(payload.get("evidence_digests", [])),
        "limitations": tuple(payload.get("limitations", [])),
    }
    remote = None
    if isinstance(evidence, dict):
        if set(evidence) - {"observations", "remote_sensing"}:
            raise ValueError("unknown phenology evidence fields")
        remote = evidence.get("remote_sensing")
        evidence = evidence.get("observations")
    if not isinstance(evidence, list):
        raise ValueError("phenology observations must be a list")
    observations = [PhenologyObservation(**_phenology_evidence(item)) for item in evidence]
    return await persist_phenology_projection(
        conn,
        CanonicalPhenologyState(**payload),
        observations,
        remote_sensing=RemoteSensingStageEvidence(**_phenology_evidence(remote))
        if remote is not None
        else None,
        received_at=row["created_at"],
    )


async def _process_projection_request(
    conn: Any, *, request_id: str, tenant_id: str | None = None
) -> dict[str, Any]:
    row = await conn.fetchrow(
        "SELECT * FROM canonical_projection_requests WHERE request_id=$1::uuid FOR UPDATE",
        request_id,
    )
    if not row:
        raise ValueError("PROJECTION_REQUEST_NOT_FOUND")
    if row["status"] == "processed":
        return {
            "status": "already_processed",
            "event_id": str(row["result_event_id"]) if row["result_event_id"] else None,
        }
    kind = str(row["projection_type"])
    if kind in {"phenology", "salinity"} and row["status"] == "failed":
        return {"status": "rejected", "inserted": False, "reason": str(row["error_code"])}
    # asyncpg returns jsonb as **str** unless a codec is registered, and this worker's
    # pool registers none. `dict(row["canonical_payload"])` therefore raised
    #   ValueError: dictionary update sequence element #0 has length 1; 2 is required
    # on every projection event — and the callback classifies ValueError as permanent
    # invalid input, so it called `msg.term()`: a decoding bug in our code discarded a
    # perfectly valid event and reported it as bad data.
    #
    # `list(row["evidence_payload"])` was worse than a raise: on the string "[]" it
    # yields ['[', ']'] — two bogus observations, silently.
    #
    # `decode_jsonb` is the repository's existing idiom for this, imported rather than
    # re-declared so there is one definition to fix if jsonb handling ever changes.
    raw_payload = decode_jsonb(row["canonical_payload"], {})
    raw_evidence = decode_jsonb(row["evidence_payload"], [])
    if kind == "phenology":
        from asyncpg import UniqueViolationError

        try:
            # Keep raw observations, snapshot and outbox in one savepoint. Rejected
            # claims leave only the queue's terminal failure record in the outer transaction.
            async with conn.transaction():
                if not isinstance(raw_payload, dict):
                    raise ValueError("phenology projection claim must be an object")
                inserted, event_id = await _persist_requested_phenology(
                    conn, row, tenant_id or "", raw_payload, raw_evidence
                )
        except (AttributeError, KeyError, TypeError, ValueError, UniqueViolationError) as exc:
            error = "PHENOLOGY_PROJECTION_INVALID"
            LOGGER.warning("rejected phenology projection %s: %s", request_id, type(exc).__name__)
            await conn.execute(
                "UPDATE canonical_projection_requests SET status='failed', processed_at=now(), "
                "error_code=$2 WHERE request_id=$1::uuid",
                request_id,
                error,
            )
            return {"status": "rejected", "inserted": False, "reason": error}
    elif kind == "salinity":
        from asyncpg import UniqueViolationError

        try:
            async with conn.transaction():
                if not isinstance(raw_payload, dict) or not isinstance(raw_evidence, list):
                    raise ValueError("invalid salinity payload")
                if any(
                    str(row[k]) != raw_payload[k] for k in ("tenant_id", "field_id", "season_id")
                ):
                    raise ValueError("salinity request scope mismatch")
                validate_water_claim(request_id, raw_payload, raw_evidence)
                payload = dict(raw_payload)
                payload.update(
                    as_of=_dt(payload["as_of"]),
                    limitations=tuple(payload.get("limitations", [])),
                    evidence_digests=tuple(payload.get("evidence_digests", [])),
                )
                state = CanonicalSalinityState(**payload)
                for x in raw_evidence:
                    x["observed_at"] = _dt(x["observed_at"])
                inserted, event_id = await persist_salinity_projection(conn, state, raw_evidence)
                if not event_id:
                    raise ValueError("missing projection result event")
        except (
            AttributeError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
            UniqueViolationError,
        ) as exc:
            error = "SALINITY_PROJECTION_INVALID"
            LOGGER.warning("rejected salinity projection %s: %s", request_id, type(exc).__name__)
            await conn.execute(
                "UPDATE canonical_projection_requests SET status='failed', processed_at=now(), "
                "error_code=$2 WHERE request_id=$1::uuid",
                request_id,
                error,
            )
            return {"status": "rejected", "inserted": False, "reason": error}
    elif kind == "nutrient":
        payload = dict(raw_payload)
        evidence = list(raw_evidence)
        # The payload's operational_recommendation_allowed/status are claims: re-derive
        # them with the builder's own rules and refuse a ledger that disagrees, instead
        # of persisting it as canonical truth.  Marked failed (not raised) so the event
        # is acknowledged once rather than redelivered or crashing the consumer.
        ledger, problems = nutrient_ledger_from_payload(payload)
        if problems:
            LOGGER.warning(
                "rejected inconsistent nutrient ledger request %s: %s",
                request_id,
                ",".join(problems),
            )
            await conn.execute(
                "UPDATE canonical_projection_requests SET status='failed', processed_at=now(), "
                "error_code=$2 WHERE request_id=$1::uuid",
                request_id,
                "INCONSISTENT_NUTRIENT_LEDGER",
            )
            return {"status": "rejected", "inserted": False, "problems": problems}
        for x in evidence:
            x["observed_at"] = _dt(x["observed_at"])
        inserted, event_id = await persist_nutrient_projection(conn, ledger, evidence)
    else:
        raise ValueError("UNSUPPORTED_PROJECTION_TYPE")
    await conn.execute(
        "UPDATE canonical_projection_requests SET status='processed', result_event_id=$2::uuid, processed_at=now(), error_code=NULL WHERE request_id=$1::uuid",
        request_id,
        event_id,
    )
    return {"status": "processed", "inserted": inserted, "event_id": event_id}


def _season_id_of(envelope: dict[str, Any], payload: dict[str, Any]) -> str:
    """معرّف الموسم من هويّة كيان المغلّف أو الحمولة؛ المصدران يجب أن يتطابقا إن وُجدا.

    منتِجو `season.closed` (`routers/fields.py` و`field_aggregate`) حملوا المعرّف في
    `entity_id` وحده (`_emit_domain_event(..., "season", season_id, {field_id, reason})`)،
    فكان `payload["season_id"]` يرفع `KeyError` فيُسقِط العاملُ **كلّ** إغلاق موسم.
    """
    season_id = payload.get("season_id")
    if envelope.get("entity_type") == "season" and (entity_id := envelope.get("entity_id")):
        if season_id and str(season_id) != str(entity_id):
            raise ValueError("SEASON_ID_MISMATCH")
        season_id = entity_id
    if not season_id:
        raise ValueError("SEASON_ID_REQUIRED")
    return str(season_id)


async def handle_envelope(pool: Any, envelope: dict[str, Any]) -> dict[str, Any]:
    event_type = str(envelope.get("event_type") or "")
    event_id = str(envelope.get("event_id") or "")
    tenant_id = str(envelope.get("tenant_id") or "")
    payload = envelope.get("payload") or {}
    if not event_id or not tenant_id or not isinstance(payload, dict):
        raise ValueError("EVENT_ID_TENANT_AND_PAYLOAD_REQUIRED")

    conn, tx = await _tenant_transaction(pool, tenant_id)
    try:
        if event_type == "agronomy.projection.requested":
            result = await _process_projection_request(
                conn, request_id=str(payload["request_id"]), tenant_id=tenant_id
            )
        elif event_type == "season.closed":
            result = await process_season_closed_event(
                conn,
                event_id=event_id,
                tenant_id=tenant_id,
                field_id=str(payload["field_id"]),
                season_id=_season_id_of(envelope, payload),
                # يُمرَّر خاماً: process_season_closed_event يطبّعه إلى ≥ 1 ويُعلن المطلوبَ الأصليّ.
                minimum_outcomes=payload.get("minimum_outcomes", 3),
            )
        elif event_type == "irrigation.execution.completed" and payload.get("source") == "manual":
            result = await record_manual_execution_outcome(
                conn, tenant_id=tenant_id, event_id=event_id, payload=payload
            )
        elif event_type == "irrigation.execution.completed":
            result = await record_automatic_execution_outcome(conn, envelope)
        else:
            raise ValueError(f"UNSUPPORTED_EVENT_TYPE:{event_type}")
        await tx.commit()
        return result
    except Exception:
        await tx.rollback()
        raise
    finally:
        await pool.release(conn)


# Reply inbox under this worker's own identity in nats/nats.conf. The broker denies it
# `_INBOX.>` (that namespace carries the notification agent's push deliveries), so without
# the prefix every JetStream API reply is dropped and startup fails on a timeout.
INBOX_PREFIX = "_INBOX_sahool-canonical-execution-learning-worker"


async def retarget_foreign_deliveries(
    nc: Any,
    js: Any,
    *,
    durable_base: str,
    handoff_timeout: float = HANDOFF_TIMEOUT_SECONDS,
) -> list[str]:
    """Move this worker's existing durables onto its own reply inbox before binding.

    Measured on nats-server 2.14.6 with a persisted store: durables created before the broker
    had per-service identities deliver to ``_INBOX.<nuid>``. Under the least-privilege config
    that subscription is refused, yet ``js.subscribe`` returns normally — the broker logs a
    Subscription Violation and the worker sits idle while its healthcheck stays green.

    The fix keeps the consumer (and its ack floor, measured unchanged) and changes only its
    delivery target: ``DURABLE.CREATE`` on an existing push consumer is an in-place update.
    A consumer still bound elsewhere is left untouched until its owner releases it;
    an owner that outlives the handoff budget causes startup to fail.
    """
    from nats.js.errors import NotFoundError

    moved: list[str] = []
    async with asyncio.timeout(_handoff_timeout(handoff_timeout)):
        for subject in SUBJECTS:
            durable = durable_for_subject(durable_base, subject)
            while True:
                try:
                    stream = await js.find_stream_name_by_subject(subject)
                    info = await js.consumer_info(stream, durable)
                except NotFoundError:
                    break
                deliver = info.config.deliver_subject or ""
                if not deliver or deliver.startswith(f"{INBOX_PREFIX}."):
                    break
                if info.push_bound:
                    await asyncio.sleep(HANDOFF_RETRY_SECONDS)
                    continue
                info.config.deliver_subject = nc.new_inbox()
                # Without ``name`` nats-py sends the legacy
                # ``CONSUMER.DURABLE.CREATE.<stream>.<durable>`` form granted to this identity.
                info.config.name = None
                await js.add_consumer(stream, config=info.config)
                moved.append(durable)
                LOGGER.warning(
                    "retargeted durable %s from %s to this worker's inbox", durable, deliver
                )
                break
    return moved


def delivery_count(msg: Any) -> int:
    """JetStream's ``num_delivered`` for this message (1 when unknown, e.g. core NATS)."""
    try:
        return max(int(msg.metadata.num_delivered), 1)
    except Exception:  # noqa: BLE001 — metadata absent or unparsable
        return 1


def redelivery_delay(num_delivered: int) -> float:
    """Exponential nak delay: 5 s, 10 s, 20 s … capped at NAK_MAX_DELAY_SECONDS."""
    exponent = min(max(num_delivered - 1, 0), 16)
    return min(NAK_BASE_DELAY_SECONDS * (2**exponent), NAK_MAX_DELAY_SECONDS)


def result_is_not_ready(envelope: dict[str, Any], result: Any) -> bool:
    """A ``blocked`` irrigation closure means its inputs are not visible yet: retry later.

    Scoped to ``irrigation.execution.completed``: ``season.closed`` also reports
    ``blocked`` as a final verdict for this delivery. A later outcome can request
    a fresh evaluation through the transactional v330 cursor.
    """
    return (
        str(envelope.get("event_type") or "") == "irrigation.execution.completed"
        and isinstance(result, dict)
        and result.get("status") == "blocked"
    )


async def publish_dead_letter(js: Any, msg: Any, *, reason: str, num_delivered: int) -> bool:
    """Best-effort: publish the original envelope plus reason to DLQ_SUBJECT. Never raises."""
    try:
        metadata = msg.metadata
        source_id = f"{metadata.stream}:{metadata.sequence.stream}"
    except Exception:  # noqa: BLE001 — core message or test double without metadata
        source_id = None
    try:
        data = msg.data
        body = {
            "dead_lettered_at": datetime.now(UTC).isoformat(),
            "envelope": data.decode("utf-8", errors="replace")
            if isinstance(data, bytes | bytearray)
            else str(data),
            "num_delivered": num_delivered,
            "reason": reason[:500],
            "source_id": source_id,
            "source_subject": getattr(msg, "subject", None),
            "worker": "canonical-execution-learning-worker",
        }
        headers = {"Nats-Msg-Id": f"{DLQ_SUBJECT}:{source_id}"} if source_id else None
        await js.publish(
            "sahool.dlq.canonical_execution_learning",
            json.dumps(body, sort_keys=True).encode("utf-8"),
            headers=headers,
        )
        return True
    except Exception:  # noqa: BLE001 — the caller keeps the message instead of dropping it
        LOGGER.exception("dead-letter publish failed (%s); message kept for redelivery", reason)
        return False


async def _terminate(msg: Any, js: Any, *, reason: str, num_delivered: int) -> str:
    if await publish_dead_letter(js, msg, reason=reason, num_delivered=num_delivered):
        await msg.term()
        return "term"
    await msg.nak(delay=redelivery_delay(num_delivered))
    return "nak"


async def _retry_or_dead_letter(msg: Any, js: Any, *, reason: str, num_delivered: int) -> str:
    if num_delivered >= MAX_DELIVERIES:
        return await _terminate(
            msg,
            js,
            reason=f"{reason};deliveries_exhausted:{num_delivered}",
            num_delivered=num_delivered,
        )
    await msg.nak(delay=redelivery_delay(num_delivered))
    return "nak"


async def settle_delivery(msg: Any, *, pool: Any, js: Any, handler: Any = None) -> str:
    """Process one delivery and settle it: ``ack`` | ``nak`` | ``term`` (returned)."""
    num_delivered = delivery_count(msg)
    try:
        envelope = json.loads(msg.data.decode("utf-8"))
        if not isinstance(envelope, dict):
            raise ValueError("EVENT_ENVELOPE_OBJECT_REQUIRED")
        result = await (handler or handle_envelope)(pool, envelope)
    except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
        LOGGER.exception("permanent event validation failure")
        return await _terminate(
            msg, js, reason=f"permanent:{type(exc).__name__}:{exc}", num_delivered=num_delivered
        )
    except Exception as exc:  # noqa: BLE001 — anything else is retried, then dead-lettered
        LOGGER.exception("transient event processing failure")
        return await _retry_or_dead_letter(
            msg, js, reason=f"transient:{type(exc).__name__}", num_delivered=num_delivered
        )
    if result_is_not_ready(envelope, result):
        LOGGER.warning(
            "event %s not ready (%s); delivery %d of %d",
            envelope.get("event_id"),
            result.get("reason"),
            num_delivered,
            MAX_DELIVERIES,
        )
        return await _retry_or_dead_letter(
            msg, js, reason=f"not_ready:{result.get('reason')}", num_delivered=num_delivered
        )
    await msg.ack()
    return "ack"


def event_source_readiness() -> dict[str, Any]:
    """W3-01: this worker is ready only when the platform actually relays events to it.

    Every subject it consumes is published by the platform outbox relay, and that relay
    runs only with ``FEATURE_NATS_PUBLISHERS`` on. With the flag off the worker binds its
    consumers and then waits forever on subjects nobody publishes: alive, healthy by every
    other check, and idle. Readiness therefore follows the same flag the platform reads,
    so "the learning loop is running" can never be claimed while it receives nothing.
    """
    from api.event_bus import NATS_PUBLISHERS_FLAG, nats_publishers_enabled

    enabled = nats_publishers_enabled()
    return {
        "flag": NATS_PUBLISHERS_FLAG,
        "enabled": enabled,
        "status": "passed" if enabled else "publishers_disabled",
    }


REQUIRED_TABLES = (
    "decision_learning_runs",
    "season_learning_refresh_requests",
    "season_learning_event_aliases",
    "governed_model_promotion_candidates",
    "as_applied_irrigation_runs",
    "canonical_as_applied_irrigation_truths",
    "irrigation_water_ledger_reconciliations",
    "irrigation_outcome_evidence",
    "irrigation_closed_loop_records",
    "irrigation_learning_proposals",
    "events",
    "event_outbox",
    "canonical_projection_requests",
)


async def preflight() -> dict[str, Any]:
    """Fail-closed connectivity/schema check and return auditable facts."""
    import asyncpg

    import nats

    event_source = event_source_readiness()
    if not event_source["enabled"]:
        raise RuntimeError(
            f"{event_source['flag']} is off: the platform relays no events, so this worker "
            "would receive nothing — not ready"
        )
    database_url = os.environ["DATABASE_URL"]
    nats_url = os.getenv("NATS_URL", "nats://localhost:4222")
    conn = await asyncpg.connect(database_url)
    try:
        missing = await conn.fetch(
            "SELECT name FROM unnest($1::text[]) AS required(name)"
            " WHERE to_regclass('public.' || name) IS NULL",
            list(REQUIRED_TABLES),
        )
        if missing:
            raise RuntimeError(
                "missing runtime tables: " + ",".join(str(r["name"]) for r in missing)
            )
    finally:
        await conn.close()

    nc = await nats.connect(nats_url, connect_timeout=5, inbox_prefix=INBOX_PREFIX)
    try:
        js = nc.jetstream()
        await js.account_info()
        missing_subjects: list[str] = []
        subject_streams: dict[str, str] = {}
        for subject in SUBJECTS:
            try:
                subject_streams[subject] = await js.find_stream_name_by_subject(subject)
            except Exception:
                missing_subjects.append(subject)
        if missing_subjects:
            raise RuntimeError(
                "JetStream has no stream covering required subjects: " + ",".join(missing_subjects)
            )
    finally:
        await nc.drain()

    return {
        "database": {"required_tables": list(REQUIRED_TABLES), "status": "passed"},
        "jetstream": {"subject_streams": subject_streams, "status": "passed"},
        "event_source": event_source,
    }


async def run() -> None:
    import asyncpg

    import nats
    from shared.startup_retry import retry_startup_connect

    database_url = os.environ["DATABASE_URL"]
    nats_url = os.getenv("NATS_URL", "nats://localhost:4222")
    durable = os.getenv("CANONICAL_LEARNING_DURABLE", "canonical-execution-learning-v1")
    handoff_timeout = _handoff_timeout(
        os.getenv("CANONICAL_LEARNING_HANDOFF_TIMEOUT_SECONDS", str(HANDOFF_TIMEOUT_SECONDS))
    )
    # RESTART-POLICY-BYPASSES-DEPENDS-ON-HEALTH-01: إعادة restart لا تنتظر Postgres.
    pool = await retry_startup_connect(asyncpg.create_pool, database_url, min_size=1, max_size=4)
    nc = None
    try:
        nc = await nats.connect(nats_url, inbox_prefix=INBOX_PREFIX)
        js = nc.jetstream()

        async def callback(msg):
            await settle_delivery(msg, pool=pool, js=js)

        # One deadline across legacy inbox migration and all three bindings. A
        # rollout must release the old owner before this expires; connectivity
        # preflight alone does not certify that this process has subscribed.
        async with asyncio.timeout(handoff_timeout):
            await retarget_foreign_deliveries(
                nc, js, durable_base=durable, handoff_timeout=handoff_timeout
            )
            await subscribe_subjects(
                js, durable_base=durable, callback=callback, handoff_timeout=handoff_timeout
            )
        while True:
            await asyncio.sleep(3600)
    finally:
        # Startup errors and cancellation reach this cleanup too. Cleanup errors
        # are logged without replacing the original startup/cancellation cause.
        if nc is not None:
            try:
                await asyncio.wait_for(nc.drain(), CLEANUP_TIMEOUT_SECONDS)
            except Exception:
                LOGGER.exception("worker NATS drain failed during shutdown")
            finally:
                if not nc.is_closed:
                    try:
                        await asyncio.wait_for(nc.close(), CLEANUP_TIMEOUT_SECONDS)
                    except Exception:
                        LOGGER.exception("worker NATS close failed during shutdown")
        try:
            await asyncio.wait_for(pool.close(), CLEANUP_TIMEOUT_SECONDS)
        except Exception:
            LOGGER.exception("worker database close failed during shutdown; terminating pool")
            try:
                pool.terminate()
            except Exception:
                LOGGER.exception("worker database termination failed during shutdown")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="check PostgreSQL schema and NATS JetStream, then exit",
    )
    parser.add_argument(
        "--preflight-json",
        action="store_true",
        help="emit preflight facts as JSON for SHA-bound runtime evidence",
    )
    args = parser.parse_args()
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    if args.preflight or args.preflight_json:
        result = asyncio.run(preflight())
        if args.preflight_json:
            print(json.dumps(result, sort_keys=True))
    else:
        asyncio.run(run())


# ────────────────────────────────────────────────────────────────────────────
# Owned fixture lifecycle for the projection worker's JetStream acceptance job.
#
# The mutable request must commit before another process can see it. Its identifiers
# and fixture tag bind cleanup even when a probe runs under a migration role.
# The immutable evidence and outbox remain available for audit.
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ProjectionFixture:
    tenant_id: UUID
    request_id: UUID
    field_id: UUID

    @property
    def scope(self):
        return self.request_id, self.tenant_id, str(self.field_id), f"live-{self.request_id}"

    async def enqueue(self, conn, payload: dict) -> None:
        if (
            payload.get("tenant_id") != str(self.tenant_id)
            or payload.get("field_id") != str(self.field_id)
            or payload.get("season_id") != self.scope[3]
            or payload.get("operational_recommendation_allowed") is not False
            or payload.get("limitations") != ["LIVE_GATE_FIXTURE"]
            or payload.get("status") != "blocked"
        ):
            raise ValueError("invalid_projection_fixture")
        await conn.execute(
            """INSERT INTO canonical_projection_requests (
                 request_id, tenant_id, projection_type, field_id, season_id,
                 canonical_payload, evidence_payload
               ) VALUES ($1,$2,'salinity',$3,$4,$5::jsonb,'[]'::jsonb)""",
            *self.scope,
            json.dumps(payload, sort_keys=True, allow_nan=False),
        )

    async def remove(self, conn) -> None:
        result = await conn.execute(
            """DELETE FROM canonical_projection_requests
                 WHERE request_id=$1 AND tenant_id=$2 AND field_id=$3 AND season_id=$4
                   AND projection_type='salinity'
                   AND canonical_payload->'limitations'='["LIVE_GATE_FIXTURE"]'::jsonb""",
            *self.scope,
        )
        if result != "DELETE 1":
            raise RuntimeError("projection_fixture_scope_changed")
