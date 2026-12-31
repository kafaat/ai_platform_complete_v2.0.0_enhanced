"""Deliver reviewed human irrigation notices to a durable, recipient-owned JetStream inbox.

One immutable inbox subject per request is both the human task and its delivery evidence.
The consumer never executes equipment commands and never treats a transport timeout as failure.
"""

import asyncio
import hashlib
import hmac
import json
import math
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from uuid import UUID

from nats.js.api import AckPolicy, DiscardPolicy, RetentionPolicy, StorageType
from nats.js.errors import NotFoundError
from persistence import (
    _execution_request_max_age_s,
    _production_environment,
    acquire_connection,
    claim_execution_request,
    record_execution_receipt,
    sor_enabled,
)
from task_relay import subject

# Lookup also works after expiry or revocation. It authorizes no new delivery. A saved
# provider receipt can be reconciled without reopening an expired action window.
_SOURCE = """
SELECT r.target_id=$3 AS target_matches, r.dispatch_authorization_id, r.decision_id, d.field_id,
       d.decision_value->'task_source'->>'season_id' AS season_id,
       EXTRACT(EPOCH FROM clock_timestamp() - r.requested_at)::float8 AS request_age_s,
       e.status='published' AND e.published_at IS NOT NULL AS published
FROM decision_execution_requests r
JOIN decision_record d ON d.tenant_id=r.tenant_id AND d.decision_id=r.decision_id
JOIN decision_outbox_events e ON e.tenant_id=r.tenant_id AND e.aggregate_id=r.execution_request_id
WHERE r.tenant_id=$1::uuid AND r.execution_request_id=$2
  AND r.target_type='task' AND r.operation_type='irrigation'
  AND d.decision_value->'task_source'->>'target_id'=r.target_id
  AND e.event_id=$4 AND e.event_type='EXECUTION_REQUEST_CREATED'
  AND e.aggregate_type='decision_execution_requests' AND e.payload->>'target_type'='task'
  AND e.payload->>'target_id'=r.target_id
  AND e.payload->>'dispatch_authorization_id'=r.dispatch_authorization_id
"""


class DeliveryOutcome(Enum):
    ACCEPTED = "accepted"
    DEFERRED = "deferred"
    REJECTED = "rejected"


def _source_refusal(row, *, standby: bool) -> DeliveryOutcome | None:
    """None means the pointer may proceed to inbox readback, not acceptance."""
    if not row:
        # The relay only publishes a pointer for a committed outbox identity.
        return DeliveryOutcome.DEFERRED if standby else DeliveryOutcome.REJECTED
    # The relay subject is tenant-wide. A different target can still consume
    # this committed pointer, so a mismatched worker must never terminate it.
    if not row["target_matches"]:
        return DeliveryOutcome.DEFERRED
    if not row["published"] or not row["field_id"] or not row["season_id"]:
        # Broker publish can succeed before the outbox status update commits.
        return DeliveryOutcome.DEFERRED
    return None


@dataclass(frozen=True)
class Recipient:
    tenant: str
    target: str
    stream: str
    durable: str
    inbox: str
    key: bytes = field(repr=False)

    def __post_init__(self):
        if (
            str(UUID(self.tenant)) != self.tenant
            or self.stream == self.inbox
            or len(self.key.strip()) < 32
            or not all(
                re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", s)
                for s in (self.target, self.stream, self.durable, self.inbox)
            )
        ):
            raise ValueError("invalid task recipient configuration")

    @property
    def prefix(self):
        return f"sahool.tasks.{self.tenant}.{self.target}.inbox."

    async def bind(self, js):
        """Only bind existing resources. Never create or relax broker policy at runtime."""
        source = (await js.consumer_info(self.stream, self.durable)).config
        if (
            source.durable_name != self.durable
            or source.deliver_subject
            or source.filter_subject != subject(self.tenant)
            or source.filter_subjects
            or source.ack_policy != AckPolicy.EXPLICIT
            or source.headers_only
        ):
            raise RuntimeError("expected tenant-scoped explicit-ack pull consumer")
        cfg = (await js.stream_info(self.inbox)).config
        if (
            cfg.subjects != [self.prefix + "*"]
            or cfg.retention != RetentionPolicy.LIMITS
            or cfg.storage != StorageType.FILE
            or cfg.max_age != 0
            or cfg.no_ack
            or cfg.max_msgs_per_subject != 1
            or cfg.discard != DiscardPolicy.NEW
            or not cfg.discard_new_per_subject
            or not cfg.deny_delete
            or not cfg.deny_purge
            or cfg.allow_rollup_hdrs
            or cfg.subject_transform
            or cfg.sources
            or cfg.mirror
        ):
            raise RuntimeError("expected immutable recipient-owned task inbox")
        return await js.pull_subscribe_bind(consumer=self.durable, stream=self.stream)

    async def _still_unclaimed(self, rid: str) -> bool:
        # Re-read after the claim refusal. A racing claim may already have sent
        # a notice, in which case the pointer is still needed for receipt recovery.
        conn = await acquire_connection()
        try:
            async with conn.transaction(readonly=True):
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", self.tenant)
                return await conn.fetchval(
                    """SELECT NOT pg_is_in_recovery() AND EXISTS (
                           SELECT 1 FROM decision_execution_requests r
                           WHERE r.tenant_id=$1::uuid AND r.execution_request_id=$2
                             AND r.target_id=$3 AND r.status='queued'
                             AND NOT EXISTS (
                                 SELECT 1 FROM decision_execution_delivery_attempts a
                                 WHERE a.tenant_id=r.tenant_id
                                   AND a.execution_request_id=r.execution_request_id))""",
                    self.tenant,
                    rid,
                    self.target,
                )
        finally:
            await conn.close()

    async def deliver(self, js, msg) -> DeliveryOutcome:
        """Accept only after durable provider readback and the authoritative receipt."""
        if msg.subject != subject(self.tenant) or len(msg.data) > 1024:
            return DeliveryOutcome.REJECTED
        try:
            pointer = json.loads(msg.data)
        except (ValueError, RecursionError):
            return DeliveryOutcome.REJECTED
        if (
            not isinstance(pointer, dict)
            or set(pointer) != {"tenant_id", "execution_request_id"}
            or pointer["tenant_id"] != self.tenant
        ):
            return DeliveryOutcome.REJECTED
        rid = pointer["execution_request_id"]
        event = (msg.headers or {}).get("Nats-Msg-Id")
        if not event or not isinstance(rid, str) or not re.fullmatch(r"exec_[0-9a-f]{20}", rid):
            return DeliveryOutcome.REJECTED
        started = asyncio.get_running_loop().time()
        conn = await acquire_connection()
        try:
            async with conn.transaction(readonly=True):
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", self.tenant)
                # A standby can lag the relay, so absence there is inconclusive.
                standby = await conn.fetchval("SELECT pg_is_in_recovery()")
                row = await conn.fetchrow(_SOURCE, self.tenant, rid, self.target, event)
        finally:
            await conn.close()
        refusal = _source_refusal(row, standby=standby)
        if refusal is not None:
            return refusal
        destination = self.prefix + rid
        token = hmac.digest(self.key, destination.encode(), "sha256").hex()
        identity = dict(
            tenant_id=self.tenant,
            execution_request_id=rid,
            adapter_id=self.target,
            delivery_token=token,
        )
        notice = json.dumps(
            {
                **pointer,
                "target_id": self.target,
                "operation_type": "irrigation",
                "field_id": row["field_id"],
                "season_id": row["season_id"],
                "decision_id": row["decision_id"],
                "dispatch_authorization_id": row["dispatch_authorization_id"],
            },
            sort_keys=True,
        ).encode()
        try:
            saved = await js.get_last_msg(self.inbox, destination)
        except NotFoundError:
            # Only an absent task can reach the live grant check. Replay responses
            # with zero remaining seconds permit receipt recovery only.
            claim = await claim_execution_request(**identity, adapter_kind="task")
            if (
                claim.get("status") == "conflict"
                and claim.get("reason") in {"execution_request_expired", "plan_expired"}
                and not standby
                and await self._still_unclaimed(rid)
            ):
                return DeliveryOutcome.REJECTED
            window = claim.get("plan_window_remaining_s")
            if (
                claim.get("status") != "ok"
                or claim.get("authoritative") is not True
                or claim.get("persisted") is not True
                or claim.get("execution_request_id") != rid
                or claim.get("dispatch_authorization_id") != row["dispatch_authorization_id"]
                or claim.get("adapter_id") != self.target
                or claim.get("adapter_kind") != "task"
                or type(window) not in (float, int)
                or not math.isfinite(window)
            ):
                return DeliveryOutcome.DEFERRED
            remaining = min(window, _execution_request_max_age_s() - row["request_age_s"])
            remaining -= asyncio.get_running_loop().time() - started
            if remaining <= 0:
                return DeliveryOutcome.DEFERRED
            # A competing worker or a lost PubAck cannot replace the first notice.
            # A failed publish is ambiguous: leave the pointer unacked for readback.
            async with asyncio.timeout(min(remaining, 3)):
                ack = await js.publish(
                    destination,
                    notice,
                    stream=self.inbox,
                    headers={"Nats-Expected-Last-Subject-Sequence": "0"},
                    timeout=2,
                )
            if ack.stream != self.inbox or not ack.seq:
                return DeliveryOutcome.DEFERRED
            saved = await js.get_last_msg(self.inbox, destination)
            if saved.seq != ack.seq:
                return DeliveryOutcome.DEFERRED
        if not saved.seq or saved.subject != destination or saved.data != notice:
            return DeliveryOutcome.DEFERRED
        receipt = "task_" + hashlib.sha256(destination.encode()).hexdigest()[:32]
        result = await record_execution_receipt(
            **identity,
            receipt_id=receipt,
            receipt_status="accepted",
            receipt_payload={
                "provider_task_id": destination,
                "stream": self.inbox,
                "sequence": saved.seq,
            },
        )
        if (
            result.get("status") == "ok"
            and result.get("persisted") is True
            and result.get("authoritative") is True
            and result.get("execution_state") == "accepted"
            and result.get("receipt_id") == receipt
            and result.get("execution_request_id") == rid
        ):
            return DeliveryOutcome.ACCEPTED
        return DeliveryOutcome.DEFERRED


async def run_batch():
    import nats

    if os.getenv("DECISION_TASK_RECIPIENT_ENABLED") != "1" or not sor_enabled():
        raise RuntimeError("task recipient disabled or no authoritative decision database")
    recipient = Recipient(
        tenant=str(UUID(os.environ["DECISION_TASK_TENANT"])),
        target=os.environ["IRRIGATION_TASK_TARGET_ID"],
        stream=os.environ["DECISION_TASK_STREAM"],
        durable=os.environ["DECISION_TASK_CONSUMER"],
        inbox=os.environ["DECISION_TASK_INBOX"],
        key=os.environ["DECISION_TASK_DELIVERY_KEY"].encode(),
    )
    url = os.environ["NATS_URL"].strip()
    if not url or (_production_environment() and not url.startswith("tls://")):
        raise ValueError("invalid task broker configuration")
    client = await asyncio.wait_for(
        nats.connect(
            url,
            name="decision-task-recipient",
            allow_reconnect=False,
            connect_timeout=2,
        ),
        5,
    )
    try:
        js = client.jetstream()
        sub = await recipient.bind(js)
        accepted = deferred = rejected = 0
        # Read ahead within a separate scan budget. Delayed NAKs still occupy
        # MaxAckPending, so give terminally invalid pointers a distinct disposition.
        for _ in range(100):
            if accepted >= 25:
                break
            try:
                (msg,) = await sub.fetch(1, timeout=1)
            except nats.errors.TimeoutError:
                break
            async with asyncio.timeout(12):
                outcome = await recipient.deliver(js, msg)
                if outcome is DeliveryOutcome.ACCEPTED:
                    await msg.ack_sync(timeout=2)
                    accepted += 1
                elif outcome is DeliveryOutcome.REJECTED:
                    await msg.term()
                    rejected += 1
                else:
                    await msg.nak(delay=30)
                    deferred += 1
        if rejected:
            await client.flush(timeout=2)
        return {"accepted": accepted, "deferred": deferred, "rejected": rejected}
    finally:
        await client.close()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_batch())))
