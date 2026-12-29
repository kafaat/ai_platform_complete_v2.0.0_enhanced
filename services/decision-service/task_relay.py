"""One opt-in batch of human task notifications. A broker ACK is never an execution receipt."""

import asyncio
import json
import os
import re
from uuid import UUID

from persistence import _execution_request_max_age_s, acquire_connection, sor_enabled

_NEXT = """
SELECT e.event_id, r.execution_request_id
FROM decision_outbox_events e
JOIN decision_execution_requests r
  ON r.tenant_id=e.tenant_id AND r.execution_request_id=e.aggregate_id
JOIN decision_record d ON d.tenant_id=r.tenant_id AND d.decision_id=r.decision_id
JOIN decision_execution_plans p ON p.tenant_id=r.tenant_id AND p.decision_id=r.decision_id
  AND p.execution_plan_id=r.execution_plan_id
WHERE e.tenant_id=$1::uuid AND e.status='pending' AND e.published_at IS NULL
  AND e.event_type='EXECUTION_REQUEST_CREATED' AND e.aggregate_type='decision_execution_requests'
  AND e.payload->>'target_type'='task' AND e.payload->>'target_id'=r.target_id
  AND e.payload->>'dispatch_authorization_id'=r.dispatch_authorization_id
  AND r.status='queued' AND r.target_type='task' AND r.operation_type='irrigation'
  AND r.requested_at >= clock_timestamp() - $2::float8 * interval '1 second'
  AND d.decision_value->'task_source'->>'target_id'=r.target_id
  AND d.review_state='approved' AND p.status='planned' AND p.planned_end>clock_timestamp()
  AND p.decision_value_digest=d.decision_value_digest
ORDER BY e.created_at, e.event_id LIMIT 1 FOR UPDATE OF e SKIP LOCKED
"""


def subject(tenant):
    return f"sahool.decisions.{UUID(tenant)}.task.queued.v1"


async def publish_one(js, tenant: str, stream: str) -> bool:
    """Use one row lock per bounded publish. Redeliveries must use the same durable claim."""
    tenant = str(UUID(tenant))
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", stream):
        raise ValueError("invalid task stream")
    conn = await acquire_connection()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
            row = await conn.fetchrow(_NEXT, tenant, _execution_request_max_age_s())
            if row is None:
                return False
            event = row["event_id"]
            pointer = {"tenant_id": tenant, "execution_request_id": row["execution_request_id"]}
            ack = await asyncio.wait_for(
                js.publish(
                    subject(tenant),
                    json.dumps(pointer, sort_keys=True).encode(),
                    stream=stream,
                    headers={"Nats-Msg-Id": event},
                    timeout=2,
                ),
                3,
            )
            if ack.stream != stream or not ack.seq:
                raise RuntimeError("task stream did not acknowledge")
            changed = await conn.execute(
                """UPDATE decision_outbox_events SET status='published',published_at=clock_timestamp()
                   WHERE tenant_id=$1::uuid AND event_id=$2 AND status='pending'""",
                tenant,
                event,
            )
            if changed != "UPDATE 1":
                raise RuntimeError("task outbox conflict")
            return True
    finally:
        await conn.close()


async def run_batch():
    if os.getenv("DECISION_TASK_RELAY_ENABLED") != "1" or not sor_enabled():
        raise RuntimeError("task relay disabled or no authoritative decision database")
    import nats

    tenant = str(UUID(os.environ["DECISION_TASK_TENANT"]))
    stream = os.environ["DECISION_TASK_STREAM"]
    url = os.environ["NATS_URL"].strip()
    if not url:
        raise ValueError("missing NATS_URL")
    client = await asyncio.wait_for(
        nats.connect(
            url,
            name="decision-task-relay",
            allow_reconnect=False,
            connect_timeout=2,
        ),
        5,
    )
    try:
        js = client.jetstream()
        count = 0
        while count < 25 and await publish_one(js, tenant, stream):
            count += 1
        return count
    finally:
        await client.close()


if __name__ == "__main__":
    print(json.dumps({"task_notifications_acknowledged": asyncio.run(run_batch())}))
