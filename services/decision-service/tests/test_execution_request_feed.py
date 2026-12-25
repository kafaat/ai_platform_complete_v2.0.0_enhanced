"""ACTUATOR-DISPATCH-CONSUMER — the governed physical-delivery chain on real Postgres.

Proves the P0 closure from the 2026-07-12 consumers audit end-to-end at the
decision-service boundary: a queued equipment request appears on the discovery
feed, disappears once claimed (in-flight), and reaches a terminal accepted state
after the adapter receipt — approved decision → plan → authorization → request →
claim → receipt. Mirror mode is a fail-closed 503, never an empty feed.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
DB = os.getenv("DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not DB, reason="requires real Postgres")
TENANT = "00000000-0000-0000-0000-000000009201"


def _run(c):
    return asyncio.run(c)


async def _connect():
    import asyncpg

    return await asyncpg.connect(DB, statement_cache_size=0)


async def _seed_authorized_chain(plan_window_s=None):
    """approved decision → plan → dispatch authorization (the governed prerequisites)."""
    did, rid, lin = "dec_" + uuid4().hex, "rev_" + uuid4().hex, "lin_" + uuid4().hex
    pid, aid = "xplan_" + uuid4().hex, "dauth_" + uuid4().hex
    c = await _connect()
    try:
        await c.execute(
            # The approved decision names its field: an opening command must be field-bound.
            "INSERT INTO decision_record(decision_id,tenant_id,decision_type,stage,decision_value,review_state,candidate_lineage_id,field_id) VALUES($1,$2::uuid,'candidate','candidate',$3::jsonb,'approved',$4,'pivot-7')",
            did,
            TENANT,
            json.dumps({"candidate_lineage_id": lin}),
            lin,
        )
        await c.execute(
            "INSERT INTO decision_reviews(review_id,decision_id,tenant_id,action,previous_state,new_state,reason,reviewed_by,candidate_lineage_id,idempotency_key,request_hash,policy_version) VALUES($1,$2,$3::uuid,'approve','pending_approval','approved','ok','r',$4,$5,$6,'p1')",
            rid,
            did,
            TENANT,
            lin,
            "r-" + uuid4().hex,
            uuid4().hex,
        )
        # The plan names the valve it approved: an equipment request on a plan that binds no
        # target is refused (plan_target_unbound).
        await c.execute(
            "INSERT INTO decision_execution_plans(execution_plan_id,tenant_id,decision_id,review_id,candidate_lineage_id,operation_type,required_resources,status,idempotency_key,request_hash,created_by,planned_end) VALUES($1,$2::uuid,$3,$4,$5,'irrigation','[{\"target_id\": \"valve-7\"}]'::jsonb,'planned',$6,$7,'p',now()+$8::double precision*interval '1 second')",
            pid,
            TENANT,
            did,
            rid,
            lin,
            "p-" + uuid4().hex,
            uuid4().hex,
            plan_window_s,
        )
        await c.execute(
            "INSERT INTO decision_dispatch_authorizations(dispatch_authorization_id,tenant_id,execution_plan_id,decision_id,review_id,candidate_lineage_id,expected_plan_state,status,policy_version,weather_snapshot_id,resource_snapshot_id,authorization_reason,idempotency_key,request_hash,authorized_by) VALUES($1,$2::uuid,$3,$4,$5,$6,'planned','authorized','p1','w1','r1','ok',$7,$8,'m')",
            aid,
            TENANT,
            pid,
            did,
            rid,
            lin,
            "a-" + uuid4().hex,
            uuid4().hex,
        )
        return aid, pid, did
    finally:
        await c.close()


def _queue_equipment_request(
    aid: str, pid: str, did: str, duration_sec: int = 600, command: str = "open"
) -> str:
    from persistence import create_execution_request

    res = _run(
        create_execution_request(
            tenant_id=TENANT,
            dispatch_authorization_id=aid,
            requested_by="operator",
            payload=SimpleNamespace(
                dispatch_authorization_id=aid,
                execution_plan_id=pid,
                decision_id=did,
                target_type="equipment",
                target_id="valve-7",
                operation_type="irrigation",
                command_payload={
                    "device_id": "valve-7",
                    "command": command,
                    "risk_level": "low",
                    "field_id": "pivot-7",
                    # ACTUATOR-OPEN-WITHOUT-DURATION-01: an opening request carries a bounded
                    # duration in the nested payload, the only place the actuator reads it.
                    "payload": {"duration_sec": duration_sec} if command == "open" else {},
                },
                idempotency_key="e-" + uuid4().hex,
            ),
        )
    )
    assert res["status"] == "ok" and res["execution_state"] == "queued", res
    return res["execution_request_id"]


def test_feed_claim_receipt_full_chain():
    from persistence import (
        claim_execution_request,
        list_queued_execution_requests,
        record_execution_receipt,
    )

    aid, pid, did = _run(_seed_authorized_chain())
    req_id = _queue_equipment_request(aid, pid, did)

    # (1) الطلب المصفوف يظهر على feed الاكتشاف بحمولته الكاملة.
    feed = _run(list_queued_execution_requests(tenant_id=TENANT, target_type="equipment"))
    assert feed["authoritative"] is True and feed["read_only"] is True
    mine = [i for i in feed["items"] if i["execution_request_id"] == req_id]
    assert len(mine) == 1
    assert mine[0]["target_id"] == "valve-7"
    assert mine[0]["command_payload"]["command"] == "open"
    assert mine[0]["decision_id"] == did

    # (2) المطالبة الذرّيّة تسحبه من الـfeed (قيد التسليم — لا adapter ثانٍ يراه).
    token = uuid4().hex
    claim = _run(
        claim_execution_request(
            tenant_id=TENANT,
            execution_request_id=req_id,
            adapter_id="actuator-service",
            adapter_kind="equipment",
            delivery_token=token,
        )
    )
    assert claim["status"] == "ok", claim
    feed_after = _run(list_queued_execution_requests(tenant_id=TENANT, target_type="equipment"))
    assert not [i for i in feed_after["items"] if i["execution_request_id"] == req_id]

    # (3) إيصال الـadapter يُنهي الطلب accepted — السلسلة كاملة قرار→تسليم مُثبَتة.
    receipt = _run(
        record_execution_receipt(
            tenant_id=TENANT,
            execution_request_id=req_id,
            adapter_id="actuator-service",
            delivery_token=token,
            receipt_id="rcpt_" + uuid4().hex[:12],
            receipt_status="accepted",
            receipt_payload={"published": True, "device_id": "valve-7"},
        )
    )
    assert receipt["status"] == "ok", receipt

    async def final_state():
        c = await _connect()
        try:
            return await c.fetchval(
                "SELECT status FROM decision_execution_requests WHERE execution_request_id=$1",
                req_id,
            )
        finally:
            await c.close()

    assert _run(final_state()) == "accepted"


def test_feed_filters_and_tenant_isolation():
    from persistence import list_queued_execution_requests

    aid, pid, did = _run(_seed_authorized_chain())
    req_id = _queue_equipment_request(aid, pid, did)

    # فلتر task لا يعيد طلب equipment.
    tasks = _run(list_queued_execution_requests(tenant_id=TENANT, target_type="task"))
    assert not [i for i in tasks["items"] if i["execution_request_id"] == req_id]

    # مستأجر آخر لا يرى الطلب إطلاقاً.
    other = _run(
        list_queued_execution_requests(
            tenant_id="00000000-0000-0000-0000-000000009202", target_type="equipment"
        )
    )
    assert not [i for i in other["items"] if i["execution_request_id"] == req_id]


def test_http_feed_contract_queued_only_and_mirror_503(monkeypatch):
    import importlib.util

    from fastapi.testclient import TestClient

    spec = importlib.util.spec_from_file_location("decision_feed_main", SERVICE_DIR / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    client = TestClient(mod.app)

    ok = client.get(
        "/v1/execution-requests",
        params={"state": "queued", "target_type": "equipment"},
        headers={"X-Tenant-Id": TENANT},
    )
    assert ok.status_code == 200 and ok.json()["read_only"] is True

    not_a_feed = client.get(
        "/v1/execution-requests", params={"state": "accepted"}, headers={"X-Tenant-Id": TENANT}
    )
    assert not_a_feed.status_code == 422

    monkeypatch.setenv("DECISION_SERVICE_SOR_ENABLED", "false")
    mirror = client.get("/v1/execution-requests", headers={"X-Tenant-Id": TENANT})
    assert mirror.status_code == 503


def test_recovery_feed_lists_inflight_claims_for_the_same_adapter_only():
    """استرداد فقدان الإيصال: المطالبة بلا إيصال تظهر على feed الاسترداد للـadapter
    نفسه فقط، وتختفي بعد الإيصال — برهان حقيقيّ على Postgres للمسار المُسلَّم."""
    from persistence import (
        claim_execution_request,
        list_inflight_execution_requests,
        record_execution_receipt,
    )

    aid, pid, did = _run(_seed_authorized_chain())
    req_id = _queue_equipment_request(aid, pid, did)
    token = uuid4().hex
    claim = _run(
        claim_execution_request(
            tenant_id=TENANT,
            execution_request_id=req_id,
            adapter_id="actuator-service",
            adapter_kind="equipment",
            delivery_token=token,
        )
    )
    assert claim["status"] == "ok", claim

    mine = _run(list_inflight_execution_requests(tenant_id=TENANT, adapter_id="actuator-service"))
    assert [i for i in mine["items"] if i["execution_request_id"] == req_id]

    other = _run(list_inflight_execution_requests(tenant_id=TENANT, adapter_id="another-adapter"))
    assert not [i for i in other["items"] if i["execution_request_id"] == req_id]

    receipt = _run(
        record_execution_receipt(
            tenant_id=TENANT,
            execution_request_id=req_id,
            adapter_id="actuator-service",
            delivery_token=token,
            receipt_id="rcpt_" + uuid4().hex[:12],
            receipt_status="accepted",
            receipt_payload={"published": True},
        )
    )
    assert receipt["status"] == "ok", receipt
    after = _run(list_inflight_execution_requests(tenant_id=TENANT, adapter_id="actuator-service"))
    assert not [i for i in after["items"] if i["execution_request_id"] == req_id]
    reclaimed = _run(
        claim_execution_request(
            tenant_id=TENANT,
            execution_request_id=req_id,
            adapter_id="actuator-service",
            adapter_kind="equipment",
            delivery_token=token,
        )
    )
    assert reclaimed["reason"] == "execution_request_already_receipted"


@pytest.mark.parametrize("expire", ["request", "plan"])
def test_recovery_rechecks_age_and_plan_before_republish(expire, monkeypatch):
    from persistence import claim_execution_request, list_inflight_execution_requests

    aid, pid, did = _run(_seed_authorized_chain(2 if expire == "plan" else None))
    # The plan closes in 2 s, so the opening it carries must fit inside that window.
    req_id = _queue_equipment_request(aid, pid, did, duration_sec=1)
    auth = dict(
        tenant_id=TENANT,
        execution_request_id=req_id,
        adapter_id="actuator-service",
        adapter_kind="equipment",
        delivery_token=uuid4().hex,
    )
    first_claim = _run(claim_execution_request(**auth))
    replay = _run(claim_execution_request(**auth))
    assert not first_claim["replay"] and replay["replay"]
    assert first_claim["dispatch_authorization_id"] == replay["dispatch_authorization_id"] == aid

    if expire == "request":
        monkeypatch.setenv("DECISION_EXECUTION_REQUEST_MAX_AGE_S", "0.000001")
    else:
        _run(asyncio.sleep(2.1))

    rejected = _run(claim_execution_request(**auth))
    assert rejected["reason"] == (
        "execution_request_expired" if expire == "request" else "plan_expired"
    )
    feed = _run(list_inflight_execution_requests(tenant_id=TENANT, adapter_id=auth["adapter_id"]))
    assert req_id not in [item["execution_request_id"] for item in feed["items"]]


def test_replayed_claim_reports_age_from_original_stored_timestamp():
    from persistence import claim_execution_request

    aid, pid, did = _run(_seed_authorized_chain())
    request_id = _queue_equipment_request(aid, pid, did)
    auth = dict(
        tenant_id=TENANT,
        execution_request_id=request_id,
        adapter_id="actuator-service",
        adapter_kind="equipment",
        delivery_token=uuid4().hex,
    )
    first = _run(claim_execution_request(**auth))
    assert first["replay"] is False and first["claim_age_s"] >= 0

    async def simulate_elapsed_time():
        conn = await _connect()
        try:
            async with conn.transaction():
                # Simulate elapsed owner time without sleeping. The normal writer cannot move
                # the immutable original timestamp after the claim.
                await conn.execute("SET LOCAL session_replication_role = replica")
                return await conn.fetchval(
                    """UPDATE decision_execution_delivery_attempts
                       SET claimed_at = claimed_at - interval '46 seconds'
                       WHERE tenant_id=$1::uuid AND execution_request_id=$2 RETURNING claimed_at""",
                    TENANT,
                    request_id,
                )
        finally:
            await conn.close()

    original = _run(simulate_elapsed_time())
    replay = _run(claim_execution_request(**auth))
    again = _run(claim_execution_request(**auth))
    assert replay["replay"] is True and again["replay"] is True
    assert (
        first["delivery_attempt_id"]
        == replay["delivery_attempt_id"]
        == again["delivery_attempt_id"]
    )
    assert original == datetime.fromisoformat(replay["claimed_at"])
    assert replay["claimed_at"] == again["claimed_at"]
    assert 46 <= replay["claim_age_s"] <= again["claim_age_s"]


# ── a CLOSE is never behind the openings an engaged kill switch keeps in the queue ──
def _other_tenant(monkeypatch) -> str:
    """A tenant of this test alone: the feeds below are read page by page."""
    tenant = str(uuid4())
    monkeypatch.setattr(sys.modules[__name__], "TENANT", tenant)
    return tenant


@pytest.mark.parametrize("spelling", ["close", " CLOSE_Valve\t", "stop_irrigation"])
def test_feed_puts_a_close_before_older_openings(monkeypatch, spelling):
    """Three openings queued before it, a page of two: the CLOSE is on the first page. The
    openings stay in the order they were requested, and so do two CLOSE commands."""
    from persistence import list_queued_execution_requests

    tenant = _other_tenant(monkeypatch)
    opens = [_queue_equipment_request(*_run(_seed_authorized_chain())) for _ in range(3)]
    closes = [
        _queue_equipment_request(*_run(_seed_authorized_chain()), command=command)
        for command in (spelling, "close")
    ]

    def page(limit: int) -> list[str]:
        feed = _run(
            list_queued_execution_requests(tenant_id=tenant, target_type="equipment", limit=limit)
        )
        assert feed["closes_first"] is True
        return [item["execution_request_id"] for item in feed["items"]]

    assert page(2) == closes
    assert page(20) == closes + opens


def test_recovery_feed_puts_a_close_before_older_openings(monkeypatch):
    from persistence import claim_execution_request, list_inflight_execution_requests

    tenant = _other_tenant(monkeypatch)
    ids = [
        _queue_equipment_request(*_run(_seed_authorized_chain()), command=command)
        for command in ("open", "open", "close")
    ]
    for req_id in ids:
        claim = _run(
            claim_execution_request(
                tenant_id=tenant,
                execution_request_id=req_id,
                adapter_id="actuator-service",
                adapter_kind="equipment",
                delivery_token=uuid4().hex,
            )
        )
        assert claim["status"] == "ok", claim
    feed = _run(
        list_inflight_execution_requests(tenant_id=tenant, adapter_id="actuator-service", limit=2)
    )
    assert feed["closes_first"] is True
    assert [item["execution_request_id"] for item in feed["items"]] == [ids[2], ids[0]]


def test_the_claim_of_an_opening_names_a_later_close_to_the_same_target(monkeypatch):
    """The actuator must not send an OPEN after a CLOSE that was asked for later. It may not know
    of the CLOSE (sent while its database was down, by another replica, before a restart)."""
    from persistence import claim_execution_request

    _other_tenant(monkeypatch)

    async def sql(statement, *args):
        c = await _connect()
        try:
            async with c.transaction():
                await c.execute("SET LOCAL session_replication_role = replica")
                await c.execute(statement, *args)
        finally:
            await c.close()

    def ask(command: str, second: int) -> str:
        """Requested ``second`` seconds into a minute that lies in the recent past."""
        req_id = _queue_equipment_request(*_run(_seed_authorized_chain()), command=command)
        moment = base + timedelta(seconds=second)
        _run(
            sql(
                "UPDATE decision_execution_requests SET requested_at=$2 WHERE execution_request_id=$1",
                req_id,
                moment,
            )
        )
        return req_id

    def claim(req_id: str) -> str | None:
        token = "token-" + req_id
        first, replay = (
            _run(
                claim_execution_request(
                    tenant_id=TENANT,
                    execution_request_id=req_id,
                    adapter_id="actuator-service",
                    adapter_kind="equipment",
                    delivery_token=token,
                )
            )
            for _ in range(2)
        )
        assert first["status"] == replay["status"] == "ok" and replay["replay"] is True
        assert first["later_close_requested_at"] == replay["later_close_requested_at"]
        return first["later_close_requested_at"]

    base = datetime.now(UTC).replace(microsecond=7) - timedelta(minutes=5)
    before, same, after = ask("open", 0), ask("open", 20), ask("open", 21)
    assert claim(ask("open", 1)) is None, "no CLOSE yet"
    ask("close", 10)
    scheduled = ask("close", 40)
    _run(
        sql(
            "UPDATE decision_execution_plans p SET planned_start=now()+interval '1 hour' "
            "FROM decision_execution_requests r WHERE r.execution_request_id=$1 "
            "AND p.execution_plan_id=r.execution_plan_id",
            scheduled,
        )
    )
    elsewhere = ask(" STOP_irrigation", 50)
    _run(
        sql(
            "UPDATE decision_execution_requests SET target_id='valve-8' WHERE execution_request_id=$1",
            elsewhere,
        )
    )
    close = ask(" STOP_irrigation\t", 20)
    expected = (base + timedelta(seconds=20)).isoformat()
    assert [claim(req_id) for req_id in (before, same, after)] == [expected, expected, None]
    assert claim(close) is None, "a CLOSE is never answered with a reason not to send it"
    # Its plan has not started, but it was handled all the same: it counts.
    _run(
        sql(
            "UPDATE decision_execution_requests SET status='accepted' WHERE execution_request_id=$1",
            scheduled,
        )
    )
    assert claim(ask("open", 30)) == (base + timedelta(seconds=40)).isoformat()


def test_the_sql_and_the_actuator_agree_on_what_a_close_is():
    """``sql_is_safe_direction`` against ``is_safe_direction`` on the payloads a request can hold."""
    from shared.actuation_killswitch import (
        SAFE_DIRECTION_COMMANDS,
        STRIPPED_CHARS,
        is_safe_direction,
        sql_is_safe_direction,
    )

    commands = [*sorted(SAFE_DIRECTION_COMMANDS), "open", "open_valve", "closed", "", None, 1]
    payloads = [{"command": c} for c in commands]
    payloads += [{"command": f"{STRIPPED_CHARS}Close{STRIPPED_CHARS}"}, {"cmd": "close"}, {}]
    payloads += [{"command": "", "cmd": "stop"}, {"command": "open", "cmd": "close"}]

    async def answers():
        c = await _connect()
        try:
            return [
                await c.fetchval(
                    f"SELECT {sql_is_safe_direction('$1::jsonb', '$2')}",
                    json.dumps(payload),
                    sorted(SAFE_DIRECTION_COMMANDS),
                )
                for payload in payloads
            ]
        finally:
            await c.close()

    expected = [is_safe_direction(p.get("command") or p.get("cmd")) for p in payloads]
    assert _run(answers()) == expected and True in expected and False in expected


def test_a_claim_says_how_much_of_the_plan_window_is_left():
    """The request fitted its window when it was created. What is left when it is claimed decides
    whether the actuator may still open (ADR-0048, addendum 4); a repeated claim says it anew."""
    from persistence import claim_execution_request

    def left(req_id: str) -> float | None:
        claim = _run(
            claim_execution_request(
                tenant_id=TENANT,
                execution_request_id=req_id,
                adapter_id="actuator-service",
                adapter_kind="equipment",
                delivery_token="token-" + req_id,
            )
        )
        assert claim["status"] == "ok", claim
        return claim["plan_window_remaining_s"]

    bounded = _queue_equipment_request(*_run(_seed_authorized_chain(plan_window_s=700)))
    first = left(bounded)
    assert 690 < first <= 700
    assert left(bounded) < first
    assert left(_queue_equipment_request(*_run(_seed_authorized_chain()))) is None
