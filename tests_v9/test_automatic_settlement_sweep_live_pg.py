"""The scheduled settlement of dispatched irrigation (ADR-0049) on live PostgreSQL.

The chain is written by its owners' own code: a real decision-service process (its own migrated
database) records the candidate, review, plan, authorization and execution request; the actuator's
``run_dispatch_consumer_once`` claims the request, records and publishes the command (only the MQTT
broker is replaced); ``handle_device_ack`` accepts the device's signed v2 ack. Then the platform
scheduler's registered task runs, and nothing in this file calls the producer: the as-applied
record, the settlement and the ledger millimetres are what the sweep made of those rows.

Two things are arranged by hand. Commands are moved back in time after the ack (the chain runs in
milliseconds, an irrigation does not), and the requester writes the plan id into the command
payload, which PR #2017 makes actuator-service do itself from the claimed request.

A valve is never moved here: physical behaviour is NOT VERIFIED.

Run: ``TEST_DATABASE_ADMIN_URL=... TEST_DATABASE_URL=... pytest -m integration <this file>``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import itertools
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import pytest

pytestmark = [pytest.mark.integration]

_CERTIFICATION_REQUIRED = os.getenv("AUTOMATIC_AS_APPLIED_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
    import httpx
    import uvicorn  # noqa: F401 - runs the decision-service process
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg is not installed")
    httpx = pytest.importorskip("httpx", reason="httpx is not installed")
    pytest.importorskip("uvicorn", reason="uvicorn is not installed")

# Refuses to import (instead of skipping) under the certification switch without the two DSNs.
from tests_v9.test_automatic_as_applied_producer_live_pg import (  # noqa: E402
    _TZ,
    Live,
    _gross_to_infiltrated,
    _local_noon,
)

_ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
_APP_DSN = os.getenv("TEST_DATABASE_URL") or ""
pytestmark.append(
    pytest.mark.skipif(
        not (_ADMIN_DSN and _APP_DSN),
        reason="needs TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL (live DB, restricted role)",
    )
)

ROOT = Path(__file__).resolve().parents[1]
DECISION = ROOT / "services" / "decision-service"
ACTUATOR = ROOT / "services" / "actuator-service"
TOKEN = "settlement-test-" + uuid.uuid4().hex
MASTER = "settlement-master-key-" + "m" * 32
UTC = dt.UTC
MIN = dt.timedelta(minutes=1)


# ── the owners ──────────────────────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def decision_service():
    """A real decision-service, system of record, on a throwaway database as the app role."""
    name = f"aswire_dec_{uuid.uuid4().hex[:10]}"

    def dsn(base: str) -> str:
        return urlunsplit(urlsplit(base)._replace(path=f"/{name}"))

    async def admin(sql: str, target: str = _ADMIN_DSN):
        conn = await asyncpg.connect(target)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    async def app_role() -> str:
        conn = await asyncpg.connect(_APP_DSN)
        try:
            return await conn.fetchval("SELECT current_user")
        finally:
            await conn.close()

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    asyncio.run(admin(f'CREATE DATABASE "{name}"'))
    process = None
    try:
        subprocess.run(
            [sys.executable, "migration_runner.py", "--apply"],
            cwd=DECISION,
            env={
                **env,
                "DATABASE_URL": dsn(_ADMIN_DSN),
                "DECISION_SERVICE_ALLOW_SCHEMA_CHANGE": "true",
            },
            check=True,
            capture_output=True,
            timeout=180,
        )
        role = asyncio.run(app_role())
        asyncio.run(
            admin(
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role}"',
                dsn(_ADMIN_DSN),
            )
        )
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "main:app", "--port", str(port)]
            + ["--log-level", "warning"],
            cwd=DECISION,
            env={
                **env,
                "DATABASE_URL": dsn(_APP_DSN),
                "DECISION_SERVICE_SOR_ENABLED": "true",
                "DECISION_SERVICE_AUTH_TOKEN": TOKEN,
            },
        )
        url = f"http://127.0.0.1:{port}"
        for _ in range(150):
            assert process.poll() is None, "decision-service did not start"
            try:
                httpx.get(f"{url}/healthz", timeout=2, trust_env=False)
                break
            except httpx.HTTPError:
                time.sleep(0.2)
        yield url, dsn(_ADMIN_DSN)
    finally:
        if process is not None:
            process.terminate()
            process.wait(timeout=20)
        asyncio.run(admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


class _Broker:
    """In place of the MQTT broker, which these tests do not run: it accepts every publish."""

    def __init__(self, *_a, **_k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def publish(self, *_a, **_k):
        return None


_CTR = itertools.count(1_700_000_000_000_000)


class World(Live):
    """The tenant of the producer's live tests, driven through the real owners."""

    def __init__(self, monkeypatch, decision_service):
        super().__init__(monkeypatch)
        self.url, self.decision_dsn = decision_service

    async def __aenter__(self):
        await super().__aenter__()
        from api import main as platform_main

        # The jobs pool as deployed: BYPASSRLS, and it only names tenants for the sweep.
        self.jobs_role = f"aswire_jobs_{uuid.uuid4().hex[:10]}"
        await self.admin.execute(
            f'CREATE ROLE "{self.jobs_role}" NOLOGIN NOSUPERUSER BYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{self.jobs_role}";'
            f'GRANT SELECT ON fields TO "{self.jobs_role}"'
        )

        async def as_jobs(conn):
            await conn.execute(f'SET ROLE "{self.jobs_role}"')

        self.jobs_pool = await asyncpg.create_pool(
            _ADMIN_DSN, min_size=1, max_size=3, setup=as_jobs
        )
        self.mp.setattr(platform_main, "_JOBS_POOL", self.jobs_pool)
        for key, value in {
            "DECISION_SERVICE_URL": self.url,
            "DECISION_SERVICE_TOKEN": TOKEN,
            "AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED": "true",
            "ACTUATOR_MODE": "real",
            "CMD_HMAC_MASTER_KEY": MASTER,
            "MQTT_BROKER_URL": "mqtt://127.0.0.1:1",
        }.items():
            self.mp.setenv(key, value)
        self.mp.delenv("REDIS_URL", raising=False)
        await self.admin.execute(  # the dispatch gate refuses a valve that was not seen lately
            "UPDATE iot_devices SET status = 'online', last_seen_at = now()"
            " WHERE type = 'actuator' AND device_id = ANY($1::text[])",
            [self.actuator, self.other_actuator],
        )
        self.actuator_mod = self._load_actuator()
        self.http = httpx.AsyncClient(
            base_url=self.url, headers={"Authorization": f"Bearer {TOKEN}"}, trust_env=False
        )
        return self

    async def __aexit__(self, *exc):
        try:
            await self.http.aclose()
            await self.jobs_pool.close()
            await self.admin.execute(
                f'DROP OWNED BY "{self.jobs_role}"; DROP ROLE "{self.jobs_role}"'
            )
        finally:
            await super().__aexit__(*exc)

    def _load_actuator(self):
        self.mp.syspath_prepend(str(ACTUATOR))
        spec = importlib.util.spec_from_file_location(
            f"actuator_runtime_{uuid.uuid4().hex[:8]}", ACTUATOR / "actuator_runtime.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.mp.setattr(mod, "_pool", self.app_pool)
        self.mp.setattr(mod, "MQTTClient", _Broker)
        return mod

    # ── decision → authorization → execution request (decision-service's own API) ──
    async def _post(self, path: str, body: dict, tenant: str, **headers) -> dict:
        response = await self.http.post(path, json=body, headers={"X-Tenant-Id": tenant, **headers})
        assert response.status_code == 200, (path, response.status_code, response.text)
        return response.json()

    async def request(
        self,
        verb: str = "open",
        *,
        mm: float = 5.0,
        start: dt.datetime | None = None,
        end: dt.datetime | None = None,
        device: str | None = None,
        tenant: str | None = None,
        season: str | None = "season",
        duration: int = 1800,
    ) -> dict:
        """One approved decision, its plan, authorization and queued equipment command."""
        tenant = tenant or self.tenant
        own = tenant == self.tenant
        field = self.field_id if own else self.other_field
        device = device or (self.actuator if own else self.other_actuator)
        now = dt.datetime.now(UTC)
        tag = uuid.uuid4().hex
        value = {"candidate_lineage_id": tag, "action": "irrigation", "requested_mm": mm}
        if season:
            value["season_id"] = self.season_id
        decision = await self._post(
            "/v1/decisions/record",
            {
                "field_id": field,
                "decision_type": "irrigation",
                "stage": "candidate",
                "decision_value": value,
                "created_by": "bridge",
            },
            tenant,
        )
        decision_id = decision["decision_id"]
        digest = await self._decision_digest(tenant, decision_id)
        review = await self._post(
            f"/v1/decisions/{decision_id}/review",
            {
                "action": "approve",
                "reason": "ok",
                "candidate_lineage_id": tag,
                "decision_value_digest": digest,
                "idempotency_key": f"r-{tag}",
                "policy_version": "p1",
            },
            tenant,
            **{"X-Reviewed-By": "reviewer"},
        )
        plan = await self._post(
            f"/v1/decisions/{decision_id}/execution-plan",
            {
                "review_id": review["review_id"],
                "candidate_lineage_id": tag,
                "operation_type": "irrigation",
                "planned_start": (start or now).isoformat(),
                "planned_end": (end or now + 60 * MIN).isoformat(),
                "target_zone_ids": [field],
                "required_resources": [{"type": "irrigation_device", "target_id": device}],
                "constraints": {"max_irrigation_mm": mm},
                "idempotency_key": f"p-{tag}",
            },
            tenant,
            **{"X-Created-By": "planner"},
        )
        plan_id = plan["execution_plan_id"]
        authorization = await self._post(
            f"/v1/execution-plans/{plan_id}/authorize-dispatch",
            {
                "decision_id": decision_id,
                "review_id": review["review_id"],
                "candidate_lineage_id": tag,
                "policy_version": "p1",
                "weather_snapshot_id": "w1",
                "resource_snapshot_id": "r1",
                "idempotency_key": f"a-{tag}",
            },
            tenant,
            **{"X-Authorized-By": "authorizer"},
        )
        authorization_id = authorization["dispatch_authorization_id"]
        payload = {"execution_plan_id": plan_id}
        if verb == "open":
            payload["duration_sec"] = duration
        execution = await self._post(
            f"/v1/dispatch-authorizations/{authorization_id}/execute",
            {
                "dispatch_authorization_id": authorization_id,
                "execution_plan_id": plan_id,
                "decision_id": decision_id,
                "target_type": "equipment",
                "target_id": device,
                "operation_type": "irrigation",
                "command_payload": {
                    "device_id": device,
                    "command": verb,
                    "field_id": field,
                    "payload": payload,
                },
                "idempotency_key": f"x-{tag}",
            },
            tenant,
            **{"X-Requested-By": "requester"},
        )
        return {
            "tenant": tenant,
            "device": device,
            "decision_id": decision_id,
            "plan_id": plan_id,
            "authorization_id": authorization_id,
            "command_id": execution["execution_request_id"],
        }

    async def _decision_digest(self, tenant: str, decision_id: str) -> str:
        response = await self.http.get(
            "/v1/decisions/review-queue", headers={"X-Tenant-Id": tenant}, params={"limit": 100}
        )
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        return next(i["decision_value_digest"] for i in items if i["decision_id"] == decision_id)

    # ── request → command → device ack (actuator-service's own code) ──
    async def dispatch(self, tenant: str | None = None) -> int:
        mod = self.actuator_mod
        async with httpx.AsyncClient(trust_env=False) as client:
            return await mod.run_dispatch_consumer_once(
                client, tenant or self.tenant, allowlist={"LOW", "MEDIUM"}
            )

    async def device_ack(self, req: dict, at: dt.datetime | None = None):
        """The device's signed ack, then the command moved to when the valve is meant to act."""
        cs = self.actuator_mod.cs
        key = cs.derive_device_key(MASTER, req["tenant"], req["device"])
        ctr = next(_CTR)
        body = {
            "v": cs.PROTOCOL_VERSION,
            "id": req["command_id"],
            "tenant": req["tenant"],
            "device": req["device"],
            "result": "applied",
            "ctr": ctr,
            "status": "ON",
            "sig": cs.sign_ack(
                key, req["tenant"], req["device"], req["command_id"], "applied", ctr
            ),
        }
        decided = await self.actuator_mod.handle_device_ack(
            f"sahool/{req['tenant']}/actuator/{req['device']}/ack", json.dumps(body).encode()
        )
        assert decided is not None and decided.accepted, decided
        if at is not None:
            await self.move(req, at)

    async def move(self, req: dict, at: dt.datetime):
        moved = await self.admin.execute(
            "UPDATE device_commands_log SET queued_at = $2::timestamptz - interval '2 seconds',"
            " published_at = $2::timestamptz - interval '1 second',"
            " device_acked_at = CASE WHEN delivery_state = 'device_acked' THEN $2::timestamptz END,"
            " sent_at = $2::timestamptz - interval '1 second' WHERE command_id = $1",
            req["command_id"],
            at,
        )
        assert moved == "UPDATE 1", (moved, req)

    async def act(self, verb: str, at: dt.datetime, **kw) -> dict:
        """Decision to device ack for one command, at ``at``."""
        kw.setdefault("start", at)
        req = await self.request(verb, **kw)
        assert await self.dispatch(req["tenant"]) == 1
        await self.device_ack(req, at)
        return req

    async def irrigate(self, opened: dt.datetime, minutes: float = 20, **kw):
        open_req = await self.act("open", opened, **kw)
        close_kw = {k: v for k, v in kw.items() if k in ("tenant", "device")}
        return open_req, await self.act("close", opened + minutes * MIN, **close_kw)

    async def metered(self, first: dt.datetime, last: dt.datetime, m3: float):
        await self.reading("water_meter_total", 1000.0, "m3", first)
        await self.reading("water_meter_total", 1000.0 + m3, "m3", last)

    # ── the platform's own scheduled job ──
    async def tick(self) -> dict:
        """Run the registered task once, as the scheduler's loop does."""
        from api import scheduler as sched

        fresh = sched.Scheduler()
        self.mp.setattr(sched, "scheduler", fresh)
        sched.register_default_tasks()
        task = fresh._tasks.get(self.rt.SETTLEMENT_TASK_NAME)
        assert task is not None, "the platform scheduler registers no settlement task"
        await task.fn()
        return self.last_run()

    def last_run(self) -> dict:
        from core.automation_ledger import LEDGER

        return next(
            (r for r in LEDGER.recent() if r["task_name"] == self.rt.SETTLEMENT_TASK_NAME), {}
        )

    async def sweep(self, now: dt.datetime | None = None, tenant: str | None = None) -> list[dict]:
        """The same pass for one tenant, with its per-run account."""
        return await self.rt.settle_tenant_dispatches(self._user(tenant), now=now)

    async def booked(self, req: dict) -> list[dict]:
        rows = await self.admin.fetch(
            "SELECT w.status, w.applied_volume_m3::float AS m3, w.ledger_date, w.created_at"
            "  FROM irrigation_water_ledger_reconciliations w"
            "  JOIN as_applied_irrigation_runs r ON r.id = w.run_id"
            " WHERE r.execution_plan_id = $1",
            req["plan_id"],
        )
        return [dict(r) for r in rows]

    async def rows(self, table: str, req: dict) -> int:
        return await self.admin.fetchval(
            f"SELECT count(*) FROM {table} t JOIN as_applied_irrigation_runs r ON r.id = t.run_id"
            " WHERE r.execution_plan_id = $1",
            req["plan_id"],
        )

    async def ledger_on(self, day: dt.date) -> float:
        value = await self.admin.fetchval(
            "SELECT irrigation_mm FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
            self.field_id,
            day,
        )
        return float(value or 0.0)


@pytest.fixture
async def world(monkeypatch, decision_service):
    async with World(monkeypatch, decision_service) as live:
        yield live


def _ago(minutes: float) -> dt.datetime:
    return dt.datetime.now(UTC) - minutes * MIN


def _today() -> dt.date:
    return dt.datetime.now(ZoneInfo(_TZ)).date()


def _one(items: list[dict], req: dict) -> dict:
    found = [i for i in items if i["command_id"] == req["command_id"]]
    assert len(found) == 1, items
    return found[0]


# ── the loop, closed ────────────────────────────────────────────────────────────────────────
async def test_an_authorized_irrigation_settles_itself_once(world):
    """Decision, approval, dispatch and valve acks; then only the scheduler's own tick."""
    opened = _local_noon(1)
    open_req, _ = await world.irrigate(opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 92.0)
    assert await world.ledger_mm(1) == 0.0

    run = await world.tick()

    booked = await world.booked(open_req)
    assert [(b["status"], b["m3"]) for b in booked] == [("reconciled", 92.0)], (booked, run)
    assert await world.ledger_mm(1) == pytest.approx(_gross_to_infiltrated(92.0))
    # The next advice reads a balance that holds this water: 32 mm of depletion less 3.68 mm.
    assert await world.next_decision_status() == "recorded"
    depletion = await world.admin.fetchval(
        "SELECT depletion_mm::float FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _today() - dt.timedelta(days=1),
    )
    assert depletion == pytest.approx(32.0 - _gross_to_infiltrated(92.0), abs=0.01)
    row = await world.admin.fetchrow(
        "SELECT field_id, season_id, decision_id, authorization_id, planned_volume_m3::float AS m3,"
        " actuator_device_id FROM as_applied_irrigation_runs WHERE execution_plan_id = $1",
        open_req["plan_id"],
    )
    assert dict(row) == {
        "field_id": world.field_id,
        "season_id": world.season_id,
        "decision_id": open_req["decision_id"],
        "authorization_id": open_req["authorization_id"],
        "m3": 100.0,  # 5 mm over 2 ha
        "actuator_device_id": world.actuator,
    }
    assert await world.rows("as_applied_irrigation_receipts", open_req) == 2

    # Repeated passes and a restarted process book and write nothing more.
    before = [
        await world.rows(t, open_req)
        for t in ("as_applied_irrigation_observations", "canonical_as_applied_irrigation_truths")
    ]
    await world.tick()
    await world.tick()
    assert len(await world.booked(open_req)) == 1
    assert await world.ledger_mm(1) == pytest.approx(_gross_to_infiltrated(92.0))
    assert before == [
        await world.rows(t, open_req)
        for t in ("as_applied_irrigation_observations", "canonical_as_applied_irrigation_truths")
    ]


async def test_the_task_is_not_registered_while_its_flag_is_off(world, monkeypatch):
    from api import scheduler as sched

    fresh = sched.Scheduler()
    monkeypatch.setattr(sched, "scheduler", fresh)
    monkeypatch.delenv("AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED")
    sched.register_default_tasks()
    assert world.rt.SETTLEMENT_TASK_NAME not in fresh._tasks


# ── late, missing and repeated evidence ─────────────────────────────────────────────────────
async def test_a_reading_after_the_first_pass_books_then(world):
    open_req, _ = await world.irrigate(_ago(60))
    item = _one(await world.sweep(), open_req)
    assert item["outcome"] == "unsettled" and item["reasons"], item
    assert await world.booked(open_req) == []
    # No reading is not zero water: the next decision is told that some was applied.
    assert await world.next_decision_status() == "volume_untracked"

    await world.metered(_ago(62), _ago(38), 77.0)
    assert _one(await world.sweep(), open_req)["outcome"] == "settled"
    assert [b["m3"] for b in await world.booked(open_req)] == [77.0]


async def test_the_meter_s_end_reading_is_waited_for_before_flow_is_used(world):
    opened, closed = _ago(24), _ago(4)
    open_req, _ = await world.irrigate(opened)
    for step in range(21):
        await world.reading("water_flow_rate", 30.0, "m3/h", opened + step * MIN)
    item = _one(await world.sweep(), open_req)
    assert (item["outcome"], item["reasons"]) == ("waiting", ["METER_BRACKET_STILL_OPEN"])
    assert await world.booked(open_req) == []
    assert await world.next_decision_status() == "volume_untracked"

    later = closed + 11 * MIN
    item = _one(await world.sweep(now=later), open_req)
    assert (item["outcome"], item["volume_quality"]) == ("settled", "derived_flow_time"), item
    assert item["applied_volume_m3"] == pytest.approx(10.0, rel=0.05)


async def test_a_reading_after_the_booking_is_reported_not_booked_again(world):
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    for step in range(21):
        await world.reading("water_flow_rate", 30.0, "m3/h", opened + step * MIN)
    first = _one(await world.sweep(), open_req)
    assert first["outcome"] == "settled", first
    applied = await world.ledger_on(_today())
    assert await world.sweep() == [], "a settled run is asked again without new evidence"

    await world.metered(_ago(62), _ago(38), 25.0)
    late = _one(await world.sweep(), open_req)
    assert late["outcome"] == "settled" and late["late_evidence"], late
    assert len(await world.booked(open_req)) == 1
    assert await world.ledger_on(_today()) == applied


async def test_a_missing_close_books_nothing_and_says_so(world):
    open_req = await world.act("open", _ago(40))
    await world.metered(_ago(42), _ago(2), 90.0)
    item = _one(await world.sweep(), open_req)
    assert (item["outcome"], item["reasons"]) == ("waiting", ["NO_DEVICE_CONFIRMED_CLOSE"])
    item = _one(await world.sweep(now=dt.datetime.now(UTC) + 60 * MIN), open_req)
    assert item["outcome"] == "unsettled" and item["reasons"][0] == "NO_DEVICE_CONFIRMED_CLOSE"
    assert await world.booked(open_req) == []
    assert await world.next_decision_status() == "volume_untracked"


async def test_a_close_acked_after_the_first_pass_completes_the_run(world):
    opened = _ago(40)
    open_req = await world.act("open", opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 81.0)
    assert _one(await world.sweep(), open_req)["outcome"] == "waiting"
    await world.act("close", opened + 20 * MIN)
    assert _one(await world.sweep(), open_req)["outcome"] == "settled"
    assert [b["m3"] for b in await world.booked(open_req)] == [81.0]


# ── what ends a run ─────────────────────────────────────────────────────────────────────────
async def test_another_opening_before_the_close_leaves_the_run_unsettled(world):
    opened = _ago(60)
    open_req = await world.act("open", opened)
    mod = world.actuator_mod
    manual = {"tenant": world.tenant, "device": world.actuator, "command_id": f"m-{uuid.uuid4()}"}
    assert await mod.record_command_queued(
        tenant_id=world.tenant,
        device_id=world.actuator,
        command="open",
        payload={},
        command_id=manual["command_id"],
    )
    await mod.log_command(
        None,
        world.actuator,
        "open",
        {},
        "sent",
        world.tenant,
        command_id=manual["command_id"],
        delivery_state="published",
    )
    await world.move(manual, opened + 5 * MIN)  # published, never acked: it may have opened
    await world.act("close", opened + 20 * MIN)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 88.0)
    item = _one(await world.sweep(now=dt.datetime.now(UTC) + 60 * MIN), open_req)
    assert item["outcome"] == "unsettled" and "ANOTHER_OPEN_BEFORE_CLOSE" in item["reasons"], item
    assert await world.booked(open_req) == []


@pytest.mark.parametrize(
    ("acked", "queued"),
    [(130, None), (5, -10), (-1, 0)],
    ids=["past_the_fail_safe", "sent_before_the_open", "acked_before_the_open"],
)
async def test_an_unrelated_close_does_not_end_the_run(world, acked, queued):
    opened = _ago(150)
    open_req = await world.act("open", opened)
    close = await world.act("close", opened + acked * MIN)
    if queued is not None:
        await world.admin.execute(
            "UPDATE device_commands_log SET queued_at = $2 WHERE command_id = $1",
            close["command_id"],
            opened + queued * MIN,
        )
    await world.metered(opened - 2 * MIN, opened + 7 * MIN, 88.0)
    item = _one(await world.sweep(), open_req)
    assert item["outcome"] == "unsettled", item
    assert item["reasons"][0] == "NO_DEVICE_CONFIRMED_CLOSE"


@pytest.mark.parametrize("metered", [True, False])
async def test_a_close_long_after_the_valve_s_own_timer_never_books_flow_times_time(world, metered):
    """The OPEN runs 10 minutes on the device; the CLOSE is acked 25 minutes after it."""
    opened = _ago(60)
    open_req = await world.act("open", opened, duration=600)
    await world.act("close", opened + 25 * MIN)
    for step in range(26):
        await world.reading("water_flow_rate", 30.0, "m3/h", opened + step * MIN)
    if metered:
        await world.metered(opened - 2 * MIN, opened + 27 * MIN, 5.0)
    item = _one(await world.sweep(), open_req)
    assert "CLOSE_AFTER_DEVICE_TIMER" in item["reasons"], item
    assert [b["m3"] for b in await world.booked(open_req)] == ([5.0] if metered else [])


async def test_a_caller_cannot_name_a_later_close_as_the_end(world):
    """The producer checks the end itself: only the first confirmed CLOSE after the OPEN is one."""
    opened = _local_noon(1)
    plan, other = world.plan(start=opened), world.plan(start=opened)
    open_id = await world.command(plan, "open", opened)
    first = await world.command(other, "close", opened + 20 * MIN)
    second = await world.command(other, "close", opened + 25 * MIN)
    out = await world.produce(plan, open_id, second)
    assert out["producer"]["close"]["reason"] == "COMMAND_NOT_BOUND_TO_PLAN", out
    out = await world.produce(plan, open_id, first)
    assert out["producer"]["close"]["confirmed"] is True, out


async def test_an_unconfirmed_earlier_close_excludes_flow(world):
    opened = _ago(60)
    open_req = await world.act("open", opened)
    lost = await world.request("close", start=opened)
    assert await world.dispatch() == 1  # published, its ack never came
    await world.move(lost, opened + 5 * MIN)
    await world.act("close", opened + 20 * MIN)
    for step in range(21):
        await world.reading("water_flow_rate", 30.0, "m3/h", opened + step * MIN)
    item = _one(await world.sweep(), open_req)
    assert item["outcome"] == "unsettled" and "EARLIER_CLOSE_UNCONFIRMED" in item["reasons"], item


async def test_two_runs_of_one_valve_are_booked_apart(world):
    first, _ = await world.irrigate(_ago(150))
    second, _ = await world.irrigate(_ago(70))
    await world.metered(_ago(152), _ago(128), 40.0)
    await world.reading("water_meter_total", 1040.0, "m3", _ago(72))
    await world.reading("water_meter_total", 1100.0, "m3", _ago(48))
    await world.tick()
    assert [b["m3"] for b in await world.booked(first)] == [40.0]
    assert [b["m3"] for b in await world.booked(second)] == [60.0]
    assert await world.ledger_on(_today()) == pytest.approx(_gross_to_infiltrated(100.0))


async def test_a_run_whose_close_never_came_does_not_block_a_later_run(world):
    """The deficit bridge plans two-hour windows; the valve closes itself after thirty minutes."""
    lost = await world.act("open", _ago(150), start=_ago(150), end=dt.datetime.now(UTC) + 60 * MIN)
    await world.sweep()
    later, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 50.0)
    items = await world.sweep()
    assert _one(items, lost)["outcome"] == "unsettled"
    assert _one(items, later)["outcome"] == "settled", items


# ── restart, workers, midnight ──────────────────────────────────────────────────────────────
async def test_a_crash_in_the_middle_leaves_nothing_and_the_next_pass_books_once(
    world, monkeypatch
):
    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 66.0)
    real = world.rt.reconcile_irrigation_run

    async def dies(*a, **k):
        await real(*a, **k)
        raise ConnectionResetError("the worker was killed before commit")

    monkeypatch.setattr(world.rt, "reconcile_irrigation_run", dies)
    item = _one(await world.sweep(), open_req)
    assert item["reasons"] == ["SETTLEMENT_ERROR:ConnectionResetError"]
    assert await world.ledger_on(_today()) == 0.0
    assert await world.booked(open_req) == []
    monkeypatch.setattr(world.rt, "reconcile_irrigation_run", real)
    await world.tick()
    assert [b["m3"] for b in await world.booked(open_req)] == [66.0]
    assert await world.ledger_on(_today()) == pytest.approx(_gross_to_infiltrated(66.0))


async def test_two_workers_at_once_book_once(world):
    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 66.0)
    # Without the scheduler's cluster lock on purpose: the writes themselves must hold.
    results = await asyncio.gather(*(world.sweep() for _ in range(4)))
    assert any(_one(r, open_req)["outcome"] == "settled" for r in results if r)
    assert len(await world.booked(open_req)) == 1
    assert await world.ledger_on(_today()) == pytest.approx(_gross_to_infiltrated(66.0))
    assert await world.rows("as_applied_irrigation_receipts", open_req) == 2


async def test_a_run_across_midnight_is_booked_once_on_one_day(world, monkeypatch):
    now = dt.datetime.now(UTC)
    midnight = (now - 40 * MIN).replace(minute=0, second=0, microsecond=0)
    offset = -midnight.hour if midnight.hour <= 12 else 24 - midnight.hour
    zone = f"Etc/GMT{-offset:+d}"
    assert midnight.astimezone(ZoneInfo(zone)).hour == 0
    monkeypatch.setenv("WATER_LEDGER_TIMEZONE", zone)
    open_req, _ = await world.irrigate(midnight - 10 * MIN)
    await world.metered(midnight - 12 * MIN, midnight + 12 * MIN, 60.0)
    await world.tick()
    booked = await world.booked(open_req)
    assert [b["m3"] for b in booked] == [60.0]
    day = booked[0]["ledger_date"]
    after = midnight.astimezone(ZoneInfo(zone)).date()
    assert day in (after, after - dt.timedelta(days=1))
    other = after if day != after else after - dt.timedelta(days=1)
    assert await world.ledger_on(day) == pytest.approx(_gross_to_infiltrated(60.0))
    assert await world.ledger_on(other) == 0.0


# ── what is and is not water ────────────────────────────────────────────────────────────────
async def test_an_overrun_is_booked_in_full_and_named(world, caplog):
    open_req, _ = await world.irrigate(_ago(60), mm=2.0)  # 40 m3 approved over 2 ha
    await world.metered(_ago(62), _ago(38), 70.0)
    with caplog.at_level("WARNING"):
        await world.tick()
    assert [b["m3"] for b in await world.booked(open_req)] == [70.0]
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and open_req["plan_id"] in r.getMessage()
    ]
    assert lines and "'overrun_m3': 30.0" in lines[0], lines


@pytest.mark.parametrize("since", ["expired", "withdrawn"])
async def test_a_valve_that_opened_is_booked_whatever_became_of_its_approval(world, since):
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 58.0)
    # The service refuses to dispatch an expired plan and offers no withdrawal after dispatch, so
    # its rows are moved here, past the append-only triggers, to what they would then say.
    conn = await asyncpg.connect(world.decision_dsn)
    try:
        async with conn.transaction():
            await conn.execute("SET LOCAL session_replication_role = replica")
            moved = await (
                conn.execute(
                    "UPDATE decision_execution_plans SET planned_end = $2"
                    " WHERE execution_plan_id = $1",
                    open_req["plan_id"],
                    opened + 30 * MIN,
                )
                if since == "expired"
                else conn.execute(
                    "UPDATE decision_record SET review_state = 'rejected' WHERE decision_id = $1",
                    open_req["decision_id"],
                )
            )
        assert moved == "UPDATE 1"
    finally:
        await conn.close()
    await world.tick()
    assert [b["m3"] for b in await world.booked(open_req)] == [58.0]


async def test_a_simulated_command_is_never_water(world, monkeypatch):
    monkeypatch.setattr(world.actuator_mod, "ACTUATOR_MODE", "simulation")
    req = await world.request("open", start=_ago(60))
    assert await world.dispatch() == 1
    assert (
        await world.admin.fetchval(
            "SELECT delivery_state FROM device_commands_log WHERE command_id=$1", req["command_id"]
        )
        == "simulated"
    )
    await world.metered(_ago(62), _ago(38), 90.0)
    assert await world.sweep() == []
    assert await world.ledger_on(_today()) == 0.0


async def test_water_the_field_could_not_book_is_booked_when_its_efficiency_is_known(world):
    await world.admin.execute(
        "UPDATE fields SET irrigation_efficiency_pct = NULL WHERE field_id = $1", world.field_id
    )
    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 90.0)
    item = _one(await world.sweep(), open_req)
    assert item["outcome"] == "unsettled" and item["reasons"], item
    assert [b["status"] for b in await world.booked(open_req)] == ["persisted"]
    assert await world.ledger_on(_today()) == 0.0
    await world.admin.execute(
        "UPDATE fields SET irrigation_efficiency_pct = 80 WHERE field_id = $1", world.field_id
    )
    assert _one(await world.sweep(), open_req)["outcome"] == "settled"
    assert [b["status"] for b in await world.booked(open_req)] == ["reconciled"]
    assert await world.ledger_on(_today()) == pytest.approx(_gross_to_infiltrated(90.0))


# ── isolation and visibility ────────────────────────────────────────────────────────────────
async def test_each_tenant_is_settled_from_its_own_rows_only(world):
    open_req, _ = await world.irrigate(_ago(60))
    theirs, _ = await world.irrigate(_ago(60), tenant=world.other)
    await world.metered(_ago(62), _ago(38), 90.0)
    assert [i["command_id"] for i in await world.sweep(tenant=world.other)] == [
        theirs["command_id"]
    ]
    await world.tick()
    assert [b["m3"] for b in await world.booked(open_req)] == [90.0]
    assert await world.booked(theirs) == [], "another tenant's meter measured this run"
    owners = await world.admin.fetch(
        "SELECT execution_plan_id, tenant_id::text AS t FROM as_applied_irrigation_runs"
        " WHERE execution_plan_id = ANY($1::text[])",
        [open_req["plan_id"], theirs["plan_id"]],
    )
    assert {r["execution_plan_id"]: r["t"] for r in owners} == {
        open_req["plan_id"]: world.tenant,
        theirs["plan_id"]: world.other,
    }


async def test_a_failing_run_does_not_stop_the_next_and_is_visible(world, caplog):
    nowhere, _ = await world.irrigate(_ago(150), season=None)
    good, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 90.0)
    with caplog.at_level("WARNING"):
        run = await world.tick()
    assert [b["m3"] for b in await world.booked(good)] == [90.0]
    assert await world.booked(nowhere) == []
    assert any(
        nowhere["plan_id"] in r.getMessage() and "DECISION_SEASON_UNKNOWN" in r.getMessage()
        for r in caplog.records
    )
    assert any(e["error"] == "DECISION_SEASON_UNKNOWN" for e in run["errors"]), run


async def test_a_command_that_names_no_plan_is_reported(world):
    mod = world.actuator_mod
    req = {"tenant": world.tenant, "device": world.actuator, "command_id": f"np-{uuid.uuid4()}"}
    args = {"tenant_id": world.tenant, "command_id": req["command_id"]}
    await mod.record_command_queued(
        device_id=world.actuator,
        command="open",
        payload={},
        triggered_by="decision_dispatch",
        **args,
    )
    await mod.log_command(
        None,
        world.actuator,
        "open",
        {},
        "sent",
        delivery_state="published",
        triggered_by="decision_dispatch",
        **args,
    )
    await world.device_ack(req, _ago(30))
    assert _one(await world.sweep(), req)["reasons"] == ["COMMAND_NAMES_NO_PLAN"]


async def test_a_command_naming_another_plan_is_refused(world):
    """The recorded plan id is checked against that plan's own request, target and field."""
    open_req, _ = await world.irrigate(_ago(60))
    never_sent = await world.request("open", start=_ago(60))
    await world.admin.execute(
        "UPDATE device_commands_log SET payload = payload || jsonb_build_object("
        "'execution_plan_id', $2::text) WHERE command_id = $1",
        open_req["command_id"],
        never_sent["plan_id"],
    )
    await world.metered(_ago(62), _ago(38), 90.0)
    item = _one(await world.sweep(), open_req)
    assert item["reasons"] == ["COMMAND_IS_NOT_THE_PLANS_DISPATCH"], item
    assert await world.ledger_on(_today()) == 0.0


async def test_a_second_command_naming_a_settled_plan_adds_nothing(world):
    first, _ = await world.irrigate(_ago(150))
    await world.metered(_ago(152), _ago(128), 40.0)
    await world.sweep()
    second, _ = await world.irrigate(_ago(60))
    await world.admin.execute(
        "UPDATE device_commands_log SET payload = payload || jsonb_build_object("
        "'execution_plan_id', $2::text) WHERE command_id = $1",
        second["command_id"],
        first["plan_id"],
    )
    await world.metered(_ago(62), _ago(38), 90.0)
    item = _one(await world.sweep(), second)
    assert item["reasons"] == ["PLAN_ALREADY_RAN_WITH_ANOTHER_COMMAND"], item
    assert [b["m3"] for b in await world.booked(first)] == [40.0]
    assert await world.rows("as_applied_irrigation_receipts", first) == 2


async def test_decision_service_down_is_reported_and_the_next_pass_settles(world, monkeypatch):
    first, _ = await world.irrigate(_ago(150))
    second, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 90.0)
    monkeypatch.setenv("DECISION_SERVICE_URL", "http://127.0.0.1:9")
    items = await world.sweep()
    assert {_one(items, r)["reasons"][0] for r in (first, second)} == {"PLAN_STATE_UNAVAILABLE:502"}
    monkeypatch.setenv("DECISION_SERVICE_URL", world.url)
    assert _one(await world.sweep(), second)["outcome"] == "settled"


async def test_a_registered_run_settles_without_decision_service(world, monkeypatch):
    """The run's own row is its plan: a later outage or a changed area does not strand it."""
    open_req, _ = await world.irrigate(_ago(60))
    await world.sweep()
    await world.admin.execute(
        "UPDATE fields SET area_ha = area_ha + 1 WHERE field_id = $1", world.field_id
    )
    await world.metered(_ago(62), _ago(38), 90.0)
    monkeypatch.setenv("DECISION_SERVICE_URL", "http://127.0.0.1:9")
    assert _one(await world.sweep(), open_req)["outcome"] == "settled"


async def test_missing_capability_and_commissioning_evidence_is_named(world):
    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 90.0)
    item = _one(await world.sweep(), open_req)
    assert item["evidence_not_on_record"] == ["CAPABILITY_GRAPH", "COMMISSIONING_CERTIFICATE"]
