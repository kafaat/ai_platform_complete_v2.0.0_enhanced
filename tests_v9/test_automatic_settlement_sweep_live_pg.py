"""The scheduled settlement of dispatched irrigation (ADR-0049) on live PostgreSQL.

The chain is written by its owners' own code: a real decision-service process (its own migrated
database) records the candidate, review, plan, authorization and execution request; the actuator's
``run_dispatch_consumer_once`` claims the request, records and publishes the command (only the MQTT
broker and upstream water verdict are supplied by the fixture); ``handle_device_ack`` accepts
the device's signed v2 ack. Then the platform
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
import secrets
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

from shared import automatic_irrigation_run as automatic_run  # noqa: E402

# Refuses to import (instead of skipping) under the certification switch without the two DSNs.
from tests_v9.test_automatic_as_applied_producer_live_pg import (  # noqa: E402
    _EFFICIENCY_PCT,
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
OUTCOME_TEST_KEY = secrets.token_urlsafe(48)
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

    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "IRRIGATION_OUTCOME_SIGNING_KEY": OUTCOME_TEST_KEY,
    }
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
                # A sealed run (ADR-0060) may start; an ordinary plan is executed as before.
                automatic_run.FLAG: "1",
                automatic_run.RUNNER_FLAG: "1",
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
            for table in (
                "farm_water_records",
                "farm_operation_ledger",
                "irrigation_runs",
                "irrigation_valves",
                "irrigation_manual_ledger_reconciliations",
                # Fixture teardown bypasses cascades. Remove this test tenant's
                # events first or the next pg_restore cannot validate either FK.
                "irrigation_manual_execution_events",
                "irrigation_manual_executions",
                "canonical_irrigation_capability_graphs",
            ):
                await self._planted(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", self.tenant)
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

        # The live aquifer suite exercises owner admission. This fixture follows settlement
        # after the owner has allowed the identified opening.
        async def water_allowed(*args, **kwargs):
            return None

        self.mp.setattr(mod, "_water_preopen_blocker", water_allowed)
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

    # ── rows of other owners ──
    async def second_valve(self) -> str:
        valve = f"{self.actuator}-b"
        await self.add_device(valve, "actuator", self.tenant, self.field_id)
        await self.admin.execute(
            "UPDATE iot_devices SET status = 'online', last_seen_at = now() WHERE device_id = $1",
            valve,
        )
        return valve

    async def raw_command(
        self,
        verb: str,
        sent: dt.datetime,
        state: str | None,
        acked: dt.datetime | None = None,
        device: str | None = None,
        *,
        status: str = "sent",
        triggered_by: str = "manual",
    ) -> str:
        """A command on the wire as actuator-service logs it; ``state`` None is untracked."""
        command_id = None if state is None else f"raw-{uuid.uuid4().hex}"
        log_id = await self.admin.fetchval(
            "INSERT INTO device_commands_log (tenant_id, device_id, command, status, triggered_by,"
            " command_id, delivery_state, sent_at, queued_at, published_at, ack_deadline)"
            " VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $10,"
            " $9::timestamptz + interval '2 minutes') RETURNING log_id",
            self.tenant,
            device or self.actuator,
            verb,
            status,
            triggered_by,
            command_id,
            state and ("queued" if state == "queued" else "published"),
            sent,
            state and sent,
            sent if state and state != "queued" else None,
        )
        if state in ("device_acked", "expired"):
            await self.admin.execute(
                "UPDATE device_commands_log SET delivery_state = $2::text, device_acked_at = $3,"
                " expired_at = CASE WHEN $2::text = 'expired' THEN now() END WHERE log_id = $1",
                log_id,
                state,
                acked,
            )
        return command_id

    async def _planted(self, sql: str, *args):
        """A row whose owner's assets are not built here: inserted past the foreign keys."""
        async with self.admin.transaction():
            await self.admin.execute("SET LOCAL session_replication_role = replica")
            await self.admin.execute(sql, *args)

    async def capability(self, flow_lps: float, created: dt.datetime | None = None) -> str:
        digest = uuid.uuid4().hex * 2
        await self._planted(
            "INSERT INTO canonical_irrigation_capability_graphs (capability_id, tenant_id,"
            " project_id, field_id, season_id, well_id, pump_id, machine_id, controller_id,"
            " energy_system_id, status, maximum_flow_lps, maximum_daily_depth_mm,"
            " maximum_safe_depth_mm_event, terminal_pressure_bar, capability_digest, payload,"
            " created_at) SELECT $1::text, $2::uuid, g, $3, $4, g, g, g, g, g, 'verified', $5, 10,"
            " 10, 2, $6, '{}', $7 FROM gen_random_uuid() g",
            f"cap-{digest[:12]}",
            self.tenant,
            self.field_id,
            self.season_id,
            flow_lps,
            digest,
            created or _ago(24 * 60),
        )
        return digest

    async def manual(
        self,
        started: dt.datetime,
        stopped: dt.datetime | None,
        state: str,
        booked_on: dt.date | None = None,
    ):
        """A manual execution as its confirm, verify and reconcile routes leave it."""
        execution_id, digest = str(uuid.uuid4()), uuid.uuid4().hex * 2
        await self._planted(
            "INSERT INTO irrigation_manual_executions (execution_id, tenant_id, field_id, season_id,"
            " system_id, recommendation_id, recommendation_digest, execution_mode, state,"
            " target_depth_mm, target_volume_m3, valid_from, valid_until, started_at, stopped_at,"
            " idempotency_key, created_by) VALUES ($1::uuid, $2::uuid, $3, $4, 's', 'r', $5,"
            " 'manual_measured', $6, 5, 100, $7,"
            " COALESCE($8, $7::timestamptz + interval '1 hour'),"
            " CASE WHEN $6 <> 'approved' THEN $7::timestamptz END, $8, gen_random_uuid()::text, 'person')",
            execution_id,
            self.tenant,
            self.field_id,
            self.season_id,
            digest,
            state,
            started,
            stopped,
        )
        if state == "reconciled":
            await self._planted(
                "INSERT INTO irrigation_manual_ledger_reconciliations (tenant_id, execution_id,"
                " field_id, season_id, ledger_date, applied_depth_mm, applied_volume_m3,"
                " as_applied_digest, verification_digest, ledger_event_digest, payload,"
                " reconciled_by) VALUES ($1::uuid, $2::uuid, $3, $4, $5, 5, 100, $6, $6, $6, '{}',"
                " 'person')",
                self.tenant,
                execution_id,
                self.field_id,
                self.season_id,
                booked_on or _today(),
                digest,
            )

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


# ── a run's end, when another CLOSE may have acted ──────────────────────────────────────────
async def _flow(world, opened: dt.datetime, minutes: int = 20):
    for step in range(minutes + 1):
        await world.reading("water_flow_rate", 30.0, "m3/h", opened + step * MIN)


_UNCERTAIN = {
    # state, sent and acked in minutes after the OPEN's ack
    "sent_before_confirmed_during": ("device_acked", -1, 4),
    "untracked": (None, 4, None),
    "untracked_sent_just_before": (None, -1, None),
    "queued": ("queued", 5, None),
    "expired": ("expired", 5, None),
    "published": ("published", 5, None),
    "published_just_before": ("published", -1, None),
    "published_near_the_end": ("published", 17, None),
}


@pytest.mark.parametrize("metered", [False, True], ids=["flow_only", "metered"])
@pytest.mark.parametrize("case", list(_UNCERTAIN))
async def test_another_close_that_may_have_acted_never_books_flow_times_time(world, case, metered):
    state, sent, acked = _UNCERTAIN[case]
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    await world.raw_command("close", opened + sent * MIN, state, acked and opened + acked * MIN)
    await _flow(world, opened)
    if metered:
        await world.metered(opened - 2 * MIN, opened + 22 * MIN, 4.0)
    item = _one(await world.sweep(), open_req)
    reason = (
        "ANOTHER_CLOSE_CONFIRMED_DURING_THE_RUN"
        if state == "device_acked"
        else "EARLIER_CLOSE_UNCONFIRMED"
    )
    assert reason in item["reasons"], item
    assert [b["m3"] for b in await world.booked(open_req)] == ([4.0] if metered else [])


@pytest.mark.parametrize(
    ("state", "sent", "acked", "status"),
    [
        (None, 4, None, "failed"),
        (None, 4, None, "blocked"),
        (None, 4, None, "close_asked_again"),
        ("device_acked", -2, -1, "published"),
        ("published", -60, None, "published"),
        ("published", 19.8, None, "published"),
    ],
    ids=[
        "never_sent",
        "refused",
        "asked_again",
        "acted_before",
        "long_before",
        "repeated_at_the_end",
    ],
)
async def test_a_close_that_cannot_have_shortened_the_run_keeps_flow(
    world, state, sent, acked, status
):
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    await world.raw_command(
        "close", opened + sent * MIN, state, acked and opened + acked * MIN, status=status
    )
    await _flow(world, opened)
    assert _one(await world.sweep(), open_req)["volume_quality"] == "derived_flow_time"


async def test_a_close_of_another_valve_does_not_end_the_run(world):
    valve = await world.second_valve()
    opened = _ago(100)
    open_req = await world.act("open", opened)
    await world.raw_command("close", opened + 5 * MIN, "device_acked", opened + 5 * MIN, valve)
    await world.metered(opened - 2 * MIN, opened + 7 * MIN, 9.0)
    item = _one(await world.sweep(), open_req)
    assert item["reasons"][0] == "NO_DEVICE_CONFIRMED_CLOSE", item


@pytest.mark.parametrize(("over_seconds", "booked"), [(20, True), (60, False)])
async def test_the_valve_s_timer_may_be_overshot_by_five_percent(world, over_seconds, booked):
    opened = _ago(60)
    open_req = await world.act("open", opened, duration=600)
    await world.act("close", opened + 10 * MIN + dt.timedelta(seconds=over_seconds))
    await _flow(world, opened, 11)
    item = _one(await world.sweep(), open_req)
    assert ("CLOSE_AFTER_DEVICE_TIMER" not in item["reasons"]) is booked, item
    assert bool(await world.booked(open_req)) is booked


# ── what the evidence cannot support ────────────────────────────────────────────────────────
@pytest.mark.parametrize(("m3", "held"), [(66.0, False), (72.0, True), (5000.0, True)])
async def test_more_water_than_the_hardware_delivers_is_held(world, caplog, m3, held):
    """50 L/s for 20 minutes is 60 m3; 15 % above that is still booked."""
    await world.capability(50.0)
    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), m3)
    with caplog.at_level("WARNING"):
        await world.tick()
    assert [b["m3"] for b in await world.booked(open_req)] == ([] if held else [m3])
    assert await world.rows("as_applied_irrigation_observations", open_req) == 2
    named = [r for r in caplog.records if "VOLUME_EXCEEDS_HARDWARE_FLOW_LIMIT" in r.getMessage()]
    assert bool(named) is held
    if held:
        assert await world.ledger_on(_today()) == 0.0
        assert await world.next_decision_status() == "volume_untracked"


@pytest.mark.parametrize("flow", [None, 0.0], ids=["no_graph", "blocked_graph"])
async def test_a_missing_hardware_limit_is_named_not_invented(world, flow):
    if flow is not None:
        await world.capability(flow)
    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 90.0)
    item = _one(await world.sweep(), open_req)
    assert (item["outcome"], item["reasons"]) == (
        "settled",
        ["HARDWARE_FLOW_LIMIT_NOT_ON_RECORD"],
    )


async def test_the_capability_is_the_one_on_record_at_authorization(world):
    digest = await world.capability(50.0, created=_ago(24 * 60))
    await world.capability(5000.0, created=_ago(-24 * 60))
    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 5000.0)
    item = _one(await world.sweep(), open_req)
    assert "VOLUME_EXCEEDS_HARDWARE_FLOW_LIMIT" in item["reasons"], item
    assert digest == await world.admin.fetchval(
        "SELECT irrigation_capability_digest FROM as_applied_irrigation_runs"
        " WHERE execution_plan_id = $1",
        open_req["plan_id"],
    )


async def test_a_meter_stuck_at_zero_while_flow_runs_is_no_proven_zero(world):
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    await _flow(world, opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 0.0)
    item = _one(await world.sweep(), open_req)
    assert item["outcome"] == "unsettled", item
    assert "METER_ZERO_WHILE_FLOW_MEASURED" in item["reasons"], item
    assert await world.booked(open_req) == []
    assert await world.next_decision_status() == "volume_untracked"


@pytest.mark.parametrize("shape", ["three_samples", "close_after_the_timer", "no_flow_at_all"])
async def test_a_stuck_meter_is_held_by_any_positive_flow_reading(world, shape):
    """Flow x time is unavailable in the first two; the flow readings still prove water ran."""
    late = shape == "close_after_the_timer"
    opened = _ago(60)
    open_req = await world.act("open", opened, duration=600 if late else 1800)
    await world.act("close", opened + 20 * MIN)
    for minute in range(21) if late else (3, 5, 12):
        value = 0.0 if shape == "no_flow_at_all" else 30.0
        await world.reading("water_flow_rate", value, "m3/h", opened + minute * MIN)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 0.0)
    item = _one(await world.sweep(), open_req)
    if shape == "no_flow_at_all":  # nothing contradicts the meter
        assert [b["m3"] for b in await world.booked(open_req)] == [0.0], item
        return
    assert "METER_ZERO_WHILE_FLOW_MEASURED" in item["reasons"], item
    assert ("CLOSE_AFTER_DEVICE_TIMER" in item["reasons"]) is late, item
    assert await world.booked(open_req) == []
    assert await world.next_decision_status() == "volume_untracked"


async def test_flow_excluded_once_is_excluded_from_every_later_reconcile(world):
    """The readings are stored now, so a reconcile outside the sweep must not multiply them."""
    from api.platform_runtime import tenant_connection

    opened = _ago(60)
    open_req = await world.act("open", opened, duration=600)
    await world.act("close", opened + 25 * MIN)
    await _flow(world, opened, 25)
    await world.sweep()
    assert await world.rows("as_applied_irrigation_observations", open_req) == 26
    run_id = await world.admin.fetchval(
        "SELECT id::text FROM as_applied_irrigation_runs WHERE execution_plan_id = $1",
        open_req["plan_id"],
    )
    async with tenant_connection(world._user()) as conn:
        out = await world.rt.reconcile_irrigation_run_for_user(conn, run_id=run_id)
    assert out["status"] == "blocked", out
    assert await world.booked(open_req) == []


@pytest.mark.parametrize(("m3", "held"), [(12.0, False), (14.5, True)])
async def test_a_late_open_ack_does_not_hold_a_short_run_at_full_flow(world, m3, held):
    """50 L/s for the 4 minutes since the OPEN was published is 12 m3; its ack left 3 confirmed.

    The ten hours it waited in the queue before that delivered nothing.
    """
    await world.capability(50.0)
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened, 3)
    await world.admin.execute(
        "UPDATE device_commands_log SET published_at = $2, queued_at = $3, sent_at = $3"
        " WHERE command_id = $1",
        open_req["command_id"],
        opened - 1 * MIN,
        opened - 600 * MIN,
    )
    await world.metered(opened - 2 * MIN, opened + 5 * MIN, m3)
    item = _one(await world.sweep(), open_req)
    assert ("VOLUME_EXCEEDS_HARDWARE_FLOW_LIMIT" in item["reasons"]) is held, item
    assert [b["m3"] for b in await world.booked(open_req)] == ([] if held else [m3])


@pytest.mark.parametrize("hours", [50, 80, 8 * 24])
async def test_a_held_run_never_turns_into_recorded_water(world, hours):
    """Its water is missing from every balance computed since, whatever its age."""
    await world.admin.execute(  # the field's ledger began long before the run
        "UPDATE water_ledger SET ledger_date = ledger_date - 30"
        " WHERE field_id = $1 AND decision LIKE '%bootstrap%'",
        world.field_id,
    )
    estimated = "auto:missing_days_consumption_estimated"  # over the days between, dry by then
    await _set_day(world, _days_ago(2), depletion_mm=120.0, decision=estimated)
    await _set_day(world, _days_ago(1), depletion_mm=120.0)
    assert await world.next_decision_status() == "recorded"
    await world.capability(50.0, created=_ago(30 * 24 * 60))
    opened = _ago(hours * 60)
    open_req, _ = await world.irrigate(opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 5000.0)
    item = _one(await world.sweep(now=opened + 60 * MIN), open_req)
    assert "VOLUME_EXCEEDS_HARDWARE_FLOW_LIMIT" in item["reasons"], item
    assert await world.next_decision_status() == "volume_untracked"
    await world.sweep()
    assert await world.next_decision_status() == "volume_untracked"
    # What ends it is a balance that no longer rests on the missing water.
    await world.admin.execute(
        "UPDATE water_ledger SET depletion_mm = 0, irrigation_mm = 130"
        " WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _today() - dt.timedelta(days=1),
    )
    assert await world.next_decision_status() == "recorded"


# ── dispatched water that no balance holds ──────────────────────────────────────────────────
async def _blocking(world) -> list[str]:
    from api.platform_runtime import tenant_connection

    async with tenant_connection(world._user()) as conn:
        return (await world.wla.provisional_automatic_runs(conn, world.field_id))["blocking"]


async def _worker_day(
    world,
    day: dt.date,
    depletion: float | None = None,
    decision: str = "auto:daily_balance",
    *,
    irrigation: float = 0.0,
    taw: float | None = 120.0,
):
    """The worker's row: 6 mm of ETc on the day before, unless ``depletion`` says otherwise."""
    if depletion is None:
        before = await world.admin.fetchval(
            "SELECT depletion_mm FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            world.field_id,
            day - dt.timedelta(days=1),
        )
        depletion = max((before or 0.0) + 6.0 - irrigation, 0.0)
    await world.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, decision,"
        " created_by, etc_mm, rain_mm, rain_source, irrigation_mm, taw_mm, raw_mm)"
        " VALUES ($1::uuid, $2, $3, $4, $5, 'water-balance-auto', $8, 0, 'station_observed', $6,"
        " $7, 60)"
        " ON CONFLICT (field_id, ledger_date) DO UPDATE SET depletion_mm = EXCLUDED.depletion_mm,"
        " decision = EXCLUDED.decision, irrigation_mm = EXCLUDED.irrigation_mm,"
        " etc_mm = EXCLUDED.etc_mm,"
        " updated_at = clock_timestamp()",
        world.tenant,
        world.field_id,
        day,
        depletion,
        decision,
        irrigation,
        taw,
        # A bootstrap starts from zero, so its own inputs give its figure.
        depletion + irrigation if "bootstrap" in decision else 6.0,
    )


async def _worker_chain(world, days: int, today_mm: float):
    """The worker's days up to today, the first ``days`` ago, ending at ``today_mm``."""
    await world.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", world.field_id)
    for ago in range(days, -1, -1):
        note = "auto:bootstrap_assumed_field_capacity" if ago == days else "auto:daily_balance"
        await _worker_day(world, _days_ago(ago), today_mm - 6.0 * ago, note)


def _days_ago(days: int) -> dt.date:
    return _today() - dt.timedelta(days=days)


async def _balances(world) -> dict[int, float]:
    rows = await world.admin.fetch(
        "SELECT ledger_date, depletion_mm FROM water_ledger WHERE field_id = $1", world.field_id
    )
    return {(_today() - r["ledger_date"]).days: r["depletion_mm"] for r in rows}


async def _person_posts(world, day: dt.date, **body):
    """A person's entry, through the platform's own route, on a day the worker computed."""
    from api.routers import water_ledger as route

    return await route.upsert_water_ledger(
        req=route.WaterLedgerUpsertRequest(ledger_date=day.isoformat(), **body),
        field_id=world.field_id,
        user=world._user(),
    )


async def _entered_at(world, day: dt.date, when: dt.datetime):
    await world.admin.execute(
        "UPDATE water_ledger SET created_at = $3 WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        day,
        when,
    )
    # The times of reports were kept by then: in an older row created_at is not that time.
    await world.admin.execute(
        "UPDATE settings SET created_at = $2::timestamptz - interval '30 days'"
        " WHERE tenant_id = $1::uuid AND key = 'water_report_times_since' AND created_at > $2",
        world.tenant,
        when,
    )


# (days after the run's own day, what is written there, does it release the run)
_ANCHORS = {
    "person_next_day": (1, {"depletion_mm": 14.0}, True),
    "person_same_day_after_the_water": (0, {"depletion_mm": 14.0}, True),
    "person_same_day_before_it_ended": (0, {"depletion_mm": 14.0}, False),
    "person_without_a_depletion": (1, {"soil_moisture_pct": 30.0}, False),
    "person_without_a_depletion_on_a_new_day": (2, {"soil_moisture_pct": 30.0}, False),
    "worker_next_day": (1, "auto:daily_balance", False),
    "worker_bootstrap_next_day": (1, "auto:bootstrap_assumed_field_capacity", True),
    "worker_bootstrap_same_day": (0, "auto:bootstrap_assumed_field_capacity", False),
    "zero_next_day": (1, 60.0, True),
    "zero_same_day": (0, 60.0, False),
}


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "not_registered"])
@pytest.mark.parametrize("anchor", list(_ANCHORS))
async def test_only_a_later_balance_of_its_own_releases_unbooked_water(world, anchor, registered):
    after, what, released = _ANCHORS[anchor]
    ran_on = _today() - dt.timedelta(days=2)
    open_req, _ = await world.irrigate(_local_noon(2))
    if registered:
        await world.sweep()
        assert await world.rows("as_applied_irrigation_receipts", open_req) == 2
    assert await _blocking(world) == [open_req["plan_id"]]
    day = ran_on + dt.timedelta(days=after)
    if isinstance(what, dict):
        await _entered_at(world, day, _local_noon(2) - 600 * MIN)  # the worker's own first pass
        await _person_posts(world, day, **what)
    elif isinstance(what, str):
        await _worker_day(world, day, decision=what)
    else:
        await _worker_day(world, day, irrigation=what)
    if anchor == "person_same_day_before_it_ended":
        await _entered_at(world, day, _local_noon(2) + 10 * MIN)
    if after == 0:
        await _worker_day(world, ran_on + dt.timedelta(days=1))  # recomputed since
    assert (await _blocking(world) == []) is released
    if after < 2:
        await _worker_day(world, _today())  # the worker's next day rests on that balance
    assert await world.next_decision_status() == ("recorded" if released else "volume_untracked")


@pytest.mark.parametrize("corrected", [0.0, 14.0])
async def test_a_persons_correction_reaches_today_or_releases_nothing(world, corrected):
    """An unbooked run 5 days ago, the worker's rows up to today at 60 mm, a correction since."""
    await _worker_chain(world, 8, 60.0)
    await world.irrigate(_local_noon(5))
    assert await world.next_decision_status() == "volume_untracked"
    out = await _person_posts(world, _days_ago(4), depletion_mm=corrected)
    after = await _balances(world)
    assert [after[n] for n in (5, 4, 3, 0)] == [30.0, corrected, corrected + 6, corrected + 24]
    assert await world.next_decision_status() == "recorded"
    assert out["ledger_recomputed_dates"] == [_days_ago(n).isoformat() for n in (3, 2, 1, 0)]
    assert "ledger_chain_stale_from" not in out


@pytest.mark.parametrize("corrected", [0.0, 14.0])
async def test_a_correction_that_cannot_reach_today_keeps_holding(world, corrected):
    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "UPDATE water_ledger SET taw_mm = NULL WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(1),
    )
    open_req, _ = await world.irrigate(_local_noon(5))
    out = await _person_posts(world, _days_ago(4), depletion_mm=corrected)
    assert (await _balances(world))[0] == 60.0
    assert await _blocking(world) == [open_req["plan_id"]]
    await _worker_day(world, _today(), depletion=61.0)
    await world.admin.execute(  # and a zero further on rests on the same unreached balance
        "UPDATE water_ledger SET depletion_mm = 0, irrigation_mm = 80, decision ="
        " 'auto:daily_balance' WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _today(),
    )
    assert await _blocking(world) == [open_req["plan_id"]]
    assert out["ledger_chain_stale_from"] == _days_ago(1).isoformat()
    assert "أدخِل استنزاف اليوم" in out["note_ar"]
    await _person_posts(world, _today(), depletion_mm=20.0)
    assert await _blocking(world) == []


async def test_a_later_write_to_todays_row_does_not_release_a_correction(world):
    await _worker_chain(world, 8, 60.0)
    open_req, _ = await world.irrigate(_local_noon(5))
    await _person_posts(world, _days_ago(4), depletion_mm=14.0)
    await _worker_day(world, _today(), depletion=60.0)  # a pass that had read yesterday before it
    assert await world.next_decision_status() == "volume_untracked"
    await _person_posts(world, _today(), irrigation_mm=3.0)
    behind = f"ledger_day_not_recomputed:{_today()}"
    assert await _blocking(world) == [behind, open_req["plan_id"]], "a report moved updated_at only"
    await _worker_day(world, _today(), irrigation=3.0)
    assert await world.next_decision_status() == "recorded"


async def test_a_zero_computed_from_another_start_is_no_anchor(world):
    await _worker_chain(world, 8, 60.0)
    open_req, _ = await world.irrigate(_local_noon(5))
    await _person_posts(world, _days_ago(1), depletion_mm=50.0)
    await _worker_day(world, _today(), depletion=0.0)  # 6 mm above the balance it had read
    behind = f"ledger_day_not_recomputed:{_today()}"
    assert await _blocking(world) == [behind, open_req["plan_id"]]


async def test_an_unknown_start_ends_at_a_persons_balance(world):
    """A zero that rests on it is exact again: it releases water of the day of that entry."""
    await _worker_chain(world, 8, 60.0)
    await _worker_day(world, _days_ago(3), 42.0, "auto:depletion_direction_unknown")
    await _person_posts(world, _days_ago(1), depletion_mm=20.0)
    await _entered_at(world, _days_ago(1), _local_noon(1) - 60 * MIN)
    open_req, _ = await world.irrigate(_local_noon(1))
    assert await _blocking(world) == [open_req["plan_id"]]
    await _worker_day(world, _today(), irrigation=60.0)
    assert await _blocking(world) == []


async def test_a_correction_stops_at_the_next_persons_day(world):
    await _worker_chain(world, 8, 60.0)
    await _person_posts(world, _days_ago(2), depletion_mm=9.0)
    out = await _person_posts(world, _days_ago(4), depletion_mm=14.0)
    after = await _balances(world)
    assert [after[n] for n in (4, 3, 2, 1, 0)] == [14.0, 20.0, 9.0, 15.0, 21.0]
    assert out["ledger_recomputed_dates"] == [_days_ago(3).isoformat()]
    assert "ledger_chain_stale_from" not in out, "nothing after it rests on the correction"


async def test_an_implausible_efficiency_books_nothing_until_it_is_corrected(world):
    """64 mm pumped would enter the balance as 0.64 mm; the floor itself books."""
    from api.platform_runtime import tenant_connection

    set_efficiency = "UPDATE fields SET irrigation_efficiency_pct = $2 WHERE field_id = $1"
    await world.admin.execute(set_efficiency, world.field_id, 1)
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 90.0)
    item = _one(await world.sweep(), open_req)
    assert [b["status"] for b in await world.booked(open_req)] == ["persisted"], item
    assert "application_efficiency_implausible" in str(item["reasons"]), item
    assert await _blocking(world) == [open_req["plan_id"]]
    async with tenant_connection(world._user()) as conn:
        booking = await world.rt.book_verified_irrigation(
            conn,
            field_id=world.field_id,
            observed_at=opened,
            gross_depth_mm=64.0,
            reporter="manual:x",
        )
    detail = world.rt.unbooked_manual_refusal(booking, gross_depth_mm=64.0)
    assert (detail["retryable"], detail["application_efficiency"]) == (True, 0.01), detail
    assert booking["infiltrated_depth_mm"] is None

    await world.admin.execute(set_efficiency, world.field_id, 20)
    await world.sweep()
    assert [b["status"] for b in await world.booked(open_req)] == ["reconciled"]
    assert await world.ledger_on(_today()) == pytest.approx(
        _gross_to_infiltrated(90.0) * 20 / _EFFICIENCY_PCT
    )


# ── water that arrives on a day whose balance a person had already stated ────────────────────
async def _run_row(
    world,
    started: dt.datetime,
    stopped: dt.datetime | None,
    *,
    volume: float | None = 20,
    status: str = "completed",
    valve: str | None = None,
    tenant: str | None = None,
):
    await world._planted(
        "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at, status,"
        " volume_mm, valve_id) VALUES ($1::uuid, $2, $3, $4, $5, $6, $7)",
        tenant or world.tenant,
        world.field_id,
        started,
        stopped,
        status,
        volume,
        valve,
    )


async def _set_day(world, day: dt.date, **columns):
    for column, value in columns.items():
        await world.admin.execute(
            f"UPDATE water_ledger SET {column} = $3 WHERE field_id = $1 AND ledger_date = $2",
            world.field_id,
            day,
            value,
        )


async def _bare_field(world):
    """A field just registered: no season, area or efficiency, and an empty ledger."""
    await world._planted("DELETE FROM seasons WHERE field_id = $1", world.field_id)
    await world._planted("DELETE FROM water_ledger WHERE field_id = $1", world.field_id)
    await world.admin.execute(
        "UPDATE fields SET area_ha = NULL, irrigation_efficiency_pct = NULL WHERE field_id = $1",
        world.field_id,
    )


async def _manual_reconcile(world):
    from api.routers import irrigation_engineering as route

    return await route.reconcile_manual_execution_to_water_ledger(
        str(uuid.uuid4()), user=world._user()
    )


async def _farm_record(
    world,
    day: dt.date,
    recorded: dt.datetime,
    *,
    status: str = "completed",
    completed: dt.datetime | None = None,
):
    """``recorded``: when the water was entered. ``completed``: when the operation last changed."""
    operation = uuid.uuid4().hex
    await world._planted(
        "INSERT INTO farm_operation_ledger (operation_id, tenant_id, field_id, operation_type,"
        " operation_date, created_at, updated_at, status)"
        " VALUES ($1, $2::uuid, $3, 'irrigation', $4, $5, $6, $7)",
        operation,
        world.tenant,
        world.field_id,
        day,
        recorded,
        completed or recorded,
        status,
    )
    await world._planted(
        "INSERT INTO farm_water_records (operation_id, tenant_id, field_id, record_date,"
        " water_volume_m3, created_at) VALUES ($1, $2::uuid, $3, $4, 200, $5)",
        operation,
        world.tenant,
        world.field_id,
        day,
        recorded,
    )


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("source", ["report", "manual", "run", "farm_record"])
async def test_water_on_a_persons_day_is_in_the_balance_or_holds_the_field(
    world, monkeypatch, source, when
):
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED", "false")
    await _worker_chain(world, 8, 60.0)
    day, noon = _days_ago(1), _local_noon(1)

    async def water():
        if source == "report":
            await _person_posts(world, day, irrigation_mm=20.0)
        elif source == "manual":
            await world.manual(noon - 30 * MIN, noon, "verified")
        elif source == "run":
            await _run_row(world, noon - 30 * MIN, noon)
        else:
            await _farm_record(world, day, noon)

    if when == "before":
        await water()
        await _person_posts(world, day, depletion_mm=14.0)
    else:
        await _person_posts(world, day, depletion_mm=14.0)
        await _entered_at(world, day, noon - 60 * MIN)
        await water()
    assert (await _balances(world))[1] == 14.0, "the person's figure is theirs"
    held = await _blocking(world)
    assert await world.next_decision_status() == ("recorded" if held == [] else "volume_untracked")
    if when == "before":
        assert held == []
        return
    name = {
        "report": "irrigation_reported_after_balance",
        "manual": "manual",
        "run": "irrigation_run",
        "farm_record": "farm_operation",
    }[source]
    assert [h.partition(":")[0] for h in held] == [name]
    await _worker_day(world, _today())  # the worker's next pass changes nothing
    assert await _blocking(world) == held
    await _person_posts(world, _today(), depletion_mm=0.0)
    assert await _blocking(world) == []


@pytest.mark.parametrize("state", ["started", "cancelled"])
async def test_a_balance_entered_during_a_manual_irrigation_does_not_free_the_field(world, state):
    """It has no recorded end yet: the rest of its water comes after the balance."""
    await _worker_chain(world, 8, 60.0)
    await world.manual(dt.datetime.now(UTC) - 30 * MIN, None, state)
    assert [h.partition(":")[0] for h in await _blocking(world)] == ["manual"]
    await _person_posts(world, _today(), depletion_mm=14.0)
    assert [h.partition(":")[0] for h in await _blocking(world)] == ["manual"]
    await world._planted(
        "UPDATE irrigation_manual_executions SET stopped_at = started_at + interval '20 minutes',"
        " state = CASE state WHEN 'started' THEN 'stopped' ELSE state END WHERE field_id = $1",
        world.field_id,
    )
    assert await _blocking(world) == []  # it had ended before that entry


@pytest.mark.parametrize(
    ("status", "minutes_ago", "holds"),
    [("completed", 5, True), ("completed", 90, False), ("planned", 5, False)],
)
async def test_a_farm_operation_counts_from_when_it_was_completed(
    world, status, minutes_ago, holds
):
    """Its water was entered before the balance. As part of an operation not yet done it is no
    water; once that is completed it is, and a balance entered before then may lack it."""
    await _worker_chain(world, 8, 60.0)
    now = dt.datetime.now(UTC)
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _entered_at(world, _days_ago(1), now - 60 * MIN)
    completed = now - minutes_ago * MIN
    await _farm_record(world, _days_ago(1), now - 120 * MIN, status=status, completed=completed)
    held = [h.partition(":")[0] for h in await _blocking(world)]
    assert held == (["farm_operation"] if holds else [])


async def test_a_run_of_unknown_end_on_a_persons_day_holds(world):
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _run_row(world, _local_noon(1), None)
    assert len(await _blocking(world)) == 1


async def test_a_run_that_its_days_balance_holds_does_not_hold_the_field(world):
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _entered_at(world, _days_ago(1), noon - 600 * MIN)
    await _run_row(world, noon - 30 * MIN, noon)  # the worker reads these itself, at its next pass
    assert [h.partition(":")[0] for h in await _blocking(world)] == ["irrigation_run"]
    await _worker_day(world, _days_ago(1), irrigation=20.0)
    await _worker_day(world, _today())
    assert await _blocking(world) == []
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _worker_day(world, _today(), depletion=60.0)  # not computed from that entry
    assert await _blocking(world) == [f"ledger_day_not_recomputed:{_today()}"]


async def test_the_same_report_sent_again_holds_nothing(world):
    await _person_posts(world, _days_ago(1), irrigation_mm=20.0)
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _person_posts(world, _days_ago(1), irrigation_mm=20.0)
    assert await _blocking(world) == []
    await _person_posts(world, _days_ago(1), irrigation_mm=25.0)
    assert len(await _blocking(world)) == 1


# ── a field the ledger knows little about: every reader answers, with the flag off ───────────
_WEATHER = {"t_min_c": 19.0, "t_max_c": 33.0, "rain_recent_mm": 0.0, "forecast_rain_mm": 0.0}
_LEDGERS = {
    "no_ledger": None,
    "water_only": {"irrigation_mm": 12.0},
    "a_person_without_a_balance": {"soil_moisture_pct": 30.0},
    "one_balance": {"depletion_mm": 20.0},
}


@pytest.mark.parametrize("ledger", list(_LEDGERS))
async def test_a_field_without_a_balance_gets_an_answer_from_every_reader(
    world, monkeypatch, ledger
):
    """No season, no efficiency, no area either. The first call is the one that raised."""
    from api.irrigation_models import FieldIrrigationRequest
    from api.routers import fields, irrigation_mpc, irrigation_recommendation, water_ledger
    from fastapi import HTTPException

    monkeypatch.setenv("AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED", "false")
    await _bare_field(world)
    posted = None
    if _LEDGERS[ledger] is not None:
        posted = await _person_posts(world, _today(), **_LEDGERS[ledger])
    user = world._user()
    out = await irrigation_recommendation.field_irrigation_recommendation(
        world.field_id, FieldIrrigationRequest(**_WEATHER), user=user
    )
    if ledger != "one_balance":
        assert out["status"] == "insufficient_data", out
    assert posted is None or posted["persisted"] is True
    assert await world.next_decision_status() in (None, "volume_untracked")
    listed = await water_ledger.list_water_ledger(world.field_id, None, None, user=user)
    assert listed["total"] == (ledger != "no_ledger")
    await water_ledger.field_water_efficiency(world.field_id, None, None, user=user)
    assert await world.sweep() == []
    day = await _person_posts(world, _days_ago(1), irrigation_mm=5.0)
    assert day["persisted"] is True
    assert (await _person_posts(world, _days_ago(1), depletion_mm=9.0))["persisted"] is True
    for read in (
        lambda: fields.field_canonical_state(world.field_id, user=user),
        lambda: irrigation_mpc.irrigation_mpc_recommendation(
            world.field_id, irrigation_mpc.RecommendationRequest(), user=user
        ),
        lambda: _manual_reconcile(world),
    ):
        try:
            await read()
        except HTTPException as refused:  # an answer too, not a fault
            assert refused.status_code < 500, refused.detail


# ── what a person states, when, and what it holds ────────────────────────────────────────────
async def test_an_entry_dated_tomorrow_does_not_hold_the_water_that_follows_it(world):
    """Stated this morning for tomorrow; the valve opens at noon; tomorrow becomes yesterday."""
    noon = _local_noon(2)
    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date >= $2",
        world.field_id,
        _days_ago(1),
    )
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _entered_at(world, _days_ago(1), noon - 240 * MIN)
    await _worker_day(world, _today())
    assert await world.next_decision_status() == "recorded"
    open_req, _ = await world.irrigate(noon)
    assert await world.next_decision_status() == "volume_untracked"
    assert await _blocking(world) == [open_req["plan_id"]]


@pytest.mark.parametrize(
    "source",
    [
        "automatic",
        "manual",
        "run",
        "report",
        "report_on_a_persons_day",
        "report_on_a_persons_day_without_a_balance",
        "report_with_its_balance",
        "farm_record",
    ],
)
async def test_water_booked_the_day_before_a_future_entry_is_not_in_it(world, source):
    """The day of the water holds it; the entry for the day after was stated before it."""
    noon = _local_noon(2)
    await _worker_chain(world, 8, 60.0)
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _worker_day(world, _today())
    await _entered_at(world, _days_ago(1), noon - 240 * MIN)
    if source == "automatic":
        open_req, _ = await world.irrigate(noon)
        await world.metered(noon - 2 * MIN, noon + 22 * MIN, 50.0)
        await world.sweep()
        assert [b["status"] for b in await world.booked(open_req)] == ["reconciled"]
    elif source == "manual":
        await world.manual(noon - 30 * MIN, noon, "reconciled", booked_on=_days_ago(2))
    elif source == "run":
        await _run_row(world, noon - 30 * MIN, noon)
        await _worker_day(world, _days_ago(2), irrigation=20.0)
    elif source == "report_with_its_balance":
        await _person_posts(world, _days_ago(2), depletion_mm=9.0, irrigation_mm=20.0)
    elif source.startswith("report"):
        if source == "report_on_a_persons_day":
            await _person_posts(world, _days_ago(2), depletion_mm=9.0)
        elif source == "report_on_a_persons_day_without_a_balance":
            await world.admin.execute(
                "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
                world.field_id,
                _days_ago(2),
            )
            await _person_posts(world, _days_ago(2), soil_moisture_pct=30.0)
            await _entered_at(world, _days_ago(2), noon - 300 * MIN)
        await _person_posts(world, _days_ago(2), irrigation_mm=20.0)
    else:
        await _farm_record(world, _days_ago(2), noon)
        await _set_day(world, _days_ago(2), irrigation_source="farm_ledger", irrigation_mm=20.0)
    assert await world.next_decision_status() == "volume_untracked"
    await _entered_at(world, _days_ago(1), dt.datetime.now(UTC))
    assert await world.next_decision_status() == "recorded"


@pytest.mark.parametrize("body", [{}, {"irrigation_mm": 20.0}], ids=["alone", "with_a_report"])
async def test_the_same_depletion_sent_again_does_not_say_it_holds_later_water(world, body):
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _entered_at(world, _days_ago(1), noon - 60 * MIN)
    open_req, _ = await world.irrigate(noon)
    held = await _blocking(world)
    assert held == [open_req["plan_id"]]
    await _person_posts(world, _days_ago(1), depletion_mm=14.0, **body)
    assert await world.next_decision_status() == "volume_untracked"
    assert set(held) <= set(await _blocking(world))
    if body:
        assert f"irrigation_reported_after_balance:{_days_ago(1)}" in await _blocking(world)
    await _person_posts(world, _days_ago(1), depletion_mm=13.0)  # another figure is a new one
    assert await _blocking(world) == []


async def test_an_unchanged_depletion_is_stated_again_by_the_next_day(world):
    """The way out when the true figure did not move, and the refusal that names it."""
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _person_posts(world, _days_ago(1), depletion_mm=0.0)
    await _entered_at(world, _days_ago(1), noon - 60 * MIN)
    await world.irrigate(noon)
    await _person_posts(world, _days_ago(1), depletion_mm=0.0)
    assert len(await _blocking(world)) == 1
    says = world.wla.applied_water_limitation_notes("volume_untracked")[0]
    assert "اليوم التالي" in says, says
    await _person_posts(world, _today(), depletion_mm=0.0)
    assert await _blocking(world) == []


async def test_another_figure_and_the_first_one_again_state_the_day_again(world):
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _person_posts(world, _days_ago(1), depletion_mm=20.0)
    await _entered_at(world, _days_ago(1), noon - 60 * MIN)
    await world.irrigate(noon)
    await _person_posts(world, _days_ago(1), depletion_mm=20.0)
    assert len(await _blocking(world)) == 1
    for figure in (20.1, 20.0):
        await _person_posts(world, _days_ago(1), depletion_mm=figure)
    assert await _blocking(world) == []


async def test_a_figure_entered_ahead_and_repeated_on_its_day_still_holds(world):
    """The day's entry was made the day before: only the entry of the day after, or another
    figure, shows that it follows the water."""
    noon, tomorrow = _local_noon(1), _today() + dt.timedelta(days=1)
    await _worker_chain(world, 8, 60.0)
    await _person_posts(world, _today(), depletion_mm=20.0)
    await _entered_at(world, _today(), noon - 60 * MIN)
    await world.irrigate(noon)
    await _person_posts(world, _today(), depletion_mm=20.0)
    assert len(await _blocking(world)) == 1
    await _person_posts(world, tomorrow, depletion_mm=20.0)
    assert await _blocking(world) == []


async def test_a_report_for_a_past_day_reaches_todays_balance(world):
    await _worker_chain(world, 8, 60.0)
    await _worker_day(world, _days_ago(3), 42.0, "auto:irrigation_unobserved")
    out = await _person_posts(world, _days_ago(3), irrigation_mm=20.0)
    after = await _balances(world)
    assert [after[n] for n in (4, 3, 2, 1, 0)] == [36.0, 22.0, 28.0, 34.0, 40.0]
    assert await world.next_decision_status() == "recorded"
    assert out["ledger_recomputed_dates"] == [_days_ago(n).isoformat() for n in (3, 2, 1, 0)]


async def test_a_past_report_that_cannot_reach_today_holds_the_field(world):
    await _worker_chain(world, 8, 60.0)
    await _set_day(world, _days_ago(2), taw_mm=None)
    out = await _person_posts(world, _days_ago(3), irrigation_mm=20.0)
    assert (await _balances(world))[0] == 60.0
    assert await world.next_decision_status() != "recorded"
    assert out["ledger_chain_stale_from"] == _days_ago(2).isoformat()
    assert "أدخِل استنزاف اليوم" in out["note_ar"]


@pytest.mark.parametrize("gap", [False, True], ids=["after_yesterday", "after_a_skipped_day"])
async def test_a_report_after_todays_pass_holds_until_the_next_one(world, gap):
    await _worker_chain(world, 8, 60.0)
    if gap:
        await world.admin.execute(
            "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            world.field_id,
            _days_ago(1),
        )
        await _set_day(world, _today(), decision="auto:missing_days_consumption_estimated")
    assert await world.next_decision_status() == "recorded"
    await _person_posts(world, _today(), irrigation_mm=20.0)
    assert (await _balances(world))[0] == 60.0, "today is the worker's to compute"
    assert await world.next_decision_status() != "recorded"
    await _worker_day(world, _today(), 40.0, irrigation=20.0)
    assert await world.next_decision_status() == "recorded"


async def test_a_carry_that_ends_at_a_new_start_says_so(world):
    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(3),
    )
    await _worker_day(world, _days_ago(2), 6.0, "auto:bootstrap_assumed_field_capacity")
    out = await _person_posts(world, _days_ago(4), depletion_mm=30.0)
    assert (await _balances(world))[2] == 6.0
    assert out["ledger_carry_ended_at"] == _days_ago(2).isoformat()
    assert out["ledger_carry_ended_by"] == "bootstrap_after_skipped_days"
    assert "السعة الحقليّة" in out["note_ar"], out
    out = await _person_posts(world, _days_ago(1), depletion_mm=30.0)
    assert "ledger_carry_ended_at" not in out


@pytest.mark.parametrize(
    ("volume", "status", "holds"),
    [
        (0, "completed", False),
        (None, "completed", True),
        (0, "running", True),
        (3, "aborted", True),
    ],
)
async def test_a_measured_zero_is_no_water_and_an_unmeasured_run_is(world, volume, status, holds):
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _entered_at(world, _days_ago(1), noon - 60 * MIN)
    stopped = None if status == "running" else noon
    await _run_row(world, noon - 30 * MIN, stopped, volume=volume, status=status)
    assert (len(await _blocking(world)) == 1) is holds


# ── water a worker's day does not hold ───────────────────────────────────────────────────────
@pytest.mark.parametrize("reporter", ["person_before", "person_after", "as_applied:x", "farm"])
async def test_a_run_is_in_a_reported_day_only_when_the_person_stated_the_total_after_it(
    world, reporter
):
    """The worker takes any reported figure as the day's water and reads no run of that day."""
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _run_row(world, noon - 30 * MIN, noon, volume=None)
    await _person_posts(world, _days_ago(1), irrigation_mm=20.0)
    if reporter == "person_before":
        await _entered_at(world, _days_ago(1), noon - 60 * MIN)
    elif reporter == "farm":
        await _set_day(world, _days_ago(1), irrigation_source="farm_ledger")
    elif reporter != "person_after":
        await _set_day(world, _days_ago(1), irrigation_reported_by=reporter)
    assert (await _balances(world))[0] == 40.0
    held = [h.partition(":")[0] for h in await _blocking(world)]
    assert held == ([] if reporter == "person_after" else ["irrigation_run"])
    if held:
        await _person_posts(world, _days_ago(1), irrigation_mm=21.0)  # the day's total, again
        assert await world.next_decision_status() == "recorded"


async def test_a_later_entry_does_not_make_an_earlier_report_newer(world):
    """Since when report times are kept is stored once: a row judged by its time stays so."""
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _person_posts(world, _days_ago(1), irrigation_mm=20.0)
    await _entered_at(world, _days_ago(1), noon - 60 * MIN)
    await _run_row(world, noon - 30 * MIN, noon, volume=None)
    held = await _blocking(world)
    assert [h.partition(":")[0] for h in held] == ["irrigation_run"]
    await _person_posts(world, _days_ago(3), soil_moisture_pct=30.0)
    assert await _blocking(world) == held


async def test_a_run_that_ended_after_its_days_last_pass_holds(world):
    """It is dated by its start, and nothing computes that day again."""
    midnight = _local_noon(1) - dt.timedelta(hours=12)
    await _worker_chain(world, 8, 60.0)
    await _run_row(world, midnight - 10 * MIN, midnight + 10 * MIN)
    assert [h.partition(":")[0] for h in await _blocking(world)] == ["irrigation_run"]
    await _worker_day(world, _days_ago(2), irrigation=20.0)
    await _worker_day(world, _days_ago(1))
    await _worker_day(world, _today())
    assert await world.next_decision_status() == "recorded"


async def test_a_report_on_a_skipped_day_ends_no_unknown_before_it(world):
    """Its row holds water and no balance: the days after it still rest on the unmeasured run."""
    await _worker_chain(world, 8, 60.0)
    await _set_day(world, _days_ago(2), decision="auto:irrigation_volume_untracked")
    await _set_day(
        world,
        _days_ago(1),
        decision=None,
        depletion_mm=None,
        etc_mm=None,
        irrigation_mm=7.0,
        irrigation_reported_by="farmer",
    )
    await _set_day(world, _today(), decision="auto:missing_days_consumption_estimated")
    assert await world.next_decision_status() == "inherited_unknown"


async def _starts_from_a_reading(world, day: dt.date, at: dt.datetime):
    """The worker's ``day`` starting from the calibrated probe's 40 mm, read ``at``."""
    from api.water_ledger_inputs import MeasuredStart

    note = MeasuredStart(40.0, 2.0, at, "probe-1").note()
    await _worker_day(world, day, 46.0, f"auto:prior_depletion_from_calibrated_sensor;{note}")


@pytest.mark.parametrize(
    ("run", "row"),
    [
        ({"volume": None}, {}),  # the day does not say that an irrigation was unmeasured
        ({"status": "aborted"}, {}),  # the worker sums completed runs only
        ({}, {"irrigation_mm": 20.0, "irrigation_reported_by": "as_applied:x"}),  # other water
    ],
    ids=["unmeasured", "aborted", "beside_a_booking_of_the_same_depth"],
)
async def test_a_run_a_computed_day_does_not_count_holds(world, run, row):
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _run_row(world, noon - 30 * MIN, noon, **run)
    await _set_day(world, _days_ago(1), **row)
    held = [h.partition(":")[0] for h in await _blocking(world)]
    assert "irrigation_run" in held, held


async def test_a_later_entry_for_an_earlier_day_holds_no_later_water(world):
    """Entered after the water ended, for the day before it: that day's end came first."""
    noon, midnight = _local_noon(1), _local_noon(1) - 720 * MIN
    await _worker_chain(world, 8, 60.0)
    await world.manual(noon - 30 * MIN, noon, "confirmed")
    await _run_row(world, midnight - 60 * MIN, midnight + 60 * MIN)
    assert len(await _blocking(world)) == 2
    await _person_posts(world, _days_ago(2), depletion_mm=14.0)
    assert len(await _blocking(world)) == 2, "the run went on into the day after that entry"
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    assert await _blocking(world) == []


async def test_a_farm_record_is_water_of_its_day_whenever_it_was_written(world):
    await _worker_chain(world, 8, 60.0)
    await _farm_record(world, _days_ago(2), dt.datetime.now(UTC))
    await _worker_day(world, _days_ago(2), irrigation=20.0)
    await _set_day(world, _days_ago(2), irrigation_source="farm_ledger")
    await _worker_day(world, _days_ago(1))
    await _starts_from_a_reading(world, _today(), _local_noon(1))  # before it was written
    await _farm_record(world, _today() + dt.timedelta(days=1), dt.datetime.now(UTC))
    assert await _blocking(world) == []


async def test_rain_a_person_corrects_reaches_today_and_says_nothing_of_irrigation(world):
    await _worker_chain(world, 8, 60.0)
    await _set_day(world, _days_ago(1), decision="auto:irrigation_unobserved")
    before = await _balances(world)
    await _person_posts(world, _days_ago(1), rain_mm=20.0)
    after = await _balances(world)
    assert after[1] < before[1] and after[0] < before[0]
    note = await world.admin.fetchval(
        "SELECT decision FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(1),
    )
    assert "irrigation_unobserved" in note


@pytest.mark.parametrize("source", ["farm_record", "verified_booking"])
async def test_water_added_to_a_today_after_a_skipped_day_holds_until_the_next_pass(world, source):
    """Its start was an estimate, so nothing else in the row shows that its figure is older."""
    from api.platform_runtime import tenant_connection
    from api.water_ledger_compute import project_farm_water_to_ledger

    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(1),
    )
    await _set_day(world, _today(), decision="auto:missing_days_consumption_estimated")
    assert await world.next_decision_status() == "recorded"
    await _farm_record(world, _today(), _local_noon(1))
    async with tenant_connection(world._user()) as conn:
        if source == "farm_record":
            out = await project_farm_water_to_ledger(
                conn,
                tenant_id=str(world.tenant),
                field_id=world.field_id,
                record_date=_today(),
                reporter="farmer",
                auto_created_by="water-balance-auto",
            )
            assert out["status"] == "projected", out
        else:
            out = await world.rt.book_verified_irrigation(
                conn,
                field_id=world.field_id,
                observed_at=dt.datetime.now(UTC),
                gross_depth_mm=20.0,
                reporter="as_applied:x",
            )
            assert out["ledger_booked"] is True, out
    assert await world.next_decision_status() == "inherited_unknown"


@pytest.mark.parametrize("stated", ["depletion", "report"])
async def test_a_persons_day_without_a_balance_ends_no_carry(world, stated):
    """Soil moisture alone states no balance: today, computed before it, rests on the day before."""
    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(1),
    )
    await _set_day(world, _today(), decision="auto:missing_days_consumption_estimated")
    await _person_posts(world, _days_ago(1), soil_moisture_pct=30.0)
    assert await world.next_decision_status() == "recorded"
    if stated == "depletion":
        out = await _person_posts(world, _days_ago(2), depletion_mm=14.0)
    else:
        out = await _person_posts(world, _days_ago(1), irrigation_mm=20.0)
    assert out["ledger_chain_stale_from"] == _today().isoformat()
    assert await world.next_decision_status() == "inherited_unknown"


@pytest.mark.parametrize("today", ["after_a_skipped_day", "started_from_a_reading"])
async def test_a_farm_record_for_an_earlier_day_holds_todays_older_balance(world, today):
    """After a skipped day its start was an estimate: it is marked. A start from a reading holds
    only water that ended before the reading, and a farm record names no hour."""
    from api.platform_runtime import tenant_connection
    from api.water_ledger_compute import project_farm_water_to_ledger

    await _worker_chain(world, 8, 60.0)
    if today == "after_a_skipped_day":
        day = _days_ago(2)
        await world.admin.execute(
            "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            world.field_id,
            _days_ago(1),
        )
        await _set_day(world, _today(), decision="auto:missing_days_consumption_estimated")
    else:
        day = _days_ago(1)
        await _starts_from_a_reading(world, _today(), _local_noon(1) + 600 * MIN)
    assert await world.next_decision_status() == "recorded"
    await _farm_record(world, day, dt.datetime.now(UTC))
    async with tenant_connection(world._user()) as conn:
        out = await project_farm_water_to_ledger(
            conn,
            tenant_id=str(world.tenant),
            field_id=world.field_id,
            record_date=day,
            reporter="farmer",
            auto_created_by="water-balance-auto",
        )
    assert out["status"] == "projected" and out["balance_recomputed"] is True, out
    expected = "inherited_unknown" if today == "after_a_skipped_day" else "volume_untracked"
    assert await world.next_decision_status() == expected


@pytest.mark.parametrize("read", [-60, 60], ids=["before_the_water", "after_the_water"])
async def test_an_entry_before_a_measured_start_releases_what_the_reading_followed(world, read):
    """Today's balance starts from the reading, not from yesterday's entry."""
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await _starts_from_a_reading(world, _today(), noon + read * MIN)
    await world.manual(noon - 30 * MIN, noon, "confirmed")
    out = await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    assert out["ledger_carry_ended_by"] == "calibrated_measurement"
    expected = "recorded" if read > 0 else "volume_untracked"
    assert await world.next_decision_status() == expected


@pytest.mark.parametrize("late", [False, True])
async def test_a_run_on_a_skipped_day_is_in_the_next_balance_if_it_had_ended(world, late):
    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(1),
    )
    estimated = "auto:missing_days_consumption_estimated"  # 48, less 20 and a day's 6, and 6 more
    await _set_day(world, _today(), decision=estimated, depletion_mm=40.0)
    started = _local_noon(1) + 710 * MIN
    await _run_row(world, started, started + (20 if late else 5) * MIN)
    assert (await _blocking(world) == []) is not late


async def test_a_farm_record_beside_a_verified_booking_holds(world):
    """The projection leaves a day another writer reported: the record is in no figure."""
    await _worker_chain(world, 8, 60.0)
    await _set_day(world, _days_ago(1), irrigation_reported_by="as_applied:x")
    await _farm_record(world, _days_ago(1), _local_noon(1))
    assert [h.partition(":")[0] for h in await _blocking(world)] == ["farm_operation"]


@pytest.mark.parametrize("state", ["started", "stopped", "confirmed", "cancelled", "approved"])
async def test_a_manual_irrigation_that_ran_holds_before_it_is_verified(world, state):
    noon = _local_noon(1)
    await _worker_chain(world, 8, 60.0)
    await world.manual(noon - 30 * MIN, noon, state)
    ran = [] if state == "approved" else ["manual"]
    assert [h.partition(":")[0] for h in await _blocking(world)] == ran


async def test_water_of_a_day_no_balance_has_reached_holds(world):
    """Reported today, and the worker has not computed today: yesterday's balance lacks it."""
    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _today(),
    )
    await _person_posts(world, _today() + dt.timedelta(days=1), irrigation_mm=20.0)
    assert await _blocking(world) == [], "planned for tomorrow, not applied"
    await _person_posts(world, _today(), irrigation_mm=20.0)
    assert await _blocking(world) == [f"irrigation_reported_not_in_balance:{_today()}"]


@pytest.mark.parametrize(
    ("ended", "says"),
    [(-60, "water_already_in_persons_balance"), (60, "water_after_persons_balance")],
)
async def test_verified_manual_water_on_a_persons_day_is_refused_for_good(world, ended, says):
    from api.platform_runtime import tenant_connection

    noon = _local_noon(1)
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _entered_at(world, _days_ago(1), noon)
    async with tenant_connection(world._user()) as conn:
        booking = await world.rt.book_verified_irrigation(
            conn,
            field_id=world.field_id,
            observed_at=noon + ended * MIN,
            gross_depth_mm=5.0,
            reporter="manual:x",
        )
    detail = world.rt.unbooked_manual_refusal(booking, gross_depth_mm=5.0)
    assert booking["ledger_booked"] is False and detail["retryable"] is False, detail
    assert says in str(detail), detail
    # The one that needs an entry names all three that are one.
    exits = ("another figure for today", "a new note", "tomorrow's depletion")
    assert [e in str(detail) for e in exits] == [ended > 0] * 3, detail
    assert (await _balances(world))[1] == 14.0


async def test_a_legacy_booking_is_not_a_persons_balance(world):
    """Those writers stored ``before - applied`` on the same chain under their own name."""
    open_req, _ = await world.irrigate(_local_noon(2))
    await world.admin.execute(
        "UPDATE water_ledger SET created_by = 'as_applied:x', decision = 'measured_as_applied'"
        " WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _today() - dt.timedelta(days=1),
    )
    assert await _blocking(world) == [open_req["plan_id"]]


async def test_a_run_across_midnight_ends_on_its_second_day(world):
    midnight = _local_noon(1) - dt.timedelta(hours=12)
    open_req, _ = await world.irrigate(midnight - 10 * MIN, 20)
    await world.sweep()
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _entered_at(world, _days_ago(1), midnight + 5 * MIN)
    assert await _blocking(world) == [open_req["plan_id"]]


async def test_water_after_a_persons_newest_entry_is_not_hidden_by_it(world):
    await _worker_day(world, _today())
    await _person_posts(world, _today(), depletion_mm=14.0)
    assert await world.next_decision_status() is None
    await world.act("open", dt.datetime.now(UTC))
    assert await world.next_decision_status() == "volume_untracked"


_POSSIBLY_RAN = {
    "queued": ("queued", {}, True),
    "published": ("published", {}, True),
    "device_acked": ("device_acked", {}, True),
    "unanswered": ("expired", {"delivery_reason": "no_device_ack_before_deadline"}, True),
    "publication_unknown": (
        "expired",
        {"published_at": None, "delivery_reason": "publication_unconfirmed"},
        True,
    ),
    "untracked_sent": (None, {}, True),
    # queued, answered after its deadline: the answer proves that it was sent
    "answered_too_late": (
        "expired",
        {"published_at": None, "delivery_reason": "ack_after_expiry"},
        True,
    ),
    "refused_by_the_device": ("device_rejected", {}, False),
    "publish_failed": ("publish_failed", {"status": "failed", "published_at": None}, True),
    "untracked_failed": (None, {"status": "failed"}, True),
    "simulated": ("simulated", {}, False),
    "blocked_before_dispatch": (None, {"status": "blocked"}, False),
    "rejected_before_dispatch": (None, {"status": "rejected"}, False),
    "a_close": ("device_acked", {"command": "close"}, False),
    "of_another_field": ("device_acked", {"payload": '{"field_id": "elsewhere"}'}, False),
    "not_a_dispatch": ("device_acked", {"triggered_by": "manual"}, False),
}


@pytest.mark.parametrize("case", list(_POSSIBLY_RAN))
async def test_an_opening_that_may_have_run_holds_the_balance_without_a_run(world, case):
    state, columns, holds = _POSSIBLY_RAN[case]
    sent = _ago(30)
    row = {
        "tenant_id": world.tenant,
        "device_id": world.actuator,
        "command": "open",
        "payload": "{}",
        "status": "sent",
        "triggered_by": "decision_dispatch",
        "command_id": state and uuid.uuid4().hex,
        "delivery_state": state,
        "sent_at": sent,
        "queued_at": state and sent,
        "published_at": state and sent,
        "ack_deadline": state and sent + 2 * MIN,
        "device_acked_at": sent if state == "device_acked" else None,
        "device_rejected_at": sent if state == "device_rejected" else None,
        "expired_at": sent if state == "expired" else None,
        **columns,
    }
    await world._planted(  # past the trigger that only lets a command reach its state in steps
        f"INSERT INTO device_commands_log ({', '.join(row)})"
        f" VALUES ({', '.join(f'${n}' for n in range(1, len(row) + 1))})",
        *row.values(),
    )
    assert await world.next_decision_status() == ("volume_untracked" if holds else "recorded")


@pytest.mark.parametrize("change", ["moved", "unassigned", "deleted"])
async def test_an_opening_holds_its_own_field_whatever_became_of_the_valve(world, change):
    open_req = await world.act("open", _ago(30))
    await world.admin.execute(
        "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, area_ha)"
        " VALUES ($1, 'elsewhere', $2::uuid, 15.3, 44.2, 'wheat', 1)",
        f"{world.field_id}-2",
        world.tenant,
    )
    await world.admin.execute(
        {
            "moved": "UPDATE iot_devices SET field_id = (SELECT field_id FROM fields WHERE name ="
            " 'elsewhere' AND tenant_id = iot_devices.tenant_id) WHERE device_id = $1",
            "unassigned": "UPDATE iot_devices SET field_id = NULL WHERE device_id = $1",
            "deleted": "DELETE FROM iot_devices WHERE device_id = $1",
        }[change],
        world.actuator,
    )
    assert await _blocking(world) == [open_req["plan_id"]]
    assert await world.next_decision_status() == "volume_untracked"


async def test_an_opening_before_midnight_may_run_into_the_next_day(world):
    """Not registered, no close: 23:50 and the device's 30 minutes end on the person's day."""
    midnight = _local_noon(1) - dt.timedelta(hours=12)
    open_req = await world.act("open", midnight - 10 * MIN)
    await _person_posts(world, _days_ago(1), depletion_mm=14.0)
    await _entered_at(world, _days_ago(1), midnight + 5 * MIN)
    assert await _blocking(world) == [open_req["plan_id"]]
    await _entered_at(world, _days_ago(1), midnight + 25 * MIN)
    assert await _blocking(world) == []


async def test_the_status_reader_joins_on_the_tenant_without_row_security(world):
    """A role that bypasses RLS reads the same answer: another tenant's row names this field."""
    await world.act("open", _ago(30), tenant=world.other)
    await world._planted(
        "UPDATE device_commands_log SET device_id = $2, payload = payload || $3::jsonb"
        " WHERE tenant_id = $1::uuid",
        world.other,
        world.actuator,
        json.dumps({"field_id": world.field_id}),
    )
    out = await world.wla.provisional_automatic_runs(world.admin, world.field_id)
    assert out["blocking"] == []


async def test_an_opening_holds_the_balance_from_dispatch_to_booking(world):
    opened = _local_noon(1)
    open_req = await world.request("open", start=opened)
    assert await world.next_decision_status() == "recorded"  # approved, not dispatched
    assert await world.dispatch() == 1
    assert await world.next_decision_status() == "volume_untracked"
    await world.device_ack(open_req, opened)
    await world.act("close", opened + 20 * MIN)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 50.0)
    assert await world.next_decision_status() == "volume_untracked"
    await world.sweep()
    assert [b["status"] for b in await world.booked(open_req)] == ["reconciled"]
    assert await world.next_decision_status() == "recorded"


@pytest.mark.parametrize("case", ["owner_down", "older_than_the_sweep", "outside_its_window"])
async def test_an_opening_the_sweep_cannot_register_is_not_recorded_water(world, monkeypatch, case):
    await world.admin.execute(
        "UPDATE water_ledger SET ledger_date = ledger_date - 30"
        " WHERE field_id = $1 AND decision LIKE '%bootstrap%'",
        world.field_id,
    )
    opened = _ago({"older_than_the_sweep": 9 * 24 * 60, "outside_its_window": 300}.get(case, 60))
    window = {"start": dt.datetime.now(UTC)} if case == "outside_its_window" else {}
    open_req = await world.act("open", opened, **window)
    await world.act("close", opened + 20 * MIN)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 50.0)
    if case == "owner_down":
        monkeypatch.setenv("DECISION_SERVICE_URL", "http://127.0.0.1:1")
    items = await world.sweep()
    if case == "older_than_the_sweep":
        assert items == []
    elif case == "outside_its_window":
        assert "COMMAND_OUTSIDE_PLAN_WINDOW" in _one(items, open_req)["reasons"]
    else:
        assert "PLAN_STATE_UNAVAILABLE" in str(_one(items, open_req)["reasons"])
    assert await world.booked(open_req) == []
    assert await world.next_decision_status() == "volume_untracked"


async def test_the_status_reader_sees_only_its_own_tenant(world):
    await world.act("open", _ago(60), tenant=world.other)
    assert await world.next_decision_status() == "recorded"


async def test_the_status_reader_reads_the_command_table_by_index(world):
    await world.admin.execute(
        "INSERT INTO device_commands_log (tenant_id, device_id, command, status, triggered_by,"
        " command_id, delivery_state, queued_at, published_at, ack_deadline, sent_at)"
        " SELECT $1::uuid, $2::text || CASE n % 40 WHEN 0 THEN '' ELSE '-' || n % 40 END, 'open',"
        " 'sent', 'rule', $2::text || n, 'published', t, t, t, t"
        " FROM generate_series(1, 20000) n, LATERAL (SELECT now() - n * interval '1 hour') h(t)",
        world.tenant,
        world.actuator,
    )
    await world.admin.execute("ANALYZE device_commands_log")
    from api.platform_runtime import tenant_connection

    seen: dict = {}

    class Explained:
        def __init__(self, conn):
            self.conn = conn

        async def fetch(self, sql, *args):
            if "device_commands_log" in sql:
                plan = await self.conn.fetch("EXPLAIN " + sql, *args)
                seen["plan"] = "\n".join(r[0] for r in plan)
            return await self.conn.fetch(sql, *args)

    async with tenant_connection(world._user()) as conn:
        await world.wla.provisional_automatic_runs(Explained(conn), world.field_id)
    assert "idx_devcmd_device" in seen["plan"], seen["plan"]
    assert "sent_at >=" in seen["plan"], seen["plan"]
    assert "Seq Scan on device_commands_log" not in seen["plan"], seen["plan"]


async def test_old_unbooked_runs_of_one_valve_come_once_each(world):
    await world.admin.execute(
        "UPDATE fields SET irrigation_efficiency_pct = NULL WHERE field_id = $1", world.field_id
    )
    start = _ago(10 * 24 * 60)
    runs = []
    for n in range(4):
        opened = start + n * 60 * MIN
        runs.append((await world.irrigate(opened, 10))[0])
        for minute, total in ((-2, 1000.0 + 50 * n), (12, 1050.0 + 50 * n)):
            await world.reading("water_meter_total", total, "m3", opened + minute * MIN)
    await world.sweep(now=start + 300 * MIN)
    assert [len(await world.booked(r)) for r in runs] == [1] * 4
    items = await world.sweep()
    assert sorted(i["command_id"] for i in items) == sorted(r["command_id"] for r in runs)


async def test_a_meter_that_disagrees_with_flow_is_booked_and_the_conflict_reported(world, caplog):
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    await _flow(world, opened)  # 10 m3
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 20.0)
    with caplog.at_level("WARNING"):
        await world.tick()
    assert [b["m3"] for b in await world.booked(open_req)] == [20.0]
    assert any("METER_FLOW_TIME_CONFLICT_METER_WINS" in r.getMessage() for r in caplog.records)


# 21 minutes apart the valves are never open together, but the second run's first reading (at 19)
# was taken while the first valve was still open.
@pytest.mark.parametrize(("apart", "held"), [(5, True), (21, True), (60, False)])
async def test_a_meter_moved_to_another_valve_does_not_book_the_shared_water_twice(
    world, apart, held
):
    valve = await world.second_valve()
    opened = _ago(150)
    first, _ = await world.irrigate(opened)
    second, _ = await world.irrigate(opened + apart * MIN, device=valve)
    totals = {-2: 1000, 3: 1010, 19: 1035, 22: 1040, 27: 1050, 43: 1050, 58: 1050, 82: 1080}
    for minute, total in totals.items():
        await world.reading("water_meter_total", float(total), "m3", opened + minute * MIN)
    assert _one(await world.sweep(), first)["applied_volume_m3"] == 40.0
    await world.admin.execute(
        "UPDATE iot_devices SET metadata = jsonb_build_object('measures_actuator', $2::text)"
        " WHERE device_id = $1",
        world.meter,
        valve,
    )
    item = _one(await world.sweep(), second)
    assert ("METER_SHARED_WITH_OVERLAPPING_VALVE" in item["reasons"]) is held, item
    assert [b["m3"] for b in await world.booked(second)] == ([] if held else [30.0])


@pytest.mark.parametrize("same", [True, False], ids=["one_meter", "two_meters"])
async def test_one_meter_registered_for_two_valves_books_neither(world, same):
    valve = await world.second_valve()
    twin = f"{world.meter}-b"
    await world.add_device(twin, "water_meter", world.tenant, world.field_id, valve)
    opened = _ago(60)
    first, _ = await world.irrigate(opened)
    second, _ = await world.irrigate(opened + 1 * MIN, device=valve)
    for minute, total in ((-2, 1000.0), (24, 1090.0)):
        for device, offset in ((world.meter, 0.0), (twin, 0.0 if same else 7.0)):
            await world.reading(
                "water_meter_total", total + offset, "m3", opened + minute * MIN, device
            )
    items = await world.sweep()
    for req in (first, second):
        assert ("METER_SHARED_WITH_OVERLAPPING_VALVE" in _one(items, req)["reasons"]) is same
        assert [b["m3"] for b in await world.booked(req)] == ([] if same else [90.0])


# ── a person's irrigation of the same field at the same time ────────────────────────────────
@pytest.mark.parametrize(
    ("state", "start", "stop", "held"),
    [
        ("verified", 5, 25, True),
        ("reconciled", -10, 5, True),
        ("confirmed", 5, 25, False),
        ("reconciled", 21, 40, False),
        ("reconciled", -30, -1, False),
    ],
)
async def test_a_verified_manual_irrigation_of_the_same_time_holds_the_run(
    world, state, start, stop, held
):
    opened = _ago(60)
    await world.manual(opened + start * MIN, opened + stop * MIN, state)
    open_req, _ = await world.irrigate(opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 90.0)
    item = _one(await world.sweep(), open_req)
    assert ("MANUAL_IRRIGATION_VERIFIED_FOR_SAME_WINDOW" in item["reasons"]) is held, item
    assert [b["m3"] for b in await world.booked(open_req)] == ([] if held else [90.0])


async def test_a_manual_booking_added_after_the_run_is_reported(world, caplog):
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 90.0)
    await world.tick()
    await world.manual(opened - 40 * MIN, opened - 30 * MIN, "reconciled")
    assert await world.sweep() == [], "a manual irrigation at another time asks nothing"
    await world.manual(opened, opened + 10 * MIN, "reconciled")
    with caplog.at_level("WARNING"):
        await world.tick()
    assert any(
        "MANUAL_IRRIGATION_VERIFIED_FOR_SAME_WINDOW" in r.getMessage()
        and open_req["plan_id"] in r.getMessage()
        for r in caplog.records
    )
    assert len(await world.booked(open_req)) == 1
    assert await world.ledger_on(_today()) == pytest.approx(_gross_to_infiltrated(90.0))


async def test_unbooked_water_waits_when_a_manual_booking_came_meanwhile(world):
    set_efficiency = "UPDATE fields SET irrigation_efficiency_pct = $2 WHERE field_id = $1"
    await world.admin.execute(set_efficiency, world.field_id, None)
    opened = _ago(60)
    open_req, _ = await world.irrigate(opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 90.0)
    await world.sweep()
    assert [b["status"] for b in await world.booked(open_req)] == ["persisted"]
    await world.manual(opened, opened + 20 * MIN, "reconciled")
    await world.admin.execute(set_efficiency, world.field_id, 80)
    item = _one(await world.sweep(), open_req)
    assert item["outcome"] == "unsettled", item
    assert "MANUAL_IRRIGATION_VERIFIED_FOR_SAME_WINDOW" in item["reasons"], item
    assert await world.ledger_on(_today()) == 0.0


# ── one pass: what it holds, how long it takes, whom it serves ──────────────────────────────
async def test_a_hanging_decision_service_blocks_no_other_job_and_costs_two_timeouts(
    world, monkeypatch
):
    from api.scheduler import cluster_singleton

    for minute in (300, 200, 100):
        await world.irrigate(_ago(minute))
    await world.irrigate(_ago(100), tenant=world.other)
    asked: list[object] = []

    async def hang(_reader, writer):
        asked.append(writer)
        await asyncio.sleep(120)

    server = await asyncio.start_server(hang, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("DECISION_SERVICE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(world.rt, "PLAN_STATE_SECONDS", 1.0, raising=False)
    began = time.monotonic()
    sweep = asyncio.create_task(world.tick())
    try:
        while not asked:
            await asyncio.sleep(0.02)
            assert time.monotonic() - began < 10
        ran = asyncio.Event()

        async def other_job():
            ran.set()

        job = cluster_singleton(other_job, task_name="another", pool_getter=lambda: world.jobs_pool)
        await asyncio.wait_for(job(), 0.7)
        assert ran.is_set()
        assert world.jobs_pool.get_idle_size() == world.jobs_pool.get_size()
        await asyncio.wait_for(sweep, 6)
        assert len(asked) == 2, "the outage was paid for again"
    finally:
        sweep.cancel()
        for writer in asked:
            writer.close()
        server.close()


async def test_one_unanswered_plan_is_not_an_outage(world, monkeypatch):
    good, _ = await world.irrigate(_ago(150))
    await world.metered(_ago(152), _ago(128), 40.0)
    bad, _ = await world.irrigate(_ago(60))
    oldest, _ = await world.irrigate(_ago(350))
    worse, _ = await world.irrigate(_ago(250))
    real = world.rt._read_plan_state

    async def read(plan_id, *, tenant_id):
        if plan_id in (bad["plan_id"], worse["plan_id"]):
            raise world.rt._Unsettleable("PLAN_STATE_UNAVAILABLE:503")
        return await real(plan_id, tenant_id=tenant_id)

    monkeypatch.setattr(world.rt, "_read_plan_state", read)
    items = await world.sweep()
    for req in (bad, worse):
        assert _one(items, req)["reasons"] == ["PLAN_STATE_UNAVAILABLE:503"]
    assert _one(items, good)["outcome"] == "settled"
    assert "AS_APPLIED_TRUTH_NOT_LEDGER_ELIGIBLE" in _one(items, oldest)["reasons"], "was read"


def _sweep_only_this_world(world, monkeypatch) -> list[str]:
    """The pass's own tenant list, read as deployed, less the tenants other suites left behind.

    Returns this world's two tenants in the order the pass serves them.
    """
    from api import scheduler as sched

    real, ours = sched.list_sweep_tenant_ids, sorted([world.tenant, world.other])

    async def listed(pool, *, sweep):
        found = [t for t in await real(pool, sweep=sweep) if t in ours]
        assert sorted(found) == ours, found
        return found

    monkeypatch.setattr(sched, "list_sweep_tenant_ids", listed)
    return ours


async def test_a_pass_that_runs_out_of_time_leaves_the_rest_to_the_next(world, monkeypatch):
    runs = [(await world.irrigate(_ago(m)))[0] for m in (150, 60)]
    theirs, _ = await world.irrigate(_ago(60), tenant=world.other)
    await world.metered(_ago(152), _ago(128), 40.0)
    await world.reading("water_meter_total", 1040.0, "m3", _ago(62))
    await world.reading("water_meter_total", 1100.0, "m3", _ago(38))
    real = world.rt.settle_dispatched_command
    seen: list[str] = []

    async def slow(user, command, **kw):
        seen.append(command["command_id"])
        await asyncio.sleep(0.6)
        return await real(user, command, **kw)

    monkeypatch.setattr(world.rt, "settle_dispatched_command", slow)
    monkeypatch.setattr(world.rt, "SETTLEMENT_PASS_SECONDS", 0.5, raising=False)
    order = _sweep_only_this_world(world, monkeypatch)
    monkeypatch.setattr(world.rt, "_FIRST_TENANT", order.index(world.tenant), raising=False)
    first = await world.rt.run_settlement_sweep(world.jobs_pool)
    assert (first["settled"], first["deferred"], first["tenants_deferred"]) == (1, 1, 1), first
    assert seen == [runs[1]["command_id"]], "the newest run goes first"
    await world.rt.run_settlement_sweep(world.jobs_pool)
    assert seen[1:] == [theirs["command_id"]], "the tenant left out is not the next one served"
    await world.rt.run_settlement_sweep(world.jobs_pool)
    assert [len(await world.booked(r)) for r in runs] == [1, 1]


async def test_a_run_that_hangs_is_cut_off_and_named(world, monkeypatch):
    good, _ = await world.irrigate(_ago(150))
    await world.metered(_ago(152), _ago(128), 40.0)
    stuck, _ = await world.irrigate(_ago(60))
    real = world.rt.settle_dispatched_command

    async def hangs(user, command, **kw):
        if command["command_id"] == stuck["command_id"]:
            await asyncio.sleep(30)
        return await real(user, command, **kw)

    monkeypatch.setattr(world.rt, "settle_dispatched_command", hangs)
    monkeypatch.setattr(world.rt, "SETTLEMENT_RUN_SECONDS", 1.0, raising=False)
    items = await asyncio.wait_for(world.sweep(), 10)
    assert _one(items, stuck)["reasons"] == ["SETTLEMENT_ERROR:TimeoutError"]
    assert _one(items, good)["outcome"] == "settled"


async def test_refused_runs_take_turns_and_never_hold_back_a_new_one(world, monkeypatch):
    monkeypatch.setattr(world.rt, "SETTLEMENT_RUNS_PER_TENANT", 2, raising=False)
    refused = {
        await world.raw_command(
            "open", _ago(m), "device_acked", _ago(m), triggered_by="decision_dispatch"
        )
        for m in (31, 32, 33, 34, 35)
    }
    seen: list[str] = []
    for _ in range(3):
        items = await world.sweep()
        assert len(items) <= 2, "the pass is not bounded"
        seen += [i["command_id"] for i in items]
    assert set(seen) == refused
    # Older than all of them, and new to the sweep: a late ack.
    late, _ = await world.irrigate(_ago(150))
    await world.metered(_ago(152), _ago(128), 40.0)
    assert _one(await world.sweep(), late)["outcome"] == "settled"
    seen = [i["command_id"] for _ in range(3) for i in await world.sweep()]
    assert set(seen) == refused, "a refused run is forgotten"


async def test_the_search_for_work_reads_the_command_table_by_index(world):
    from api.platform_runtime import tenant_connection

    await world.admin.execute(
        "INSERT INTO device_commands_log (tenant_id, device_id, command, status, triggered_by,"
        " command_id, delivery_state, queued_at, published_at, ack_deadline, sent_at)"
        " SELECT $1::uuid, $2::text || CASE n % 40 WHEN 0 THEN '' ELSE '-' || n % 40 END, 'open', 'sent', 'rule',"
        " $2::text || n, 'published', t, t, t, t"
        " FROM generate_series(200, 20200) n, LATERAL (SELECT now() - n * interval '1 hour') h(t)",
        world.tenant,
        world.actuator,
    )
    await world.admin.execute("ANALYZE device_commands_log")
    async with tenant_connection(world._user()) as conn:
        plan = await conn.fetch(
            "EXPLAIN " + world.rt._UNSETTLED_DISPATCHES_SQL,
            "decision_dispatch",
            ["open"],
            _ago(7 * 24 * 60),
            10,
            4200.0,
        )
    text = "\n".join(r[0] for r in plan)
    assert "idx_devcmd_device" in text, text
    assert "Seq Scan on device_commands_log" not in text, text


async def test_unbooked_water_has_no_age_limit_and_other_old_runs_do(world):
    await world.admin.execute(
        "UPDATE fields SET irrigation_efficiency_pct = NULL WHERE field_id = $1", world.field_id
    )
    opened = _ago(10 * 24 * 60)
    open_req, _ = await world.irrigate(opened)
    await world.metered(opened - 2 * MIN, opened + 22 * MIN, 90.0)
    unread, _ = await world.irrigate(opened - 90 * MIN)
    await world.sweep(now=opened + 60 * MIN)
    assert [b["status"] for b in await world.booked(open_req)] == ["persisted"]
    await world.admin.execute(
        "UPDATE fields SET irrigation_efficiency_pct = 80 WHERE field_id = $1", world.field_id
    )
    items = await world.sweep()
    assert [i["command_id"] for i in items] == [open_req["command_id"]], (items, unread)
    assert [b["status"] for b in await world.booked(open_req)] == ["reconciled"]


async def test_only_dispatched_openings_are_swept(world):
    await world.raw_command("open", _ago(60), "device_acked", _ago(60), triggered_by="rule")
    assert await world.sweep() == []


async def test_a_failing_tenant_does_not_stop_the_next(world, monkeypatch, caplog):
    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 90.0)
    real = world.rt.settle_tenant_dispatches

    async def fails(user, *, now=None):
        if str(user.tenant_id) == world.other:
            raise ConnectionResetError("this tenant's rows cannot be read")
        return await real(user, now=now)

    monkeypatch.setattr(world.rt, "settle_tenant_dispatches", fails)
    order = _sweep_only_this_world(world, monkeypatch)
    monkeypatch.setattr(world.rt, "_FIRST_TENANT", order.index(world.other), raising=False)
    with caplog.at_level("WARNING"):
        counts = await world.rt.run_settlement_sweep(world.jobs_pool)
    assert (counts["tenants_failed"], counts["settled"]) == (1, 1), counts
    assert len(await world.booked(open_req)) == 1
    assert any(world.other in r.getMessage() for r in caplog.records)


async def test_one_replica_runs_the_pass_and_a_claimed_period_is_not_run_again(world, monkeypatch):
    from api import scheduler as sched

    open_req, _ = await world.irrigate(_ago(60))
    await world.metered(_ago(62), _ago(38), 90.0)
    key = f"sahool-scheduler:{world.rt.SETTLEMENT_TASK_NAME}"
    async with world.jobs_pool.acquire() as elsewhere:
        await elsewhere.execute("SELECT pg_advisory_lock(hashtext($1))", key)
        await world.tick()
        assert await world.booked(open_req) == [], "another replica holds this task"
        await elsewhere.execute("SELECT pg_advisory_unlock(hashtext($1))", key)

    async def claimed_elsewhere(name, seconds):
        assert (name, seconds) == (world.rt.SETTLEMENT_TASK_NAME, 300.0)
        return False

    with monkeypatch.context() as patch:
        patch.setattr(sched, "_claim_period", claimed_elsewhere)
        await world.tick()
    assert await world.booked(open_req) == [], "another replica ran this period"
    await world.tick()
    assert len(await world.booked(open_req)) == 1


# A valve run that nobody closed. ``_record_run_ledger`` used to close the newest run only.


async def _valve(world, tenant: str | None = None) -> str:
    from api.irrigation_models import ValveRequest
    from api.routers import irrigation as route

    # The route refuses another tenant's field; rows from before it did are still there.
    ours = tenant in (None, world.tenant)
    out = await route.register_valve(
        ValveRequest(name="v", field_id=world.field_id if ours else None),
        idem=None,
        user=world._user(tenant),
    )
    if not ours:
        async with world.admin.transaction():  # as registered: v321 records no change of field
            await world.admin.execute("SET LOCAL session_replication_role = replica")
            await world.admin.execute(
                "UPDATE irrigation_valves SET field_id = $2 WHERE valve_id = $1",
                out["valve_id"],
                world.field_id,
            )
    return out["valve_id"]


async def _toggle(world, valve: str, *states: str, tenant: str | None = None):
    from api.irrigation_models import ValveStateRequest
    from api.routers import irrigation as route

    for state in states:
        out = await route.set_valve_state(
            valve, ValveStateRequest(status=state), idem=None, user=world._user(tenant)
        )
        assert out["status"] == state


async def _valve_seen(world, valve: str, state: str, changed: dt.datetime | None):
    await world.admin.execute(
        "UPDATE irrigation_valves SET status = $2, last_changed_at = $3 WHERE valve_id = $1",
        valve,
        state,
        changed,
    )


async def _runs(world, valve: str):
    return await world.admin.fetch(
        "SELECT * FROM irrigation_runs WHERE valve_id = $1 ORDER BY started_at", valve
    )


@pytest.mark.parametrize("settlement", ["true", "false"])
async def test_a_close_ends_every_run_of_its_valve(world, monkeypatch, settlement):
    """The web's toggle sends a CLOSE only for a valve it shows open: there is no second one."""
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED", settlement)
    await _worker_chain(world, 8, 60.0)
    valve = await _valve(world)
    await _toggle(world, valve, "open", "open")
    await _person_posts(world, _today(), depletion_mm=20.0)
    assert len(await _blocking(world)) == 2, "stated while the water was still running"
    await _toggle(world, valve, "closed")
    runs = await _runs(world, valve)
    assert [r["status"] for r in runs] == ["completed"] * 2
    assert runs[0]["stopped_at"] == runs[1]["stopped_at"] > runs[1]["started_at"]
    assert [(r["volume_l"], r["volume_mm"]) for r in runs] == [(None, None)] * 2
    assert len(await _blocking(world)) == 2, "it ended after that entry"
    assert await world.next_decision_status() == "volume_untracked"
    await _person_posts(world, _today(), depletion_mm=12.0)
    assert await _blocking(world) == []
    assert await world.next_decision_status() is None


async def test_a_close_leaves_the_runs_that_had_ended(world):
    valve = await _valve(world)
    await _toggle(world, valve, "open", "closed")
    (ended,) = await _runs(world, valve)
    await _toggle(world, valve, "closed", "open", "closed")
    first, second = await _runs(world, valve)
    assert first["stopped_at"] == ended["stopped_at"] < second["stopped_at"]


async def test_the_apps_own_report_after_the_close_releases_the_field(world):
    """What the phone sends: the day and its water. Neither client has a form for a depletion."""
    await _worker_chain(world, 8, 60.0)
    valve = await _valve(world)
    await _toggle(world, valve, "open", "open")
    await _person_posts(world, _today(), irrigation_mm=12.0)
    await _worker_day(world, _today(), irrigation=12.0)
    assert len(await _blocking(world)) == 2, "reported while the water was still running"
    await _toggle(world, valve, "closed")
    assert len(await _blocking(world)) == 2
    await _person_posts(world, _today(), irrigation_mm=15.0)
    await _worker_day(world, _today(), irrigation=15.0)
    assert await _blocking(world) == []
    assert await world.next_decision_status() == "recorded"
    from api.water_ledger_auto import applied_water_limitation_notes

    (advice,) = applied_water_limitation_notes("volume_untracked")
    assert "فأغلِقه أوّلاً" in advice and "كمّيّتها كلّها في يوم بدئها" in advice


async def test_a_close_ends_the_runs_of_its_own_valve_only(world):
    await _worker_chain(world, 8, 60.0)
    first, second = await _valve(world), await _valve(world)
    await _toggle(world, second, "open")
    await _toggle(world, first, "open", "open", "closed")
    (running,) = await _runs(world, second)
    assert running["status"] == "running" and running["stopped_at"] is None
    await _person_posts(world, _today(), depletion_mm=20.0)
    assert await _blocking(world) == [f"irrigation_run:{running['id']}"], "the water still runs"
    await _toggle(world, second, "closed")
    assert await _blocking(world) == [f"irrigation_run:{running['id']}"]
    await _person_posts(world, _today(), depletion_mm=12.0)
    assert await _blocking(world) == []


async def test_a_close_of_another_tenant_ends_nothing(world):
    """Under row-level security, and for a role that bypasses it."""
    from types import SimpleNamespace

    from api.irrigation_models import ValveStateRequest
    from api.routers.irrigation import _record_run_ledger

    await _worker_chain(world, 8, 60.0)
    mine, theirs = await _valve(world), await _valve(world, world.other)
    await _valve_seen(world, mine, "open", _ago(120))
    await _run_row(world, _ago(120), None, status="running", valve=mine)
    await _toggle(world, theirs, "open", "open", "closed", tenant=world.other)
    # Rows whose text names the other tenant's valve: one of theirs, closed by them, one of ours.
    await _run_row(world, _ago(90), None, status="running", valve=mine, tenant=world.other)
    await _run_row(world, _ago(120), None, status="running", valve=theirs)
    await _record_run_ledger(
        world.admin,
        SimpleNamespace(tenant_id=world.other),
        mine,
        world.field_id,
        ValveStateRequest(status="closed"),
    )
    runs = {str(r["tenant_id"]): r for r in await _runs(world, mine)}
    assert runs[world.other]["status"] == "completed"
    assert runs[world.tenant]["status"] == "running"
    await _person_posts(world, _today(), depletion_mm=20.0)
    named = next(r for r in await _runs(world, theirs) if str(r["tenant_id"]) == world.tenant)
    held = sorted(f"irrigation_run:{r['id']}" for r in (runs[world.tenant], named))
    assert await _blocking(world) == held
    unrestricted = await world.wla.provisional_automatic_runs(world.admin, world.field_id)
    assert unrestricted["blocking"] == held


_OLD = 200 * 24 * 60  # minutes: far before the ledger's first row

# (what the platform knows of the valve, is the 200-day-old run over)
_EVIDENCE = {
    "nothing": (None, False),
    "valve_closed_since": (("closed", _OLD - 60), True),
    "valve_open": (("open", _OLD - 60), False),
    "valve_unknown": (("unknown", _OLD - 60), False),
    "valve_closed_before_it_opened": (("closed", _OLD + 60), False),
    "valve_closed_at_an_unknown_time": (("closed", None), False),
    "a_later_run_was_closed": ("later", True),
    "a_later_run_still_runs": ("later_running", False),
    "a_later_run_was_aborted": ("later_aborted", False),
    "an_earlier_run_was_closed": ("earlier", False),
    "a_later_run_of_another_valve": ("other_valve", False),
}


@pytest.mark.parametrize("case", sorted(_EVIDENCE))
async def test_an_old_run_nobody_closed_ends_by_evidence_never_by_its_age(world, case):
    evidence, over = _EVIDENCE[case]
    await _worker_chain(world, 8, 60.0)
    valve = await _valve(world)
    await _run_row(world, _ago(_OLD), None, volume=None, status="running", valve=valve)
    (orphan,) = await _runs(world, valve)
    if isinstance(evidence, tuple):
        state, minutes = evidence
        await _valve_seen(world, valve, state, None if minutes is None else _ago(minutes))
    elif evidence:
        await _run_row(
            world,
            _ago(_OLD + 30 if evidence == "earlier" else _OLD - 30),
            None if evidence == "later_running" else _ago(_OLD - 60),
            status={"later_running": "running", "later_aborted": "aborted"}.get(
                evidence, "completed"
            ),
            valve=await _valve(world) if evidence == "other_valve" else valve,
        )
    held = f"irrigation_run:{orphan['id']}"
    assert (held in await _blocking(world)) is not over
    if over:
        assert await world.next_decision_status() == "recorded"
        return
    await _person_posts(world, _today(), depletion_mm=20.0)
    assert held in await _blocking(world), "nothing says that it stopped"
    # The exit the advice names: close the valve, then enter the depletion.
    await _toggle(world, valve, "closed")
    await _person_posts(world, _today(), depletion_mm=12.0)
    assert await _blocking(world) == []


@pytest.mark.parametrize("known_by", ["the_valve", "a_later_run"])
@pytest.mark.parametrize("entered", ["before_the_end", "after_the_end"])
async def test_the_water_of_an_orphan_counts_until_the_moment_that_ended_it(
    world, known_by, entered
):
    noon = _local_noon(2)
    await _worker_chain(world, 8, 60.0)
    valve = await _valve(world)
    await _run_row(world, noon - 120 * MIN, None, volume=None, status="running", valve=valve)
    (orphan,) = await _runs(world, valve)
    if known_by == "the_valve":
        await _valve_seen(world, valve, "closed", noon)
    else:
        # The valve was opened again since: that is another run, and says nothing of this one.
        await _run_row(world, noon - 60 * MIN, noon, volume=0, valve=valve)
        await _run_row(world, noon + 60 * MIN, noon + 90 * MIN, volume=0, valve=valve)
        await _valve_seen(world, valve, "open", noon + 120 * MIN)
    await _person_posts(world, _days_ago(2), depletion_mm=20.0)
    late = -30 if entered == "before_the_end" else 30
    await _entered_at(world, _days_ago(2), noon + late * MIN)
    held = [f"irrigation_run:{orphan['id']}"] if entered == "before_the_end" else []
    assert await _blocking(world) == held


@pytest.mark.parametrize("settlement", ["true", "false"])
@pytest.mark.parametrize("known_by", ["the_valve", "a_later_run"])
@pytest.mark.parametrize(
    "then", [("open", "closed"), ("closed",)], ids=["used_again", "closed_again"]
)
async def test_a_known_end_is_not_moved_by_the_next_use_of_the_valve(
    world, monkeypatch, known_by, then, settlement
):
    """The valve's own row says when it closed only until it is opened or closed again."""
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED", settlement)
    await _worker_chain(world, 8, 60.0)
    valve, over = await _valve(world), _ago(_OLD - 60)
    await _run_row(world, _ago(_OLD), None, volume=None, status="running", valve=valve)
    if known_by == "a_later_run":
        await _run_row(world, _ago(_OLD - 30), over, valve=valve)
    await _valve_seen(world, valve, "closed", over)
    assert await _blocking(world) == []
    for state in then:
        await _toggle(world, valve, state)
        newest = (await _runs(world, valve))[-1]
        new = [f"irrigation_run:{newest['id']}"] if "open" in then else []
        assert await _blocking(world) == new, "its water had ended long before"
    if new:
        assert newest["stopped_at"] > newest["started_at"] > over, "its own end, not the old one"
        await _person_posts(world, _today(), irrigation_mm=5.0)
        await _worker_day(world, _today(), irrigation=5.0)
    assert await _blocking(world) == []
    assert await world.next_decision_status() == "recorded"
    orphan = (await _runs(world, valve))[0]
    assert (orphan["status"], orphan["stopped_at"]) == ("completed", over)


async def test_the_known_ends_of_other_valves_are_left_as_they_are(world):
    """Also for a role that bypasses row-level security."""
    from types import SimpleNamespace

    from api.routers.irrigation import _end_known_runs

    used, other = await _valve(world), await _valve(world)
    for valve, tenant in ((used, world.other), (other, world.tenant)):
        await _run_row(world, _ago(90), None, status="running", valve=valve, tenant=tenant)
        await _run_row(world, _ago(60), _ago(30), valve=valve, tenant=tenant)
    await _end_known_runs(world.admin, SimpleNamespace(tenant_id=world.tenant), used)
    for valve in (used, other):
        assert (await _runs(world, valve))[0]["status"] == "running"
    await _end_known_runs(world.admin, SimpleNamespace(tenant_id=world.tenant), other)
    ended, later = await _runs(world, other)
    assert (ended["status"], ended["stopped_at"]) == ("completed", later["stopped_at"])


async def test_an_orphan_that_ended_lets_a_reading_start_the_day_again(world):
    from api import water_ledger_inputs as inputs

    valve, noon = await _valve(world), _local_noon(20)
    await _run_row(world, noon, None, volume=None, status="running", valve=valve)
    day = (world.tenant, world.field_id, _today(), "Asia/Aden")
    window, _ = await inputs._anchor_window(world.admin, day)
    assert window.why_not == "irrigation_end_unknown"
    await _valve_seen(world, valve, "closed", _local_noon(1))
    window, _ = await inputs._anchor_window(world.admin, day)
    assert (window.why_not, window.not_before) == (None, _local_noon(1))
    assert window.unbooked, "its water is in no row"
    await _valve_seen(world, valve, "closed", noon + 60 * MIN)
    window, _ = await inputs._anchor_window(world.admin, day)
    assert (window.why_not, window.not_before) == (None, None)


@pytest.mark.parametrize(
    ("first", "then", "exact"),
    [
        ({"irrigation_mm": 12.0}, {"irrigation_mm": 2.0}, False),
        ({"irrigation_mm": 2.0}, {"irrigation_mm": 12.0}, True),
        ({"rain_mm": 12.0}, {"rain_mm": 2.0}, False),
        ({"rain_mm": 2.0}, {"rain_mm": 12.0}, True),
        ({"etc_mm": 5.0}, {"etc_mm": 9.0}, False),
        ({"etc_mm": 9.0}, {"etc_mm": 5.0}, True),
    ],
)
async def test_a_day_made_drier_behind_a_skipped_day_leaves_no_upper_bound(
    world, first, then, exact
):
    """12 mm corrected to 2: the old balance is 10 mm too low, and a zero on it is not exact."""
    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(2),
    )
    await _set_day(world, _days_ago(4), **first)
    await _set_day(world, _days_ago(1), decision="auto:missing_days_consumption_estimated")
    out = await _person_posts(world, _days_ago(4), **then)
    assert out["ledger_chain_stale_from"] == _days_ago(1).isoformat()
    note = await world.admin.fetchval(
        "SELECT decision FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(1),
    )
    marks = {True: "irrigation_unknown_inherited", False: "depletion_direction_unknown"}
    assert note.endswith(f";{marks[exact]}"), note
    assert await world.next_decision_status() == "inherited_unknown"
    before = (await _balances(world))[1]
    await _worker_day(world, _today(), irrigation=before + 6.0)
    assert (await _balances(world))[0] == 0.0
    assert await world.next_decision_status() == ("recorded" if exact else "inherited_unknown")
    await _person_posts(world, _today(), depletion_mm=10.0)
    assert await world.next_decision_status() is None and await _blocking(world) == []


async def test_the_past_is_settled_up_to_a_day_that_cannot_be_and_that_day_says_so(world):
    """Under the restricted role: water nobody counted on day 3, no stored root zone on day 1."""
    from api.platform_runtime import tenant_connection
    from api.water_ledger_compute import catch_up_past_days

    await _worker_chain(world, 8, 60.0)
    await _set_day(world, _days_ago(3), irrigation_mm=4.0, irrigation_reported_by="farmer-1")
    await _set_day(world, _days_ago(1), taw_mm=None)
    for settled in ([_days_ago(3).isoformat(), _days_ago(2).isoformat()], []):  # once
        async with tenant_connection(world._user()) as conn:
            out = await catch_up_past_days(conn, field_id=world.field_id)
        assert out == settled
        found = await _balances(world)
        assert [found[ago] for ago in (4, 3, 2, 1, 0)] == [36.0, 38.0, 44.0, 54.0, 60.0]
        decision = await world.admin.fetchval(
            "SELECT decision FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            world.field_id,
            _days_ago(1),
        )
        assert decision == "auto:irrigation_unknown_inherited"  # its figure is an upper bound


async def _older_release_writes(world, day: dt.date, irrigation_mm: float):
    """A person's report as an instance without the lock of the field writes it."""
    from api.platform_runtime import tenant_connection

    async with tenant_connection(world._user()) as conn:
        await conn.execute(
            "UPDATE water_ledger SET irrigation_mm = $3, updated_at = now()"
            " WHERE field_id = $1 AND ledger_date = $2",
            world.field_id,
            day,
            irrigation_mm,
        )


async def _until_one_waits(world, task):
    """Until ``task`` is done or a connection waits for a lock another one holds."""
    waits = "SELECT count(*) FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0"
    waits += " AND datname = current_database()"
    for _ in range(200):
        if task.done() or await world.admin.fetchval(waits):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("it neither ended nor waited")


@pytest.mark.parametrize("other", ["this release", "the release before"])
async def test_two_people_correcting_one_day_do_not_miss_which_way_it_went(
    world, monkeypatch, other
):
    """One reads 2 mm and is about to write 5. Another's 12 mm must not come between the two:
    12 to 5 is drier, and the first would have called it more water. The release before, during
    a rolling update, writes without the lock of the field: the row is locked too."""
    from api.routers import water_ledger as route

    await _worker_chain(world, 8, 60.0)
    await world.admin.execute(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        _days_ago(2),
    )
    await _set_day(world, _days_ago(4), irrigation_mm=2.0)
    await _set_day(world, _days_ago(1), decision="auto:missing_days_consumption_estimated")
    # Two first entries of a tenant already wait for each other: both would write this.
    await world.wla.keep_report_times(world.admin, world.field_id)
    real, has_read, may_write = route.day_before_entry, asyncio.Event(), asyncio.Event()

    async def pauses_after_reading(conn, **kwargs):
        before = await real(conn, **kwargs)
        if not has_read.is_set():
            has_read.set()
            await may_write.wait()
        return before

    monkeypatch.setattr(route, "day_before_entry", pauses_after_reading)
    first = asyncio.create_task(_person_posts(world, _days_ago(4), irrigation_mm=5.0))
    await asyncio.wait_for(has_read.wait(), 10)
    if other == "this release":
        second = _person_posts(world, _days_ago(4), irrigation_mm=12.0)
    else:
        second = _older_release_writes(world, _days_ago(4), 12.0)
    second = asyncio.create_task(second)
    try:
        await _until_one_waits(world, second)
        assert not second.done(), "written between the first one's read and its write"
    finally:
        may_write.set()
        await asyncio.gather(first, second)
    day, after = await world.admin.fetch(
        "SELECT irrigation_mm, decision FROM water_ledger WHERE field_id = $1"
        " AND ledger_date = ANY($2::date[]) ORDER BY ledger_date",
        world.field_id,
        [_days_ago(4), _days_ago(1)],
    )
    assert day["irrigation_mm"] == 12.0
    if other == "this release":
        assert after["decision"].endswith(";irrigation_unknown_inherited"), after["decision"]


async def test_a_run_that_ends_while_the_pass_waits_for_the_field_is_in_the_day(world):
    """What the pass planned before it had the field is planned again once it has it."""
    from api.platform_runtime import tenant_connection
    from api.water_ledger_compute import lock_field_ledger

    await _worker_chain(world, 8, 60.0)
    noon = _local_noon(2)
    await _run_row(world, noon, noon + 20 * MIN, volume=4.0)
    async with tenant_connection(world._user()) as conn, conn.transaction():
        await lock_field_ledger(conn, world.field_id)
        settles = asyncio.create_task(_writes_a_days_water(world, "worker", _days_ago(2)))
        await _until_one_waits(world, settles)
        assert not settles.done(), "it wrote to a field that another writer had"
        await _run_row(world, noon + 30 * MIN, noon + 50 * MIN, volume=5.0)
    await settles
    found = await _balances(world)
    assert [found[ago] for ago in (3, 2, 1)] == [42.0, 39.0, 45.0]


#: The calls that the pass of this test makes to the database.
_PASS_STEPS = 11


@pytest.mark.parametrize("stated", ["irrigation_mm", "depletion_mm"])
@pytest.mark.parametrize("step", range(_PASS_STEPS))
async def test_what_a_person_enters_while_the_past_is_settled_stays_theirs(
    world, monkeypatch, step, stated
):
    """A valve ran 4 mm on a past day. A person states 9 mm for it, or a balance, at any step of
    the pass that settles it: before it wrote, or after it."""
    from api.platform_runtime import tenant_connection
    from api.water_ledger_compute import catch_up_past_days

    await _worker_chain(world, 8, 60.0)
    await world.wla.keep_report_times(world.admin, world.field_id)
    noon = _local_noon(4)
    await _run_row(world, noon - 30 * MIN, noon, volume=4.0)
    value, balance = (9.0, 27.0) if stated == "irrigation_mm" else (20.0, 20.0)
    calls, person, the_pass = 0, None, None

    def meets_the_person(name):
        """The pass's own connection: on its call number ``step`` the entry starts first."""
        real = getattr(asyncpg.Connection, name)

        async def wrapped(self, *args, **kwargs):
            nonlocal calls, person
            if asyncio.current_task() is the_pass:
                calls += 1
                if calls == step + 1:
                    entry = _person_posts(world, _days_ago(4), **{stated: value})
                    person = asyncio.create_task(entry)
                    await _until_one_waits(world, person)
            return await real(self, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, name, wrapped)

    async with tenant_connection(world._user()) as conn:
        meets_the_person("fetch")
        meets_the_person("execute")
        the_pass = asyncio.current_task()
        await catch_up_past_days(conn, field_id=world.field_id)
        the_pass = None
    assert person is not None, f"the pass has {calls} steps"
    assert step < _PASS_STEPS - 1 or calls == _PASS_STEPS, "a step nobody meets"
    await person
    await _writes_a_days_water(world, "worker", _days_ago(4))  # its next pass
    row = await world.admin.fetchrow(
        f"SELECT {stated} FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",  # noqa: S608
        world.field_id,
        _days_ago(4),
    )
    assert row[stated] == value
    found = await _balances(world)
    assert [found[ago] for ago in (4, 3, 2, 1)] == [balance + 6.0 * days for days in range(4)]


@pytest.mark.parametrize(
    "whose", [{"irrigation_reported_by": "farmer-1"}, {"irrigation_source": "farm_ledger"}, {}]
)
async def test_the_worker_writes_no_day_whose_water_is_someone_elses(world, whose):
    """The write itself asks, for a release that writes a day without waiting for its lock."""
    from api.water_ledger_auto import AUTO_CREATED_BY
    from api.water_ledger_compute import _DAY_WATER_SQL

    await _worker_chain(world, 4, 60.0)
    day = _days_ago(2)
    await _set_day(world, day, irrigation_mm=9.0, **whose)
    await world.admin.execute(_DAY_WATER_SQL, world.field_id, day, 4.0, AUTO_CREATED_BY)
    stored = await world.admin.fetchval(
        "SELECT irrigation_mm FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        world.field_id,
        day,
    )
    assert stored == (9.0 if whose else 4.0)


@pytest.mark.parametrize("status", ["completed", "aborted", "running"])
async def test_only_a_completed_run_is_the_water_of_a_past_day(world, status):
    """The volume of a run cut short or still running is not the water it applied."""
    from api.platform_runtime import tenant_connection
    from api.water_ledger_compute import catch_up_past_days

    await _worker_chain(world, 8, 60.0)
    noon = _local_noon(2)
    await _run_row(
        world,
        noon,
        None if status == "running" else noon + 20 * MIN,
        volume=5.0,
        status=status,
    )
    async with tenant_connection(world._user()) as conn:
        await catch_up_past_days(conn, field_id=world.field_id)
    counted = 5.0 if status == "completed" else 0.0
    found = await _balances(world)
    assert [found[ago] for ago in (3, 2, 1)] == [42.0, 48.0 - counted, 54.0 - counted]


async def _writes_a_days_water(world, what: str, day: dt.date):
    """One writer of a past day's water, in a transaction of its own."""
    from api.platform_runtime import tenant_connection
    from api.water_ledger_compute import catch_up_past_days, project_farm_water_to_ledger

    if what == "balance":
        return await _person_posts(world, day, depletion_mm=20.0)
    if what == "report":
        return await _person_posts(world, day, irrigation_mm=4.0)
    async with tenant_connection(world._user()) as conn:
        if what == "worker":
            return await catch_up_past_days(conn, field_id=world.field_id)
        if what == "farm record":
            return await project_farm_water_to_ledger(
                conn,
                tenant_id=str(world.tenant),
                field_id=world.field_id,
                record_date=day,
                reporter="farmer",
                auto_created_by="water-balance-auto",
            )
        return await world.rt.book_verified_irrigation(
            conn,
            field_id=world.field_id,
            observed_at=_local_noon((_today() - day).days),
            gross_depth_mm=5.0,
            reporter="as_applied:x",
        )


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # (who, days ago): each writes its own day, and goes on into the other's.
        (("balance", 3), ("report", 2)),
        (("balance", 3), ("booking", 2)),
        (("farm record", 2), ("balance", 3)),
        (("report", 2), ("worker", 3)),
    ],
)
async def test_two_writers_of_nearby_days_do_not_wait_for_each_other(
    world, monkeypatch, first, second
):
    """A balance goes on into the days after its own, a report also reads the day before. Each
    held its day and waited for the other's: PostgreSQL ended one, and its author got a 503."""
    from api.routers import water_ledger as route

    await _worker_chain(world, 8, 60.0)
    # Two first entries of a tenant already wait for each other: both would write this.
    await world.wla.keep_report_times(world.admin, world.field_id)
    if second[0] == "worker":  # something to settle
        await _set_day(world, _days_ago(3), irrigation_mm=7.0, irrigation_reported_by="farmer-1")
    if first[0] == "farm record":
        await _farm_record(world, _days_ago(2), _local_noon(2))
    wrote, waits = (
        [],
        (
            "SELECT count(*) FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0"
            " AND datname = current_database()"
        ),
    )

    def meets_the_other(module, name):
        goes_on = getattr(module, name)

        async def wrapped(*args, **kwargs):
            wrote.append(name)
            for _ in range(200):
                if len(wrote) == 2 or await world.admin.fetchval(waits):
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("the other one neither wrote nor waited")
            return await goes_on(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapped)

    meets_the_other(route, "carry_entry")
    meets_the_other(world.rt, "_recompute_past_chain")
    tasks = [asyncio.create_task(_writes_a_days_water(world, first[0], _days_ago(first[1])))]
    while not wrote and not tasks[0].done():
        await asyncio.sleep(0.02)
    tasks.append(asyncio.create_task(_writes_a_days_water(world, second[0], _days_ago(second[1]))))
    done = await asyncio.gather(*tasks, return_exceptions=True)
    assert not [out for out in done if isinstance(out, BaseException)], done
    # Each balance is the one its figures give on the day before: neither missed the other.
    rows = await world.admin.fetch(
        "SELECT ledger_date, depletion_mm, COALESCE(irrigation_mm, 0) AS mm FROM water_ledger"
        " WHERE field_id = $1 AND ledger_date BETWEEN $2 AND $3 ORDER BY ledger_date",
        world.field_id,
        _days_ago(3),
        _days_ago(1),
    )
    assert rows[1]["mm"] > 0
    assert rows[0]["depletion_mm"] == (20.0 if "balance" in (first[0], second[0]) else 35.0)
    for before, row in zip(rows, rows[1:], strict=False):
        gives = max(before["depletion_mm"] + 6.0 - row["mm"], 0.0)
        assert row["depletion_mm"] == pytest.approx(gives, abs=0.02)
