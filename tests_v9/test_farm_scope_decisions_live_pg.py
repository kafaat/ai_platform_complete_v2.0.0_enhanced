"""F180-N06 (ADR-0053): manual irrigation and decisions follow the caller's farm grants (live PG).

With ``SAHOOL_FARM_SCOPE_ENFORCE`` on, a manager granted only farm A could list, approve and
verify manual irrigation on farm B of the same tenant, record a decision on its field and see its
pending decision in the review queue: those tables carry tenant RLS only. Proven here through the
real FastAPI app (httpx ASGI, platform-minted JWTs) on a migrated PostgreSQL, the pool running as a
NOSUPERUSER NOBYPASSRLS role, and a real decision-service on its own throwaway database:

* every step, by a manager granted farm A, on a field of farm B, of no farm and of farm A, by a
  manager with no grant, and by the owner, with nothing written by a refusal in either database;
* a grant revoked between the list and the approval, and a field moved to the other farm while its
  approval waits, are both refused; a field that moves while decision-service writes takes the
  written row with it, and the next step is refused;
* no request holds a platform connection while it waits for another one or for decision-service:
  more writers than the pool has connections all finish, and other reads are not delayed;
* with the flag off every one of those steps is answered as before.

Seeded with ``TEST_DATABASE_ADMIN_URL`` (rows of a random tenant). ``FARM_SCOPE_DECISIONS_``
``CERTIFICATION_REQUIRED=1`` turns a missing dependency or database into a failure; without it
every case is a declared skip that says why.
"""

from __future__ import annotations

import asyncio
import contextvars
import importlib
import importlib.util
import json
import os
import re
import sys
import time
import traceback
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Switch read before any import (certification-switch-before-importorskip).
_CERTIFICATION_REQUIRED = os.getenv("FARM_SCOPE_DECISIONS_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")
httpx = _require("httpx")
_require("fastapi")

DSN = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", "")
if _CERTIFICATION_REQUIRED and not (DSN and ADMIN_DSN):
    raise RuntimeError(
        "FARM_SCOPE_DECISIONS_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL and "
        "TEST_DATABASE_ADMIN_URL"
    )
pytestmark.append(
    pytest.mark.skipif(
        not (DSN and ADMIN_DSN),
        reason="declared skip (not a pass): needs TEST_DATABASE_URL and TEST_DATABASE_ADMIN_URL",
    )
)

from tests_v9.test_irrigation_measured_evidence_journey_live_pg import (  # noqa: E402, F401
    TOKEN,
    _Farm,
    decision_service,
)
from tests_v9.test_server_farm_scope_live_pg import RING, WINDOW  # noqa: E402

PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
MANUAL = "/api/v1/irrigation/engineering/manual-executions"
MIN, HOUR = timedelta(minutes=1), timedelta(hours=1)
POOL = 4  # connections of the platform's pool
NO_RUN = (404, "MANUAL_EXECUTION_NOT_FOUND")
NO_PLAN = (404, "AUTHORITATIVE_MANUAL_IRRIGATION_PLAN_NOT_FOUND")
NO_DECISION = (404, "decision not found")
NO_FIELD = (404, "field_not_found")
NO_FARM = (403, "farm_access_denied")
# What a caller with no grant on the farm could change or uncover, in the platform's database.
WRITTEN = (
    "decision_record",
    "outcome_record",
    "dispatch_decisions",
    "execution_ledger",
    "irrigation_manual_executions",
    "irrigation_manual_execution_sources",
    "irrigation_manual_execution_events",
    "irrigation_resource_reservations",
    "events",
)
STRICT = {
    name: "true"
    for name in (
        "DECISION_SERVICE_SOR_ENABLED",
        "DECISION_SERVICE_MIGRATIONS_VERIFIED",
        "DECISION_SERVICE_BACKFILL_VERIFIED",
        "DECISION_SERVICE_TENANT_ISOLATION_VERIFIED",
        "DECISION_SERVICE_OUTBOX_VERIFIED",
        "DECISION_SERVICE_STAGING_CUTOVER_APPROVED",
        "DECISION_SERVICE_PRODUCTION_CUTOVER_APPROVED",
    )
} | {"SAHOOL_DECISION_WRITE_MODE": "decision_service_sor"}


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main

    return main


@pytest.fixture(scope="module")
def decisions(request):
    """The real decision-service's URL; it verifies the platform's own access tokens."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("JWT_SECRET", _platform().JWT_SECRET)
        yield request.getfixturevalue("decision_service")


_HELD = contextvars.ContextVar("pool_connections_held", default=0)


def _watch_pool(mp) -> list[str]:
    """Where a request asked the (real) pool for a connection while it held one already."""
    nested, pool = [], asyncpg.pool.Pool
    acquire, release = pool._acquire, pool.release

    async def acquired(self, timeout):
        if _HELD.get():
            nested.append("".join(traceback.format_stack(limit=8)))
        connection = await acquire(self, timeout)
        _HELD.set(_HELD.get() + 1)
        return connection

    async def released(self, connection, **kwargs):
        _HELD.set(_HELD.get() - 1)
        return await release(self, connection, **kwargs)

    mp.setattr(pool, "_acquire", acquired)
    mp.setattr(pool, "release", released)
    return nested


def _code(response) -> tuple[int, str | None]:
    detail = response.json().get("detail") if response.status_code >= 400 else None
    if isinstance(detail, dict):
        detail = detail.get("reason_code") or detail.get("code") or detail.get("detail")
    return response.status_code, detail


class World:
    """One tenant, farms A and B, a field on each and one on no farm; four people."""

    def __init__(self, monkeypatch, flag, decision_url, strict):
        self.mp, self.flag, self.decision_url, self.strict = monkeypatch, flag, decision_url, strict
        self.tag, self.tenant = uuid.uuid4().hex[:8], str(uuid.uuid4())
        self.farm = {k: f"fd-{k}-{self.tag}" for k in ("a", "b")}
        self.field = {k: f"fd-f{k}-{self.tag}" for k in ("a", "b", "none")}

    async def __aenter__(self):
        main = _platform()
        from api import farm_scope
        from core.canonical_schemas import UserRole, UserSchema

        self.mp.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)
        self.mp.setattr(farm_scope, "_present", False)
        self.mp.delenv("REDIS_URL", raising=False)
        self.mp.delenv(farm_scope.FLAG, raising=False)
        if self.flag:
            self.mp.setenv(farm_scope.FLAG, self.flag)
        self.mp.setenv("SAHOOL_ENV", "development")
        self.mp.setenv("SAHOOL_DECISION_DISPATCH", "1")
        self.mp.setenv("DECISION_SERVICE_URL", self.decision_url or "http://127.0.0.1:1")
        self.mp.setenv("DECISION_SERVICE_TOKEN", TOKEN)
        for name, value in STRICT.items():
            self.mp.setenv(name, value) if self.strict else self.mp.delenv(name, raising=False)
        self.admin = await asyncpg.connect(ADMIN_DSN)
        self.nested = _watch_pool(self.mp)
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=POOL)
        assert await self.pool.fetchval(
            "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
        ), "TEST_DATABASE_URL must be a NOBYPASSRLS role, or scope is not measured"
        self.mp.setattr(main, "_DB_POOL", self.pool)
        for farm in self.farm.values():
            await self.admin.execute(
                "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
                farm,
                self.tenant,
            )
        for key, field in self.field.items():
            await self.admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, farm_id) VALUES ($1,$1,$2::uuid,$3)",
                field,
                self.tenant,
                self.farm.get(key),
            )
        self.headers, self.sub = {}, {}
        for name, role in (
            ("a", "manager"),  # granted farm A
            ("a2", "manager"),  # a second one, for the steps that need another person
            ("nobody", "manager"),  # no grant at all
            ("owner", "owner"),
            ("owner2", "owner"),
        ):
            self.sub[name] = f"{name}-{self.tag}"
            user = UserSchema(
                user_id=self.sub[name], tenant_id=self.tenant, role=UserRole(role), name_ar="م"
            )
            self.headers[name] = {"Authorization": f"Bearer {main.create_token(user)}"}
        for name in ("a", "a2"):
            await self.grant(name, "a")
        self.platform = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://platform",
        )
        return self

    async def __aexit__(self, *exc):
        await self.platform.aclose()
        try:
            await asyncio.wait_for(self.pool.close(), 10)
        except TimeoutError:  # requests that wait for each other's connection never give theirs
            self.pool.terminate()
        await self.admin.close()

    async def grant(self, who, farm, active=True):
        await self.admin.execute(
            "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, is_active, granted_by)"
            " VALUES ($1::uuid, $2, $3, $4, 'test:f180-n06') ON CONFLICT (tenant_id, user_id,"
            " farm_id) DO UPDATE SET is_active = EXCLUDED.is_active",
            self.tenant,
            self.sub[who],
            self.farm[farm],
            active,
        )

    async def ask(self, who, method, path, body=None, **params):
        return await self.platform.request(
            method, path, json=body, params=params or None, headers=self.headers[who]
        )

    async def ok(self, who, method, path, body=None, **params):
        response = await self.ask(who, method, path, body, **params)
        assert response.status_code == 200, (who, path, response.status_code, response.text[:500])
        return response.json()

    async def written(self) -> dict:
        """What both databases hold for the tenant (the row count and a digest of every row)."""
        out = {
            table: tuple(
                await self.admin.fetchrow(
                    f"SELECT count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), ''))"
                    f" FROM {table} t WHERE tenant_id::text = $1",
                    self.tenant,
                )
            )
            for table in WRITTEN
        }
        if self.decision_url:
            decisions = await self.service("GET", "/v1/decisions", limit=200)
            out["decision-service"] = sorted(
                (d["decision_id"], d.get("review_state") or "") for d in decisions["decisions"]
            )
        return out

    async def refused(self, who, answer, method, path, body=None, **params):
        """``answer``, and nothing written anywhere."""
        before = await self.written()
        response = await self.ask(who, method, path, body, **params)
        assert _code(response) == answer, (who, path, response.text[:500])
        assert await self.written() == before, (who, path)

    async def service(self, method, path, body=None, **params):
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.request(
                method,
                self.decision_url + path,
                json=body,
                params=params or None,
                headers={"Authorization": f"Bearer {TOKEN}", "X-Tenant-Id": self.tenant},
            )
        assert response.status_code == 200, (path, response.status_code, response.text[:500])
        return response.json()

    async def candidate(self, key, decision_type="irrigation") -> dict:
        """A pending decision on the field, in decision-service."""
        lineage = uuid.uuid4().hex
        value = {
            "candidate_lineage_id": lineage,
            "recommendation": {"should_irrigate": True, "target_refill_mm": 10.0},
        }
        stored = await self.service(
            "POST",
            "/v1/decisions/record",
            {
                "field_id": self.field.get(key),
                "decision_type": decision_type,
                "stage": "candidate",
                "decision_value": value,
                "created_by": "planner",
            },
        )
        return {
            "decision_id": stored["decision_id"],
            "candidate_lineage_id": lineage,
            "decision_value_digest": stored["decision_value_digest"],
        }

    def review(self, candidate, action="approve") -> tuple[str, str, dict]:
        body = {
            "action": action,
            "reason": "seen",
            "candidate_lineage_id": candidate["candidate_lineage_id"],
            "decision_value_digest": candidate["decision_value_digest"],
            "idempotency_key": f"r-{candidate['decision_id']}",
            "policy_version": "p1",
        }
        return "POST", f"/api/v1/decisions/{candidate['decision_id']}/review", body

    def plan(self, candidate, review_id, field, operation="manual_irrigation", **more):
        now = datetime.now(UTC)
        body = {
            "review_id": review_id,
            "candidate_lineage_id": candidate["candidate_lineage_id"],
            "operation_type": operation,
            "planned_start": (now - 20 * MIN).isoformat(),
            "planned_end": (now + 5 * HOUR).isoformat(),
            "constraints": {
                "field_id": field,
                "season_id": f"s-{field}",
                "system_id": "sys-1",
                "target_depth_mm": 10.0,
                "target_volume_m3": 100.0,
                "water_truth_digest": "e" * 64,
            },
            "idempotency_key": f"p-{candidate['decision_id']}",
            **more,
        }
        return "POST", f"/api/v1/decisions/{candidate['decision_id']}/execution-plan", body

    async def stored_plan(self, key) -> str:
        """An approved manual plan on the field, as the plan route stores it."""
        plan = f"xplan-{uuid.uuid4().hex}"
        now = datetime.now(UTC)
        await self.admin.execute(
            """INSERT INTO irrigation_manual_execution_sources (tenant_id, execution_plan_id,
                   decision_id, review_id, candidate_lineage_id, field_id, season_id, system_id,
                   target_depth_mm, target_volume_m3, valid_from, valid_until, water_truth_digest,
                   plan_digest, source_payload, created_by)
               VALUES ($1::uuid,$2,$3,'rev','lin',$4,'s','sys-1',10,100,$5,$6,$7,$8,'{}','planner')""",
            self.tenant,
            plan,
            f"dec-{plan}"[:40],
            self.field[key],
            now - 20 * MIN,
            now + 5 * HOUR,
            "e" * 64,
            uuid.uuid4().hex * 2,
        )
        from api.routers import irrigation_engineering as route

        owner = route.get_execution_plan_state

        async def state(plan_id, *, tenant_id=None):
            """decision-service was never told of this plan; its decision cites no advice."""
            if plan_id == plan:
                return {"advice_check": {"refusal": None, "question": None}}
            return await owner(plan_id, tenant_id=tenant_id)

        self.mp.setattr(route, "get_execution_plan_state", state)
        return plan

    async def run(self, who, key) -> str:
        plan = await self.stored_plan(key)
        body = {"execution_plan_id": plan, "mode": "manual_measured", "idempotency_key": plan}
        return (await self.ok(who, "POST", MANUAL, body))["execution_id"]

    async def state(self, run) -> str:
        return await self.admin.fetchval(
            "SELECT state FROM irrigation_manual_executions WHERE execution_id = $1::uuid", run
        )


def _run(monkeypatch, flag, case, decision_url=None, strict=False):
    async def body():
        async with World(monkeypatch, flag, decision_url, strict) as world:
            await case(world)
            assert not world.nested, world.nested[0]

    asyncio.run(body())


def confirmation() -> dict:
    now = datetime.now(UTC)
    return {
        "confirmation": {
            "started_at": (now - 3 * MIN).isoformat(),
            "stopped_at": (now - MIN).isoformat(),
            "completion_ratio": 1,
            "meter_start_m3": 500,
            "meter_end_m3": 600,
            "evidence_digests": ["a" * 64],
        }
    }


def verification(digest) -> dict:
    return {
        "verification": {
            "as_applied_digest": digest,
            "reviewer_id": "set-by-the-server",
            "reviewed_at": datetime.now(UTC).isoformat(),
            "evidence_digests": ["a" * 64],
            "volume_verified": True,
            "timing_verified": True,
            "field_verified": True,
        }
    }


# ── manual irrigation ────────────────────────────────────────────────────────────────────────
async def _irrigate(w: World, key: str, *, by: str, checker: str, refused=()) -> None:
    """The whole life of a manual irrigation on the field: decision, review, plan, run, book.

    Before each step every one of ``refused`` (a person and what the step answers a run or a
    decision that does not exist, or None for that answer) tries it, and nothing is written.
    """

    async def step(person, method, path, body, missing):
        for other, answer in refused:
            await w.refused(other, answer or missing, method, path, body)
        return await w.ok(person, method, path, body)

    field = w.field[key]
    candidate = await w.candidate(key)
    review = await step(checker, *w.review(candidate), NO_DECISION)
    plan = await step(by, *w.plan(candidate, review["review_id"], field), NO_DECISION)
    body = {
        "execution_plan_id": plan["execution_plan_id"],
        "mode": "manual_measured",
        "idempotency_key": plan["execution_plan_id"],
    }
    run = (await step(by, "POST", MANUAL, body, NO_PLAN))["execution_id"]
    path = f"{MANUAL}/{run}"
    for state in ("approved", "started", "stopped"):
        await step(by, "POST", f"{path}/transition", {"target_state": state}, NO_RUN)
    confirmed = await step(by, "POST", f"{path}/confirm", confirmation(), NO_RUN)
    body = verification(confirmed["as_applied_digest"])
    await step(checker, "POST", f"{path}/verify", body, NO_RUN)
    assert await w.state(run) == "verified"
    for other, answer in refused:
        await w.refused(other, answer or NO_RUN, "POST", f"{path}/reconcile")
    # No water ledger is seeded: the booking itself is refused, as for the owner before.
    booked = await w.ask(by, "POST", f"{path}/reconcile")
    assert booked.status_code == 409 and _code(booked) != NO_RUN, booked.text[:300]


def test_manual_irrigation_on_another_farm_is_not_found_at_every_step(monkeypatch, decisions):
    async def case(w):
        await _irrigate(
            w,
            "b",
            by="owner",
            checker="owner2",
            refused=(("a", None), ("nobody", None)),
        )
        # The owner's run on B is in the owner's list only; A's manager gets an empty list, as for
        # a field that does not exist.
        assert len(await w.ok("owner", "GET", MANUAL, field_id=w.field["b"])) == 1
        for who in ("a", "nobody"):
            assert await w.ok(who, "GET", MANUAL, field_id=w.field["b"]) == []
        assert await w.ok("a", "GET", MANUAL, field_id="no-such-field") == []

    _run(monkeypatch, "on", case, decisions)


def test_manual_irrigation_on_the_granted_farm_works(monkeypatch, decisions):
    async def case(w):
        await _irrigate(w, "a", by="a", checker="a2", refused=(("nobody", None),))
        assert len(await w.ok("a", "GET", MANUAL, field_id=w.field["a"])) == 1

    _run(monkeypatch, "on", case, decisions)


def test_manual_irrigation_on_a_field_with_no_farm_is_the_owners_to_write(monkeypatch, decisions):
    async def case(w):
        await _irrigate(w, "none", by="owner", checker="owner2", refused=(("a", NO_FARM),))
        assert len(await w.ok("a", "GET", MANUAL, field_id=w.field["none"])) == 1  # readable

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("key", ["a", "b", "none"])
def test_with_the_flag_off_a_manager_without_a_grant_irrigates_as_before(
    monkeypatch, decisions, key
):
    async def case(w):
        await _irrigate(w, key, by="nobody", checker="a")
        assert len(await w.ok("a2", "GET", MANUAL, field_id=w.field[key])) == 1

    _run(monkeypatch, None, case, decisions)


def test_a_run_whose_field_is_gone_is_the_owners(monkeypatch):
    async def case(w):
        run = await w.run("owner", "a")
        await w.admin.execute("DELETE FROM fields WHERE field_id = $1", w.field["a"])
        assert await w.ok("a", "GET", MANUAL, field_id=w.field["a"]) == []
        assert len(await w.ok("owner", "GET", MANUAL, field_id=w.field["a"])) == 1
        path = f"{MANUAL}/{run}/transition"
        await w.refused("a", NO_RUN, "POST", path, {"target_state": "approved"})
        await w.ok("owner", "POST", path, {"target_state": "approved"})

    _run(monkeypatch, "on", case)


def test_a_stored_booking_is_replayed_on_a_granted_farm_only(monkeypatch):
    async def case(w):
        for key, answer in (("b", NO_RUN), ("none", NO_FARM), ("a", None)):
            run = await w.run("owner", key)
            await w.admin.execute(
                "INSERT INTO irrigation_manual_ledger_reconciliations (tenant_id, execution_id,"
                " field_id, season_id, ledger_date, applied_depth_mm, applied_volume_m3,"
                " as_applied_digest, verification_digest, ledger_event_digest, payload,"
                " reconciled_by) VALUES ($1::uuid, $2::uuid, $3, 's', current_date, 1, 1, $4, $4,"
                " $4, $5::jsonb, 'owner')",
                w.tenant,
                run,
                w.field[key],
                uuid.uuid4().hex * 2,
                json.dumps({"field_id": w.field[key]}),
            )
            path = f"{MANUAL}/{run}/reconcile"
            if answer:
                await w.refused("a", answer, "POST", path)
            else:
                assert (await w.ok("a", "POST", path))["idempotent_replay"]
            assert (await w.ok("owner", "POST", path))["idempotent_replay"]

    _run(monkeypatch, "on", case)


# ── between the list and the write ───────────────────────────────────────────────────────────
def test_a_grant_revoked_between_the_list_and_the_approval_stops_it(monkeypatch, decisions):
    async def case(w):
        run, candidate = await w.run("a", "a"), await w.candidate("a")
        assert len(await w.ok("a", "GET", MANUAL, field_id=w.field["a"])) == 1
        assert (await w.ok("a", "GET", "/api/v1/decisions/review-queue"))["count"] == 1
        await w.grant("a", "a", active=False)
        path = f"{MANUAL}/{run}/transition"
        await w.refused("a", NO_RUN, "POST", path, {"target_state": "approved"})
        await w.refused("a", NO_DECISION, *w.review(candidate))
        await w.ok("a2", "POST", path, {"target_state": "approved"})
        await w.ok("a2", *w.review(candidate))

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("what", ["run", "decision"])
def test_a_field_that_moves_while_its_approval_waits_takes_the_approval_with_it(
    monkeypatch, decisions, what
):
    async def case(w):
        if what == "run":
            run = await w.run("a", "a")
            call = ("POST", f"{MANUAL}/{run}/transition", {"target_state": "approved"})
            missing = NO_RUN
        else:
            call, missing = w.review(await w.candidate("a")), NO_DECISION
        before = await w.written()
        async with w.admin.transaction():
            await w.admin.execute(
                "UPDATE fields SET farm_id = $2 WHERE field_id = $1", w.field["a"], w.farm["b"]
            )
            approval = asyncio.create_task(w.ask("a", *call))
            await asyncio.sleep(0.8)
            assert not approval.done(), "the approval did not wait for the field"
        assert _code(await approval) == missing
        assert await w.written() == before

    _run(monkeypatch, "on", case, decisions)


def test_two_people_changing_one_run_follow_each_other(monkeypatch, decisions):
    async def case(w):
        run = await w.run("a", "a")
        async with w.admin.transaction():
            await w.admin.execute(
                "UPDATE irrigation_manual_executions SET state = 'cancelled'"
                " WHERE execution_id = $1::uuid",
                run,
            )
            approval = asyncio.create_task(
                w.ask("a2", "POST", f"{MANUAL}/{run}/transition", {"target_state": "approved"})
            )
            await asyncio.sleep(0.8)
            assert not approval.done(), "the approval did not wait for the run"
        assert (await approval).status_code == 409
        assert await w.state(run) == "cancelled"

    _run(monkeypatch, "on", case, decisions)


def test_an_edit_of_the_field_that_stays_open_is_a_503_and_nothing_is_approved(
    monkeypatch, decisions
):
    async def case(w):
        candidate = await w.candidate("a")
        before = await w.written()
        async with w.admin.transaction():
            await w.admin.execute("UPDATE fields SET name = 'x' WHERE field_id = $1", w.field["a"])
            busy = await w.ask("a", *w.review(candidate))
            assert busy.status_code == 503 and busy.headers.get("Retry-After"), busy.text
        assert await w.written() == before
        await w.ok("a", *w.review(candidate))

    _run(monkeypatch, "on", case, decisions)


async def _move(w, key="a", to="b"):
    async with w.admin.transaction():
        await w.admin.execute("SET LOCAL lock_timeout = '2s'")
        await w.admin.execute(
            "UPDATE fields SET farm_id = $2 WHERE field_id = $1", w.field[key], w.farm[to]
        )


def test_a_field_that_moves_while_decision_service_answers_takes_the_decision_with_it(
    monkeypatch, decisions
):
    """The approval stands, as one made just before the move; no later step follows from it."""

    async def case(w):
        from api.routers import decision_review as route

        real, held = route.ds_review_decision, []

        async def review(*args, **kwargs):
            held.append(w.pool.get_size() - w.pool.get_idle_size())
            await _move(w)  # nothing keeps the field
            return await real(*args, **kwargs)

        monkeypatch.setattr(route, "ds_review_decision", review)
        candidate = await w.candidate("a")
        approved = await w.ok("a", *w.review(candidate))
        assert held == [0]  # no platform connection while the service is asked
        plan = w.plan(candidate, approved["review_id"], w.field["a"])
        await w.refused("a", NO_DECISION, *plan)
        assert (await w.ok("a", "GET", "/api/v1/decisions/review-queue"))["count"] == 0
        await w.ok("owner2", *plan)

    _run(monkeypatch, "on", case, decisions)


def test_a_plan_whose_field_moves_meanwhile_is_no_source_of_a_manual_run(monkeypatch, decisions):
    async def case(w):
        from api import decision_service_client as client

        real = client.create_execution_plan

        async def create(*args, **kwargs):
            stored = await real(*args, **kwargs)
            await _move(w)
            return stored

        monkeypatch.setattr(client, "create_execution_plan", create)
        candidate = await w.candidate("a")
        review = await w.ok("a2", *w.review(candidate))
        plan = w.plan(candidate, review["review_id"], w.field["a"])
        assert _code(await w.ask("a", *plan)) == NO_FIELD
        count = (
            "SELECT count(*) FROM irrigation_manual_execution_sources WHERE tenant_id = $1::uuid"
        )
        assert await w.admin.fetchval(count, w.tenant) == 0
        # The same request again, by someone who may: decision-service replays its plan.
        monkeypatch.setattr(client, "create_execution_plan", real)
        await w.ok("owner", *plan)
        assert await w.admin.fetchval(count, w.tenant) == 1

    _run(monkeypatch, "on", case, decisions)


# ── a request holds one platform connection, and none across a call ──────────────────────────
async def _advice(w, key) -> str:
    """The receipt of advice about the field, as the owner route stores it."""
    from api.persisted_canonical_repositories import field_material_digest

    digest = await field_material_digest(w.admin, tenant_id=w.tenant, field_id=w.field[key])
    return str(
        await w.admin.fetchval(
            "INSERT INTO events (event_type, entity_type, entity_id, tenant_id, actor_id, payload,"
            " payload_hash, source) VALUES ('ai.suggestion.generated', 'field', $1, $2::uuid,"
            " 'service:ai_agronomist', $3::jsonb, $4, 'web') RETURNING event_id",
            w.field[key],
            w.tenant,
            json.dumps(
                {
                    "field_id": w.field[key],
                    "runtime": "ai_agronomist",
                    "field_material_digest": digest,
                }
            ),
            "c" * 64,
        )
    )


async def _gdd(*, daily_t_min, daily_t_max, base_c, upper_cutoff_c, method, **_):
    """The weather engine's answer (that service does not run here)."""
    daily = [round((a + b) / 2 - base_c, 3) for a, b in zip(daily_t_min, daily_t_max, strict=True)]
    thresholds = {"base_c": base_c, "upper_cutoff_c": upper_cutoff_c, "method": method}
    return {
        "product": "gdd",
        "calculation_version": "gdd/daily/1.0.0",
        "daily_gdd": daily,
        "accumulated_gdd": round(sum(daily), 3),
        "thresholds_used": thresholds,
        "valid_period": {"days": len(daily)},
        "limitations": [],
        "derived_from": "canonical_daily_weather_series",
        "gdd_lineage_id": "gddseq/live",
        "contributing_state_ids": [f"snap-{i}" for i in range(len(daily))],
        "series_quality_status": "validated",
    }


def _twin(w, key, **more) -> tuple[str, str, dict]:
    day = {"t_min_c": 12.0, "t_max_c": 26.0, "et0_mm": 5.0}
    body = {"field_id": w.field[key], "season_id": "s-1", "crop": "wheat", "stage": "mid",
            "forecast": [day, day], "ndvi": 0.6, "spectral_product_ids": ["sp-1"],
            "soil": {"texture": "loam"}, "submit": True, **more}  # fmt: skip
    return "POST", "/api/v1/crop-twin/decision-candidate", body


def _open_twin(monkeypatch):
    from api.routers import crop_twin

    monkeypatch.setenv("CROP_TWIN_DIRECT_DECISION_ENABLED", "1")
    monkeypatch.setattr(crop_twin, "get_gdd_product", _gdd)


async def _reads(w, busy) -> tuple[int, float]:
    """An unrelated read again and again while ``busy`` is not done: how many, and the slowest."""
    count, slowest = 0, 0.0
    while not busy.done():
        started = time.monotonic()
        await asyncio.wait_for(w.ok("nobody", "GET", MANUAL, field_id=w.field["none"]), 5)
        count, slowest = count + 1, max(slowest, time.monotonic() - started)
        await asyncio.sleep(0.02)
    return count, slowest


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_more_candidates_with_a_receipt_than_connections_are_all_stored(
    monkeypatch, decisions, flag
):
    async def case(w):
        _open_twin(monkeypatch)
        receipt = await _advice(w, "a")
        bodies = [
            _twin(w, "a", advice_receipt_id=receipt, season_id=f"s-{i}") for i in range(3 * POOL)
        ]
        busy = asyncio.gather(*(w.ok("a", *body) for body in bodies))
        reads = asyncio.create_task(_reads(w, busy))
        await asyncio.wait_for(busy, 25)
        count, slowest = await reads
        assert count and slowest < 4, (count, slowest)
        stored = (await w.service("GET", "/v1/decisions", limit=200))["decisions"]
        assert len(stored) == len(bodies)
        print(f"12 candidates, pool {POOL}: {count} reads, slowest {slowest:.3f} s")

    _run(monkeypatch, flag, case, decisions)


def test_approvals_on_a_slow_decision_service_do_not_delay_a_read(monkeypatch, decisions):
    async def case(w):
        from api.routers import decision_review as route

        real = route.ds_review_decision

        async def review(*args, **kwargs):
            await asyncio.sleep(3)
            return await real(*args, **kwargs)

        monkeypatch.setattr(route, "ds_review_decision", review)
        candidates = [await w.candidate("a") for _ in range(3 * POOL)]
        started = time.monotonic()
        busy = asyncio.gather(*(w.ok("a", *w.review(c)) for c in candidates))
        reads = asyncio.create_task(_reads(w, busy))
        await busy
        took = time.monotonic() - started
        count, slowest = await reads
        # Held across the call: three rounds of 3 s, and a read waits for the end of one.
        assert slowest < 2.5 and took < 8, (count, slowest, took)
        print(f"12 approvals of 3 s: {took:.2f} s, {count} reads, slowest {slowest:.3f} s")

    _run(monkeypatch, "on", case, decisions)


def test_a_crop_twin_candidate_is_stored_for_a_granted_farm_only(monkeypatch, decisions):
    async def case(w):
        _open_twin(monkeypatch)
        await w.refused("a", NO_FIELD, *_twin(w, "b"))
        await w.refused("a", NO_FARM, *_twin(w, "none"))
        await w.refused("nobody", NO_FIELD, *_twin(w, "a"))
        await w.ok("a", *_twin(w, "b", submit=False))  # a preview of the caller's own inputs
        await w.ok("a", *_twin(w, "a"))
        await w.ok("owner", *_twin(w, "b"))

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_an_mpc_candidate_is_sent_for_a_granted_farm_only(monkeypatch, flag):
    """The water facts and the last call are written by hand; fields, grants and check are real."""

    async def case(w):
        from api.canonical_water_state import CanonicalWaterState
        from api.routers import irrigation_mpc as route

        sent = []

        async def water(_user, field_id, _days):
            forecast = [
                {"date": f"2026-07-{13 + i}", "et0_mm": 7.0, "kc": 1.1, "rain_mm": 0.0}
                for i in range(5)
            ]
            return CanonicalWaterState(
                schema_version="sahool.canonical_water_state.v1", tenant_id=w.tenant,
                field_id=field_id, season_id="s1", crop="wheat", growth_stage="flowering",
                depletion_mm=45.0, depletion_confidence=0.9, ledger_date="2026-07-13",
                ledger_age_hours=3.0, taw_mm=100.0, raw_fraction=0.5, raw_mm=50.0,
                root_depth_m=0.9, soil_texture="governed_hydraulic_profile", forecast=forecast,
                evidence={}, quality_status="verified", operational_eligible=True, limitations=[],
                water_state_digest="a" * 64, weather_snapshot_digest="b" * 64,
                soil_profile_digest="c" * 64, season_state_digest="d" * 64,
            )  # fmt: skip

        async def emit(decision, **_kwargs):
            sent.append(decision.field_id)
            return {"status": "candidate_created"}

        monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "1")
        monkeypatch.setattr(route, "_source_canonical_water", water)
        monkeypatch.setattr(route, "emit_mpc_candidate", emit)

        def ask(key):
            path = f"/api/v1/fields/{w.field[key]}/irrigation/mpc/recommendation"
            return "POST", path, {"horizon_days": 5, "submit": True}

        if flag:
            await w.refused("a", NO_FARM, *ask("none"))
            hidden = await w.ok("a", *ask("b"))
            assert hidden["reason"] == "field_not_owned" and sent == []
        else:
            await w.ok("nobody", *ask("none"))
            assert sent == [w.field["none"]]
        assert (await w.ok("a", *ask("a")))["emit"]["status"] == "candidate_created"
        assert sent[-1] == w.field["a"]

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_a_kept_irrigation_plan_is_a_decision_on_its_field(monkeypatch, flag):
    """The plan keeps the field only when it cites that field's advice."""

    async def case(w):
        monkeypatch.setenv("SAHOOL_AUTO_PERSIST_DECISIONS", "1")

        async def ask(key):
            body = {"field_id": w.field[key], "forecast": [{"et0_mm": 5.0, "kc": 1.0}],
                    "soil_texture": "loam", "advice_receipt_id": await _advice(w, key)}  # fmt: skip
            return "POST", "/api/v1/irrigation-plan", body

        if flag:
            await w.refused("a", NO_FARM, *await ask("none"))
            hidden = await w.ask("a", *await ask("b"))
            assert hidden.status_code in (403, 404), hidden.text
        else:
            assert (await w.ok("nobody", *await ask("none")))["persisted"]
        assert (await w.ok("a", *await ask("a")))["persisted"]
        rows = await w.admin.fetch(
            "SELECT field_id FROM decision_record WHERE tenant_id = $1::uuid", w.tenant
        )
        assert {r["field_id"] for r in rows} == {
            w.field[k] for k in (("a",) if flag else ("a", "none"))
        }

    _run(monkeypatch, flag, case)


# ── the review of a decision, and what follows it ────────────────────────────────────────────
def test_the_review_queue_and_its_count_leave_out_the_other_farm(monkeypatch, decisions):
    async def case(w):
        ids = {key: (await w.candidate(key))["decision_id"] for key in ("a", "b", "none", "gone")}

        async def queue(who, **params):
            page = await w.ok(who, "GET", "/api/v1/decisions/review-queue", **params)
            assert page["count"] == len(page["items"])
            return {item["decision_id"] for item in page["items"]}

        assert await queue("owner") == set(ids.values())
        assert await queue("a") == {ids["a"], ids["none"]}  # no field: the owner's
        assert await queue("nobody") == {ids["none"]}
        # The page is cut after the filter: newer decisions of farm B do not empty it.
        for _ in range(3):
            await w.candidate("b")
        assert len(await queue("a", limit=2)) == 2

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_a_queue_cut_by_the_services_page_says_so(monkeypatch, decisions, flag):
    async def case(w):
        path = "/api/v1/decisions/review-queue"
        first = await w.candidate("a")
        assert "truncated" not in await w.ok("a", "GET", path)
        for start in range(0, 200, 25):  # decision-service's longest page, all newer
            await asyncio.gather(*(w.candidate("b") for _ in range(start, start + 25)))
        page = await w.ok("a", "GET", path)
        records = await w.ok("a", "GET", "/api/v1/decision/records")
        if flag:
            assert page["truncated"] is True and page["count"] == len(page["items"]) <= 1
        else:
            assert "truncated" not in page and page["count"] == 100
        assert "truncated" not in records  # the platform's own rows are cut after the filter
        assert "truncated" not in await w.ok("owner", "GET", path)
        for name, value in STRICT.items():  # decision-service's rows are
            monkeypatch.setenv(name, value)
        records = await w.ok("a", "GET", "/api/v1/decision/records")
        assert ("truncated" in records) is bool(flag), records["count"]
        if flag:
            assert first["decision_id"] not in {d["decision_id"] for d in records["decisions"]}

    _run(monkeypatch, flag, case, decisions)


def test_with_the_flag_off_the_review_queue_is_the_tenants(monkeypatch, decisions):
    async def case(w):
        ids = {(await w.candidate(key))["decision_id"] for key in ("a", "b", "none", "gone")}
        page = await w.ok("nobody", "GET", "/api/v1/decisions/review-queue")
        assert {i["decision_id"] for i in page["items"]} == ids and page["count"] == 4

    _run(monkeypatch, None, case, decisions)


async def _open_request(w: World, key: str) -> tuple[str, str, str]:
    """The ids of a planned, authorized and executed (not yet verified) inspection."""
    candidate = await w.candidate(key, "scouting")
    decision = candidate["decision_id"]
    review = await w.ok("owner2", *w.review(candidate))
    plan = await w.ok("owner", *w.plan(candidate, review["review_id"], w.field[key], "inspection"))
    plan = plan["execution_plan_id"]
    names = {
        "decision_id": decision,
        "review_id": review["review_id"],
        "candidate_lineage_id": candidate["candidate_lineage_id"],
        "policy_version": "p1",
        "weather_snapshot_id": "w1",
        "resource_snapshot_id": "r1",
        "idempotency_key": f"a-{decision}",
    }
    path = f"/api/v1/execution-plans/{plan}/authorize-dispatch"
    authorization = (await w.ok("owner", "POST", path, names))["dispatch_authorization_id"]
    names = {
        "dispatch_authorization_id": authorization,
        "execution_plan_id": plan,
        "decision_id": decision,
        "target_type": "task",
        "target_id": "t1",
        "operation_type": "inspection",
        "idempotency_key": f"x-{decision}",
    }
    path = f"/api/v1/dispatch-authorizations/{authorization}/execute"
    request = (await w.ok("owner", "POST", path, names))["execution_request_id"]
    adapter = {"adapter_id": "ad1", "delivery_token": "t" * 32}
    path = f"/v1/execution-requests/{request}"
    await w.service("POST", f"{path}/claim", {**adapter, "adapter_kind": "task"})
    receipt = {**adapter, "receipt_id": f"rc-{decision}", "receipt_status": "accepted"}
    await w.service("POST", f"{path}/receipt", receipt)
    return plan, authorization, request


async def _carry_out(w: World, key: str, by: str, checker: str, refused=()):
    """Evidence, review, plan, authorization, execution, verified outcome and its attribution."""

    async def step(person, method, path, body, missing=NO_DECISION):
        for other, answer in refused:
            await w.refused(other, answer or missing, method, path, body)
        return await w.ok(person, method, path, body)

    candidate = await w.candidate(key, "scouting")
    decision = candidate["decision_id"]
    path = f"/api/v1/decisions/{decision}/agronomic-evidence"
    for other, answer in refused:
        if answer is None:  # a field with no farm may be read
            await w.refused(other, NO_DECISION, "GET", path)
    evidence = await w.ok(by, "GET", path)
    assert evidence["decision"]["field_id"] == w.field[key]
    review = await step(checker, *w.review(candidate))
    call = w.plan(candidate, review["review_id"], w.field[key], "inspection")
    plan = await step(by, *call)
    names = {
        "decision_id": decision,
        "review_id": review["review_id"],
        "candidate_lineage_id": candidate["candidate_lineage_id"],
        "policy_version": "p1",
        "weather_snapshot_id": "w1",
        "resource_snapshot_id": "r1",
        "idempotency_key": f"a-{decision}",
    }
    plan_id = plan["execution_plan_id"]
    path = f"/api/v1/execution-plans/{plan_id}/authorize-dispatch"
    authorization = (await step(by, "POST", path, names))["dispatch_authorization_id"]
    names = {
        "dispatch_authorization_id": authorization,
        "execution_plan_id": plan_id,
        "decision_id": decision,
        "target_type": "task",
        "target_id": "t1",
        "operation_type": "inspection",
        "idempotency_key": f"x-{decision}",
    }
    path = f"/api/v1/dispatch-authorizations/{authorization}/execute"
    request = (await step(by, "POST", path, names))["execution_request_id"]
    adapter = {"adapter_id": "ad1", "delivery_token": "t" * 32}
    path = f"/v1/execution-requests/{request}"
    await w.service("POST", f"{path}/claim", {**adapter, "adapter_kind": "task"})
    receipt = {**adapter, "receipt_id": f"rc-{decision}", "receipt_status": "accepted"}
    await w.service("POST", f"{path}/receipt", receipt)
    names = {
        "execution_plan_id": plan_id,
        "dispatch_authorization_id": authorization,
        "decision_id": decision,
        "receipt_id": receipt["receipt_id"],
        "verification_state": "verified_success",
        "evidence_snapshot_id": "ev1",
        "actual": {"observed": True},
        "idempotency_key": f"v-{decision}",
    }
    path = f"/api/v1/execution-requests/{request}/verify-outcome"
    # Farm access never authorizes a requester to verify their own execution.
    await w.refused(by, (409, "independent_verifier_required"), "POST", path, names)
    outcome = (await step(checker, "POST", path, names))["outcome_id"]
    names = {
        "model_id": "m1",
        "label": "success",
        "evidence_snapshot_id": "ev1",
        "idempotency_key": f"l-{decision}",
    }
    path = f"/api/v1/outcomes/{outcome}/learning-attribution"
    await step(by, "POST", path, names, (404, "verified outcome not found"))


def test_a_decision_of_another_farm_is_not_found_from_evidence_to_attribution(
    monkeypatch, decisions
):
    async def case(w):
        await _carry_out(w, "b", "owner", "owner2", (("a", None), ("nobody", None)))

    _run(monkeypatch, "on", case, decisions)


def test_a_decision_of_the_granted_farm_is_carried_out(monkeypatch, decisions):
    async def case(w):
        await _carry_out(w, "a", "a", "a2", (("nobody", None),))

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("key", ["b", "none"])
def test_with_the_flag_off_any_manager_carries_out_a_decision(monkeypatch, decisions, key):
    async def case(w):
        await _carry_out(w, key, "nobody", "a")

    _run(monkeypatch, None, case, decisions)


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_a_plan_of_another_farm_named_with_the_callers_own_decision_is_unknown(
    monkeypatch, decisions, flag
):
    """decision-service's 409 for a plan, an authorization or a request of another decision told
    farm A's manager that it exists."""

    async def case(w):
        mine = (await w.candidate("a", "scouting"))["decision_id"]
        theirs = await _open_request(w, "b")
        named = {
            "review_id": "r", "candidate_lineage_id": "l", "policy_version": "p1",
            "weather_snapshot_id": "w1", "resource_snapshot_id": "r1", "receipt_id": "rc",
            "verification_state": "verified_success", "evidence_snapshot_id": "ev1",
            "target_type": "task", "target_id": "t1", "operation_type": "inspection",
        }  # fmt: skip

        def steps(plan, authorization, request):
            ids = {"execution_plan_id": plan, "dispatch_authorization_id": authorization}
            body = {**named, **ids, "decision_id": mine, "idempotency_key": uuid.uuid4().hex}
            for path in (
                f"/api/v1/execution-plans/{plan}/authorize-dispatch",
                f"/api/v1/dispatch-authorizations/{authorization}/execute",
                f"/api/v1/execution-requests/{request}/verify-outcome",
            ):
                yield path, body

        absent = steps("no-plan", "no-authorization", "no-request")
        for (path, body), (other, asked) in zip(steps(*theirs), absent, strict=True):
            unknown = await w.ask("a", "POST", other, asked)
            found = await w.ask("a", "POST", path, body)
            assert unknown.status_code == 404, unknown.text
            if flag:
                assert (found.status_code, found.json()) == (404, unknown.json()), found.text
            else:
                assert found.status_code == 409, found.text
            assert (await w.ask("owner", "POST", path, body)).status_code == 409

    _run(monkeypatch, flag, case, decisions)


def test_a_grant_is_asked_before_the_specialty_of_a_decision(monkeypatch, decisions):
    """With SAHOOL_SPECIALTY_ENFORCE on, the refusal names the specialty of the decision's type."""

    async def case(w):
        monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "on")
        candidate = await w.candidate("b")
        unknown = w.review({**candidate, "decision_id": "no-such-decision"})
        assert _code(await w.ask("a", *unknown)) == NO_DECISION
        await w.refused("a", NO_DECISION, *w.review(candidate))
        # The granted manager is told what is missing.
        told = await w.ask("a", *w.review(await w.candidate("a")))
        assert told.status_code == 403 and _code(told) != NO_FARM, told.text

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("wrong", ["authoritative", "tenant_id", "decision_id"])
def test_a_field_answered_for_something_else_is_not_believed(monkeypatch, decisions, wrong):
    """The field is taken from an authoritative answer about this decision of this tenant."""

    async def case(w):
        from api import decision_service_client as client

        real = client.get_decision_agronomic_evidence

        async def other(decision_id, **kwargs):
            result = await real(decision_id, **kwargs)
            if wrong == "decision_id":
                result["decision"] = {**result["decision"], wrong: "another"}
            else:
                result[wrong] = "another"
            return result

        candidate = await w.candidate("a")
        monkeypatch.setattr(client, "get_decision_agronomic_evidence", other)
        not_applied = (503, "decision-service unavailable — review not applied")
        await w.refused("a", not_applied, *w.review(candidate))
        # The altered answer alone was the reason: with the real one the same review is applied.
        monkeypatch.setattr(client, "get_decision_agronomic_evidence", real)
        review = await w.ok("a", *w.review(candidate))
        assert (review["decision_id"], review["state"]) == (candidate["decision_id"], "approved")

    _run(monkeypatch, "on", case, decisions)


def test_an_outcome_id_of_another_tenant_is_not_looked_up(monkeypatch, decisions):
    """decision-service's own database: one outcome id, two tenants, one field each."""

    async def case(w):
        async def record(tenant, field):
            mine, w.tenant = w.tenant, tenant
            made = await w.service(
                "POST", "/v1/decisions/record", _decision(field) | {"created_by": "p"}
            )
            body = {"decision_id": made["decision_id"], "outcome_id": f"o-{tenant}"}
            await w.service("POST", "/v1/outcomes/record", body)
            w.tenant = mine
            return made["decision_id"]

        other = str(uuid.uuid4())
        await record(other, "field-of-the-other-tenant")
        decision = await record(w.tenant, w.field["a"])
        found = await w.service("GET", "/v1/decisions", outcome_id=f"o-{w.tenant}")
        assert [d["decision_id"] for d in found["decisions"]] == [decision]
        found = await w.service("GET", "/v1/decisions", outcome_id=f"o-{other}")
        assert found["decisions"] == [] and found["outcome_id"] == f"o-{other}"

    _run(monkeypatch, "on", case, decisions)


def test_the_outcome_of_another_tenant_is_not_looked_up_by_a_role_without_rls(monkeypatch):
    """The tenant is in decision-service's statement too, not only in the policy of its role."""
    path = PLATFORM.parent / "decision-service" / "persistence.py"
    spec = importlib.util.spec_from_file_location("decision_service_persistence", path)
    persistence = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(persistence)

    async def case(w):
        monkeypatch.setattr(persistence, "_connect", lambda: asyncpg.connect(ADMIN_DSN))
        mine = (await w.ok("owner", "POST", "/api/v1/decision/record", _decision(w.field["a"])))[
            "decision_id"
        ]
        found = {}
        for tenant in (w.tenant, str(uuid.uuid4())):  # both outcomes name this tenant's decision
            await w.admin.execute(
                "INSERT INTO outcome_record (outcome_id, tenant_id, decision_id, planned, actual,"
                " metrics, created_by) VALUES ($1, $2::uuid, $3, '{}', '{}', '{}', 'p')",
                f"o-{tenant}",
                tenant,
                mine,
            )
            found[tenant == w.tenant] = await persistence.list_decision_records(
                tenant_id=w.tenant,
                field_id=None,
                decision_type=None,
                limit=5,
                outcome_id=f"o-{tenant}",
            )
        assert found[True]["count"] == 1 and found[False]["count"] == 0

    _run(monkeypatch, "on", case)


def test_a_nul_in_a_name_asked_of_decision_service_is_a_422(monkeypatch, decisions):
    async def case(w):
        async with httpx.AsyncClient(trust_env=False) as client:
            for name in ("outcome_id", "field_id", "decision_type"):
                headers = {"Authorization": f"Bearer {TOKEN}", "X-Tenant-Id": w.tenant}
                answer = await client.get(
                    f"{w.decision_url}/v1/decisions", params={name: "a\0b"}, headers=headers
                )
                assert answer.status_code == 422, (name, answer.text)
        body = {"model_id": "m", "label": "success", "evidence_snapshot_id": "e",
                "idempotency_key": "k"}  # fmt: skip
        answer = await w.ask("a", "POST", "/api/v1/outcomes/a%00b/learning-attribution", body)
        assert answer.status_code == 422, answer.text

    _run(monkeypatch, "on", case, decisions)


def test_an_older_decision_service_that_ignores_the_outcome_is_not_believed(monkeypatch, decisions):
    async def case(w):
        from api import decision_service_client as client

        real = client.decision_get_json

        async def older(path, *, params=None, **kwargs):
            params = {k: v for k, v in (params or {}).items() if k != "outcome_id"}
            return await real(path, params=params, **kwargs)

        await w.candidate("a")  # what the unfiltered page would answer with
        monkeypatch.setattr(client, "decision_get_json", older)
        body = {"model_id": "m", "label": "success", "evidence_snapshot_id": "e",
                "idempotency_key": "k"}  # fmt: skip
        answer = await w.ask("a", "POST", "/api/v1/outcomes/o/learning-attribution", body)
        assert answer.status_code == 503, answer.text

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_a_plan_or_a_task_does_not_hand_on_another_farms_field(monkeypatch, decisions, flag):
    """Under a decision on farm A, its manager named farm B's field in the plan of an inspection
    and in the task that carries it out."""

    async def case(w):
        candidate = await w.candidate("a", "scouting")
        decision = candidate["decision_id"]
        review = await w.ok("a2", *w.review(candidate))
        how, path, body = w.plan(candidate, review["review_id"], w.field["b"], "inspection")
        if flag:
            named = {**body, "constraints": {"payload": {"field_id": f" {w.field['b']} "}}}
            for refused in (body, named):
                await w.refused("a", NO_FIELD, how, path, refused)
            body["constraints"]["field_id"] = w.field["a"]
        plan = (await w.ok("a", how, path, body))["execution_plan_id"]
        ids = {"decision_id": decision, "execution_plan_id": plan}
        names = {
            **ids,
            "review_id": review["review_id"],
            "candidate_lineage_id": candidate["candidate_lineage_id"],
            "policy_version": "p1",
            "weather_snapshot_id": "w1",
            "resource_snapshot_id": "r1",
            "idempotency_key": f"a-{decision}",
        }
        path = f"/api/v1/execution-plans/{plan}/authorize-dispatch"
        ids["dispatch_authorization_id"] = (await w.ok("a", "POST", path, names))[
            "dispatch_authorization_id"
        ]
        path = f"/api/v1/dispatch-authorizations/{ids['dispatch_authorization_id']}/execute"

        def task(command):
            return {**ids, "target_type": "task", "target_id": "t1", "operation_type": "inspection",
                    "command_payload": command, "idempotency_key": f"x-{decision}"}  # fmt: skip

        theirs = {"field_id": w.field["b"]}
        if flag:
            for command in (theirs, {"field_id": w.field["a"], "payload": theirs}):
                await w.refused("a", NO_FIELD, "POST", path, task(command))
            request = await w.ok("a", "POST", path, task({"field_id": f"{w.field['a']} "}))
        else:
            request = await w.ok("a", "POST", path, task(theirs))
        assert (request["execution_plan_id"], request["state"]) == (plan, "queued"), request

    _run(monkeypatch, flag, case, decisions)


def test_another_farms_field_is_not_asked_about_by_an_opening(monkeypatch, decisions):
    """The water check of an opening reads its field's hazards: it is not asked about field B."""

    async def case(w):
        from api import irrigation_runtime_orchestrator as orchestrator

        asked = []

        async def blocked(conn, *, tenant_id, field_id):
            asked.append(field_id)
            return "water_hazard"

        monkeypatch.setattr(orchestrator, "water_quality_action_blocker", blocked)
        candidate = await w.candidate("a")
        path = "/api/v1/dispatch-authorizations/x/execute"

        def opening(key):
            command = {"command": "OPEN", "field_id": w.field[key], "device_id": "v1"}
            return {"dispatch_authorization_id": "x", "execution_plan_id": "p",
                    "decision_id": candidate["decision_id"], "target_type": "equipment",
                    "target_id": "v1", "operation_type": "irrigation",
                    "command_payload": command, "idempotency_key": "k"}  # fmt: skip

        await w.refused("a", NO_FIELD, "POST", path, opening("b"))
        assert asked == []
        for who, key in (("owner", "b"), ("a", "a")):
            await w.refused(who, (409, "water_hazard"), "POST", path, opening(key))

    _run(monkeypatch, "on", case, decisions)


def test_a_decision_with_no_field_is_reviewed_by_the_owner_only(monkeypatch, decisions):
    async def case(w):
        for action in ("approve", "reject"):
            candidate = await w.candidate("gone")
            path = f"/api/v1/decisions/{candidate['decision_id']}/agronomic-evidence"
            await w.refused("a", NO_DECISION, "GET", path)
            await w.refused("a", NO_DECISION, *w.review(candidate, action))
            await w.refused("a", NO_DECISION, "POST", "/api/v1/decisions/none/review",
                            w.review(candidate, action)[2])  # fmt: skip
            await w.ok("owner", *w.review(candidate, action))

    _run(monkeypatch, "on", case, decisions)


# ── records and their lineage ────────────────────────────────────────────────────────────────
def _decision(field) -> dict:
    return {"field_id": field, "decision_type": "irrigation", "decision_value": {"mm": 1}}


@pytest.mark.parametrize("strict", [False, True], ids=["platform-sor", "decision-service-sor"])
def test_decisions_and_outcomes_are_recorded_and_read_on_granted_farms(
    monkeypatch, decisions, strict
):
    async def case(w):
        record, outcome = "/api/v1/decision/record", "/api/v1/outcome/record"
        ids, outcomes = {}, {}
        for key in ("a", "b", "none"):
            ids[key] = (await w.ok("owner", "POST", record, _decision(w.field[key])))["decision_id"]
            body = {"decision_id": ids[key], "field_id": w.field[key], "planned": PLANNED,
                    "actual": ACTUAL, "idempotency_key": f"k-{key}-{w.tag}"}  # fmt: skip
            outcomes[key] = (await w.ok("owner", "POST", outcome, body))["outcome_id"]
        bare = (await w.ok("owner", "POST", record, _decision(None)))["decision_id"]

        # Writes.
        await w.refused("a", NO_FIELD, "POST", record, _decision(w.field["b"]))
        await w.refused("a", NO_FIELD, "POST", record, _decision("no-such-field"))
        await w.refused("a", NO_FARM, "POST", record, _decision(w.field["none"]))
        await w.refused("a", NO_FARM, "POST", record, _decision(None))
        await w.refused("nobody", NO_FIELD, "POST", record, _decision(w.field["a"]))
        await w.ok("a", "POST", record, _decision(w.field["a"]))
        for named in ({"decision_id": ids["b"]}, {"decision_id": bare},
                      {"decision_id": "no-such-decision"},
                      {"decision_id": ids["b"], "field_id": w.field["a"]}):  # fmt: skip
            body = {**named, "planned": PLANNED, "actual": ACTUAL}
            await w.refused("a", NO_DECISION, "POST", outcome, body)
        body = {"decision_id": ids["a"], "field_id": w.field["b"], "actual": ACTUAL}
        await w.refused("a", NO_FIELD, "POST", outcome, body)
        await w.refused("a", NO_FARM, "POST", outcome, {"actual": ACTUAL})
        await w.ok("a", "POST", outcome, {"decision_id": ids["a"], "planned": PLANNED,
                                          "actual": ACTUAL})  # fmt: skip

        # An advisory decision is not always stored: its outcome is on the field it names.
        advised = {"decision_id": f"dec_{w.tag}", "planned": PLANNED, "actual": ACTUAL}
        await w.ok("a", "POST", outcome, advised | {"field_id": w.field["a"]})
        await w.refused("a", NO_FIELD, "POST", outcome, advised | {"field_id": w.field["b"]})
        await w.refused("a", NO_FARM, "POST", outcome, advised | {"field_id": w.field["none"]})
        await w.ok("owner", "POST", outcome, advised | {"field_id": w.field["b"]})
        for who, key, orphans in (("a", "a", 1), ("a", "b", 0), ("owner", "b", 1)):
            page = await w.ok(who, "GET", f"/api/v1/field/{w.field[key]}/lineage")
            assert len(page["orphan_outcomes"]) == orphans, (who, key, page)

        # Reads.
        async def records(who, **params):
            page = await w.ok(who, "GET", "/api/v1/decision/records", **params)
            rows = page.get("decisions") or page.get("records") or []
            assert page["count"] == len(rows)
            return {row["decision_id"] for row in rows}

        assert await records("owner") >= {*ids.values(), bare}
        seen = await records("a")
        assert seen >= {ids["a"], ids["none"]} and not seen & {ids["b"], bare}
        assert await records("a", field_id=w.field["b"]) == set()
        assert await records("nobody") == {ids["none"]}
        for who, key, rows in (("a", "a", 1), ("a", "b", 0), ("owner", "b", 1), ("a", "none", 1)):
            page = await w.ok(who, "GET", f"/api/v1/field/{w.field[key]}/lineage")
            assert bool(page["decisions"]) is bool(rows), (who, key, page)
            assert not rows or page["decisions"]
        # Another farm's lineage is answered as an unknown decision's.
        unknown = await w.ask("a", "GET", "/api/v1/decision/no-such-decision/lineage")
        hidden = await w.ask("a", "GET", f"/api/v1/decision/{ids['b']}/lineage")
        same = unknown.text.replace("no-such-decision", ids["b"])
        assert (hidden.status_code, hidden.json()) == (unknown.status_code, json.loads(same))
        shown = await w.ask("a", "GET", f"/api/v1/decision/{ids['a']}/lineage")
        # Both the outcome that names its field and the one that only names its decision.
        assert shown.status_code == 200 and len(shown.json()["outcomes"]) == 2, shown.text

        # A key already used on the other farm does not hand over its outcome.
        body = {"decision_id": ids["a"], "actual": ACTUAL, "idempotency_key": f"k-b-{w.tag}"}
        reused = await w.ask("a", "POST", outcome, body)
        assert _code(reused) == (409, "idempotency_key_in_use"), reused.text

    _run(monkeypatch, "on", case, decisions, strict)


def test_the_platforms_own_store_settles_only_what_its_decision_foretold(monkeypatch, decisions):
    async def case(w):
        record, outcome = "/api/v1/decision/record", "/api/v1/outcome/record"
        foretold = {"decision_value": {"recommended_irrigation_mm": 10.0}}
        of_field, fieldless = [
            (await w.ok("owner", "POST", record, _decision(field) | foretold))["decision_id"]
            for field in (w.field["a"], None)
        ]
        key = f"own-{w.tag}"
        body = {"decision_id": of_field, "actual": {"actual_irrigation_mm": 10.0}}
        first = await w.ok("owner", "POST", outcome, body | {"idempotency_key": key})
        assert first["success"] is True and first["metrics"]["n_evaluated"] == 1
        # A decision that names no field foretold nothing about the field a caller names.
        for named in ({}, {"field_id": w.field["b"]}):
            loose = await w.ok("owner", "POST", outcome, body | {"decision_id": fieldless} | named)
            assert loose["success"] is None and loose["metrics"]["n_evaluated"] == 0, loose
            assert loose["planned_sources"]["recommended_irrigation_mm"] == "decision_without_field"
        # The key belongs to that measurement, not to one of another region.
        again = await w.ok("owner", "POST", outcome, body | {"idempotency_key": key})
        assert again["replayed"] and again["outcome_id"] == first["outcome_id"]
        elsewhere = body | {"idempotency_key": key, "region": "ibb"}
        reused = await w.ask("owner", "POST", outcome, elsewhere)
        assert _code(reused) == (409, "idempotency_key_in_use"), reused.text
        # A row kept before provenance was: its verdict is history, never a settled one.
        await w.admin.execute(
            "UPDATE outcome_record SET metrics = '{}' WHERE outcome_id = $1", first["outcome_id"]
        )
        old = await w.ok("owner", "POST", outcome, body | {"idempotency_key": key})
        assert old["success"] is None and old["historical_success"] is True, old

    _run(monkeypatch, None, case, decisions, False)


PLANNED = {"recommended_irrigation_mm": 10.0, "expected_yield_t_ha": 5.0}
ACTUAL = {"actual_irrigation_mm": 9.0, "actual_yield_t_ha": 5.0, "actual_water_used_mm": 9.0}


@pytest.mark.parametrize("strict", [False, True], ids=["platform-sor", "decision-service-sor"])
def test_with_the_flag_off_records_are_the_tenants(monkeypatch, decisions, strict):
    async def case(w):
        for field in (w.field["b"], w.field["none"], "no-such-field", None):
            body = _decision(field)
            made = (await w.ok("nobody", "POST", "/api/v1/decision/record", body))["decision_id"]
            body = {"decision_id": made, "planned": PLANNED, "actual": ACTUAL}
            await w.ok("nobody", "POST", "/api/v1/outcome/record", body)
            page = await w.ok("a", "GET", f"/api/v1/decision/{made}/lineage")
            assert page["outcomes"]
        page = await w.ok("a", "GET", "/api/v1/decision/records")
        assert page["count"] == 4

    _run(monkeypatch, None, case, decisions, strict)


@pytest.mark.parametrize("strict", [False, True], ids=["platform-sor", "decision-service-sor"])
def test_the_yields_of_the_other_farm_are_not_in_the_summary(monkeypatch, decisions, strict):
    async def case(w):
        monkeypatch.setenv("FEATURE_LEARNING_DASHBOARD", "1")

        async def add(key):
            if strict:
                body = {"recommendation_id": uuid.uuid4().hex, "field_id": w.field[key],
                        "outcome": "accepted", "metadata": YIELD}  # fmt: skip
                await w.service("POST", "/v1/recommendation-outcomes", body)
                return
            await w.admin.execute(
                "INSERT INTO recommendation_outcomes (tenant_id, crop, field_id, recommendation_id,"
                " matured_within_lag, predicted_yield_t_ha, actual_yield_t_ha, accepted)"
                " VALUES ($1::uuid, 'wheat', $2, $3, TRUE, 5, 5, TRUE)",
                w.tenant,
                w.field[key],
                uuid.uuid4().hex,
            )

        async def read(who):
            page = await w.ok(who, "GET", "/api/v1/learning/summary")
            return re.sub(r'"(generated|evaluated)_at": ?"[^"]*"', "", json.dumps(page))

        empty = await read("a")
        await add("b")
        assert await read("a") == empty != await read("owner")
        await add("a")
        assert await read("a") != empty

    _run(monkeypatch, "on", case, decisions, strict)


YIELD = {"crop": "wheat", "predicted_yield_t_ha": 5, "actual_yield_t_ha": 5,
         "accepted": True, "matured_within_lag": True}  # fmt: skip


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_a_summary_from_an_older_decision_service_is_refused_not_zero(monkeypatch, decisions, flag):
    async def case(w):
        from api.routers import learning_summary as route

        real = route.decision_get_json

        async def older(*args, **kwargs):
            page = await real(*args, **kwargs)
            for row in page["decisions"]:
                del row["field_id"]
            return page

        monkeypatch.setenv("FEATURE_LEARNING_DASHBOARD", "1")
        monkeypatch.setattr(route, "decision_get_json", older)
        path = "/api/v1/learning/summary"
        await w.ok("a", "GET", path)  # nothing to misreport
        await w.candidate("a")
        answer = await w.ask("a", "GET", path)
        if flag:
            assert _code(answer) == (503, "farm_scope_unavailable"), answer.text
        else:
            assert answer.status_code == 200, answer.text
        await w.ok("owner", "GET", path)

    _run(monkeypatch, flag, case, decisions, True)


# ── every reader of the event and command tables ─────────────────────────────────────────────
async def _event(w, kind, entity, payload):
    await w.admin.execute(
        "SELECT emit_event('test.happened'::text, $1::text, $2::text, $3::uuid, $4::jsonb,"
        " 'system'::text, 'x'::text, NULL::uuid, now())",
        kind,
        entity,
        w.tenant,
        json.dumps(payload),
    )


async def _command(w, payload) -> str:
    return str(
        await w.admin.fetchval(
            "INSERT INTO commands (command_id, command_type, actor_id, tenant_id, payload, source,"
            " status) VALUES ($1::uuid, 'field.update', 'x', $2::uuid, $3::jsonb, 'web', 'pending')"
            " RETURNING command_id",
            str(uuid.uuid4()),
            w.tenant,
            json.dumps(payload),
        )
    )


async def _entities(w, key) -> dict[str, str]:
    """An entity of every kind on the field, each with an event that is not empty."""
    field = w.field[key]
    decision = (await w.ok("owner", "POST", "/api/v1/decision/record", _decision(field)))[
        "decision_id"
    ]
    body = {"decision_id": decision, "field_id": field, "planned": PLANNED, "actual": ACTUAL}
    outcome = (await w.ok("owner", "POST", "/api/v1/outcome/record", body))["outcome_id"]
    out = {
        "decision_record": decision,
        "outcome_record": outcome,
        "dispatch_decision": (await _dispatches(w, (key,)))[key],
        "irrigation_manual_execution": await w.run("owner", key),
        "field": field,
        "farm": w.farm[key],
        "recommendation": f"rec-{key}-{w.tag}",
        "irrigation_schedule": f"sch-{key}-{w.tag}",
    }
    named = ("recommendation", "irrigation_schedule")
    for kind, entity in out.items():
        await _event(w, kind, entity, {"field_id": field} if kind in named else {})
    return out


HISTORIES = ("/api/v1/events", "/api/v1/lineage")


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_no_history_of_the_other_farm_is_read_by_any_name(monkeypatch, decisions, flag):
    async def case(w):
        mine, theirs = await _entities(w, "a"), await _entities(w, "b")

        async def read(who, path, kind, entity):
            page = await w.ok(who, "GET", f"{path}/{kind}/{entity}")
            return json.loads(json.dumps(page).replace(entity, "x")), page

        for path in HISTORIES:
            for kind, entity in theirs.items():
                unknown = (await read("a", path, kind, "no-such"))[0]
                unknown = json.loads(json.dumps(unknown).replace("no-such", "x"))
                found, page = await read("a", path, kind, entity)
                assert (found == unknown) is bool(flag), (path, kind, page)
                assert (await read("owner", path, kind, entity))[0] != unknown, (path, kind)
                own = (await read("a", path, kind, mine[kind]))[0]
                assert own != unknown, (path, kind)

        # Commands are found by the id alone: asked under another type they are the same rows.
        await _command(w, {"field_id": w.field["b"]})
        await _command(w, {"field_id": w.field["a"]})
        for kind, entity in theirs.items():
            await _command(w, {"entity_id": entity})
            page = await w.ok("a", "GET", f"/api/v1/lineage/anything/{entity}")
            hidden = kind in ("field", "decision_record", "outcome_record", "dispatch_decision",
                              "irrigation_manual_execution")  # fmt: skip
            assert bool(page["commands_count"]) is not (flag and hidden), (kind, page)
        page = await w.ok("a", "GET", f"/api/v1/lineage/field/{w.field['a']}")
        assert page["commands_count"] == 1

        # The field's own history.
        for who, key, count in (("a", "b", 0 if flag else 1), ("a", "a", 1), ("owner", "b", 1)):
            page = await w.ok(who, "GET", f"/api/v1/fields/{w.field[key]}/history")
            assert len(page["events"]) == page["total_events"], page
            assert bool(page["events"]) is bool(count), (who, key, page)

    _run(monkeypatch, flag, case, decisions)


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_a_lineage_link_is_of_what_it_refers_to(monkeypatch, decisions, flag):
    """Each reference has one link for good: farm A's manager took that of farm B's decision."""

    async def case(w):
        monkeypatch.setenv("FEATURE_UNIFIED_LINEAGE", "1")
        path, refs = "/api/v1/lineage/link", {}
        for key in ("a", "b"):
            made = await _entities(w, key)
            refs[key] = [
                ("decision", made["decision_record"]),
                ("decision", made["dispatch_decision"]),
                ("dispatch", made["dispatch_decision"]),
                ("outcome", made["outcome_record"]),
                ("execution", made["irrigation_manual_execution"]),
                ("command", await _command(w, {"field_id": w.field[key]})),
            ]
        chain = f"lin_{w.tag}"

        def body(ref):
            return {"ref_type": ref[0], "ref_id": ref[1], "lineage_id": chain}

        missing = (404, "LINEAGE_REF_NOT_FOUND")
        for ref in refs["b"] + [("decision", "no-such")]:
            if flag:
                await w.refused("a", missing, "POST", path, body(ref))
            await w.ok("owner" if flag else "a", "POST", path, body(ref))
        for ref in refs["a"]:
            await w.ok("a", "POST", path, body(ref))

        async def links(who):
            page = await w.ok(who, "GET", f"/api/v1/lineage/{chain}")
            assert page["count"] == len(page["links"])
            return {(link["ref_type"], link["ref_id"]) for link in page["links"]}

        everything = {*refs["a"], *refs["b"], ("decision", "no-such")}
        assert await links("owner") == everything
        assert await links("a") == ({*refs["a"]} if flag else everything)

        # The chain's own events name every reference it was given; an event that names none is the
        # owner's.
        await _event(w, "lineage_link", f"lin_odd_{w.tag}", {})
        for who, count in (("owner", 1), ("a", 0 if flag else 1)):
            page = await w.ok(who, "GET", f"/api/v1/events/lineage_link/lin_odd_{w.tag}")
            assert len(page["events"]) == count, page
        mine = f"lin_a_{w.tag}"
        own = body(("command", await _command(w, {"field_id": w.field["a"]})))
        await w.ok("a", "POST", path, {**own, "lineage_id": mine})
        for history in HISTORIES:
            told = {
                (who, name): (await w.ask(who, "GET", f"{history}/lineage_link/{name}")).text
                for who, name in (("owner", chain), ("a", chain), ("a", mine), ("a", "no-such"))
            }
            assert ("lineage.linked" in told["a", chain]) is not bool(flag), (history, told)
            assert "lineage.linked" in told["a", mine], (history, told)
            assert "lineage.linked" in told["owner", chain], (history, told)
            if flag:
                unknown = told["a", "no-such"].replace("no-such", chain)
                assert told["a", chain] == unknown, (history, told)

    _run(monkeypatch, flag, case, decisions)


# ── the platform's own dispatch decisions, their ledger, histories and summaries ─────────────
async def _dispatches(w: World, keys=("a", "b", "none", "gone"), status="queued"):
    ids = {}
    for key in keys:
        ids[key] = f"dd-{key}-{w.tag}"
        await w.admin.execute(
            "INSERT INTO dispatch_decisions (decision_id, tenant_id, field_id, recommendation_id,"
            " action_type, risk_level, state, exec_status)"
            " VALUES ($1,$2::uuid,$3,'r','irrigate','LOW','ready',$4)",
            ids[key],
            w.tenant,
            w.field.get(key),
            status,
        )
    return ids


def test_dispatch_decisions_and_their_ledger_follow_the_grants(monkeypatch):
    async def case(w):
        ids = await _dispatches(w)

        async def seen(who, path):
            page = await w.ok(who, "GET", path)
            (rows,) = [v for v in page.values() if isinstance(v, list)]
            assert page.get("count", len(rows)) == len(rows)
            return {row["decision_id"] for row in rows}

        for path in ("/api/v1/decision/dispatch/decisions", "/api/v1/decision/dispatch/queue"):
            assert await seen("owner", path) == set(ids.values()), path
            assert await seen("a", path) == {ids["a"], ids["none"]}, path
            assert await seen("nobody", path) == {ids["none"]}, path
        # Consumed: only what the caller may write, and the rest stays queued.
        consume = "/api/v1/decision/dispatch/consume"
        assert (await w.ok("nobody", "POST", consume))["consumed"] == 0
        assert (await w.ok("a", "POST", consume))["consumed"] == 1
        states = await w.admin.fetch(
            "SELECT decision_id, exec_status FROM dispatch_decisions WHERE tenant_id = $1::uuid",
            w.tenant,
        )
        assert {r["decision_id"] for r in states if r["exec_status"] == "dispatched"} == {ids["a"]}
        assert (await w.ok("owner", "POST", consume))["consumed"] == 3
        ledger = "/api/v1/decision/ledger"
        unknown = _code(await w.ask("a", "POST", ledger, _done("no-such-dispatch")))
        assert unknown[0] == 404
        for key in ("b", "gone"):
            await w.refused("a", unknown, "POST", ledger, _done(ids[key]))
        await w.refused("a", NO_FARM, "POST", ledger, _done(ids["none"]))
        await w.ok("a", "POST", ledger, _done(ids["a"]))
        await w.ok("owner", "POST", ledger, _done(ids["b"]))
        assert await seen("a", ledger) == {ids["a"]}
        assert await seen("owner", ledger) == {ids["a"], ids["b"]}
        assert await seen("nobody", ledger) == set()

        # Histories: the other farm's is an unknown entity's.
        for key, count in (("a", 1), ("b", 0)):
            page = await w.ok("a", "GET", f"/api/v1/events/dispatch_decision/{ids[key]}")
            assert bool(page["events"]) is bool(count), (key, page)
        page = await w.ok("owner", "GET", f"/api/v1/events/dispatch_decision/{ids['b']}")
        assert page["events"]

    _run(monkeypatch, "on", case)


def test_the_history_of_an_automatic_run_follows_its_field(monkeypatch):
    """Its completion event is a pointer that names no field; the stored run does."""

    async def case(w):
        for key in ("a", "b"):
            plan = f"plan-{key}-{w.tag}"
            await w.admin.execute(
                """INSERT INTO as_applied_irrigation_runs
                   (tenant_id,field_id,season_id,machine_id,controller_id,decision_id,
                    authorization_id,execution_plan_id,plan_digest,planned_depth_mm,
                    planned_volume_m3,planned_area_ha,irrigation_capability_digest,
                    commissioning_certification_digest,decision_content_digest)
                   VALUES ($1::uuid,$2,'s',gen_random_uuid(),gen_random_uuid(),'d','z',$3,
                           $4,5,50,1,$4,$4,$4)""",
                w.tenant,
                w.field[key],
                plan,
                "a" * 64,
            )
            await w.admin.execute(
                "SELECT emit_event('irrigation.execution.completed','irrigation_execution_plan',"
                "$1::text,$2::uuid,$3::jsonb,'system',NULL::text,NULL::uuid,now())",
                plan,
                w.tenant,
                json.dumps({"source": "automatic", "run_id": "r", "ledger_event_digest": "x"}),
            )
        for who, key, count in (
            ("a", "a", 1),
            ("a", "b", 0),
            ("nobody", "a", 0),
            ("owner", "b", 1),
        ):
            page = await w.ok(
                who, "GET", f"/api/v1/events/irrigation_execution_plan/plan-{key}-{w.tag}"
            )
            assert len(page["events"]) == count, (who, key, page)

    _run(monkeypatch, "on", case)


def _done(decision) -> dict:
    return {"decision_id": decision, "outcome": "executed"}


def test_with_the_flag_off_dispatch_decisions_are_the_tenants(monkeypatch):
    async def case(w):
        ids = await _dispatches(w)
        for path in ("/api/v1/decision/dispatch/decisions", "/api/v1/decision/dispatch/queue"):
            page = await w.ok("nobody", "GET", path)
            (rows,) = [v for v in page.values() if isinstance(v, list)]
            assert {row["decision_id"] for row in rows} == set(ids.values())
        page = await w.ok("nobody", "POST", "/api/v1/decision/dispatch/consume")
        assert page["consumed"] == 4
        for decision in ids.values():
            await w.ok("nobody", "POST", "/api/v1/decision/ledger", _done(decision))
            page = await w.ok("a", "GET", f"/api/v1/events/dispatch_decision/{decision}")
            assert page["events"]

    _run(monkeypatch, None, case)


def test_a_dispatch_is_requested_on_a_granted_field_only(monkeypatch):
    async def case(w):
        path = "/api/v1/decision/dispatch/execute"

        def body(field):
            return {"recommendation_id": "r", "action_type": "irrigate", "risk_level": "HIGH",
                    "field_id": field}  # fmt: skip

        await w.refused("a", NO_FIELD, "POST", path, body(w.field["b"]))
        await w.refused("a", NO_FARM, "POST", path, body(w.field["none"]))
        await w.refused("a", NO_FARM, "POST", path, body(None))
        for who, key in (("a", "a"), ("owner", "b")):
            answer = await w.ok(who, "POST", path, body(w.field[key]))
            assert answer["audit"]["field_id"] == w.field[key], (who, answer)

    _run(monkeypatch, "on", case)


# Everything that counts, averages or dates decisions, outcomes, dispatches or manual runs.
SERVICE_READS = (
    "/api/v1/learning/summary",
    "/api/v1/field/{b}/lineage",
    "/api/v1/decision/records",
    "/api/v1/decision/{decision}/explain",
    "/api/v1/decision/{decision}/lineage",
)
PLATFORM_READS = (
    "/api/v1/decision/impact",
    "/api/v1/decision/impact?field_id={b}",
    "/api/v1/decision/economics",
    "/api/v1/execution/feedback",
    "/api/v1/operations/summary",
    "/api/v1/fields/{b}/agronomic-replay",
    "/api/v1/fields/{b}/decision-confidence",
    "/api/v1/events/decision_record/{decision}",
    "/api/v1/events/outcome_record/{outcome}",
    "/api/v1/events/dispatch_decision/{dispatch}",
    "/api/v1/events/irrigation_manual_execution/{run}",
)
FEATURES = (
    "EXECUTION_FEEDBACK",
    "OPERATIONS_WALL",
    "LEARNING_DASHBOARD",
    "REPLAY_MAP",
    "DECISION_CONFIDENCE",
    "DECISION_STUDIO",
)


@pytest.mark.parametrize("strict", [False, True], ids=["platform-sor", "decision-service-sor"])
def test_no_summary_changes_with_what_happens_on_the_other_farm(monkeypatch, decisions, strict):
    """The manager of farm A reads the same before and after farm B's work; the owner does not."""
    paths = SERVICE_READS if strict else SERVICE_READS + PLATFORM_READS

    async def case(w):
        for feature in FEATURES:
            w.mp.setenv(f"FEATURE_{feature}", "1")

        async def read(who, **named):
            """Every page; an unknown id is named back as it was asked, and clocks are left out."""
            named = {k: named.get(k, "x") for k in ("decision", "outcome", "dispatch", "run")}
            out = {}
            for path in paths:
                response = await w.ask(who, "GET", path.format(b=w.field["b"], **named))
                assert response.status_code in (200, 404), (path, response.text[:300])
                text = response.text
                for value in named.values():
                    text = text.replace(value, "x") if value != "x" else text
                text = re.sub(r'"(generated|evaluated|checked)_at": ?"[^"]*"', "", text)
                out[path] = (response.status_code, text)
            return out

        before, owners = await read("a"), await read("owner")
        record = _decision(w.field["b"]) | {"region": "R"}
        made = (await w.ok("owner", "POST", "/api/v1/decision/record", record))["decision_id"]
        body = {"decision_id": made, "planned": PLANNED, "actual": ACTUAL, "region": "R"}
        outcome = (await w.ok("owner", "POST", "/api/v1/outcome/record", body))["outcome_id"]
        named = {"decision": made, "outcome": outcome}
        if not strict:
            body["field_id"] = w.field["b"]
            await w.ok("owner", "POST", "/api/v1/outcome/record", body)
            named["dispatch"] = (await _dispatches(w, ("b",), "dispatched"))["b"]
            done = _done(named["dispatch"]) | {"detail": {"applied_mm": 10, "recommended_mm": 12}}
            await w.ok("owner", "POST", "/api/v1/decision/ledger", done)
            named["run"] = await w.run("owner", "b")
            await w.admin.execute(
                "SELECT emit_event('irrigation.execution.completed'::text,"
                " 'irrigation_manual_execution'::text, $1::text, $2::uuid, '{}'::jsonb,"
                " 'system'::text, 'x'::text, NULL::uuid, now())",
                named["run"],
                w.tenant,
            )
        after, changed = await read("a", **named), await read("owner", **named)
        for path in paths:
            assert after[path] == before[path], path
        assert [path for path in paths if changed[path] == owners[path]] == []

    _run(monkeypatch, "on", case, decisions, strict)


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_the_calibration_rows_of_the_other_farm_are_left_out_with_their_totals(monkeypatch, flag):
    """Only decision-service's answer is written by hand; the fields and the grants are real."""

    async def case(w):
        from api import decision_service_client as client

        whole = {"authoritative": True, "persisted": True, "read_only": True, "model_id": "m",
                 "feature_set_id": None, "count": 3, "weighted_success_rate": 1 / 3,
                 "dataset_fingerprint": "whole", "agronomic_cohorts": [1],
                 "agronomic_cohort_fingerprint": "whole",
                 "by_decision_type": {"irrigation": {"verified_success": 1, "verified_failure": 2,
                                                     "sample": 3}},
                 "items": [{"field_id": w.field[key], "decision_type": "irrigation", "weight": 1.0,
                            "success": key == "b"} for key in ("a", "b", "none")]}  # fmt: skip

        async def dataset(**_kwargs):
            return json.loads(json.dumps(whole))

        monkeypatch.setattr(client, "get_calibration_dataset", dataset)
        path, learning = "/api/v1/learning/calibration-dataset", "/api/v1/decision/learning"
        for who in ("owner",) if flag else ("owner", "nobody"):
            assert await w.ok(who, "GET", path, model_id="m") == whole
            page = await w.ok(who, "GET", learning, model_id="m")
            assert page["based_on"]["verified_outcomes"] == 3
        if not flag:
            return
        for who, left in (("a", 2), ("nobody", 1)):
            page = await w.ok(who, "GET", path, model_id="m")
            assert page["count"] == len(page["items"]) == left
            assert w.field["b"] not in json.dumps(page) and "whole" not in json.dumps(page)
            assert page["weighted_success_rate"] == 0
            assert page["by_decision_type"] == {
                "irrigation": {"verified_success": 0, "verified_failure": left, "sample": left}
            }
            page = await w.ok(who, "GET", learning, model_id="m")
            assert page["based_on"]["verified_outcomes"] == left

    _run(monkeypatch, flag, case)


def test_an_outcome_is_not_measured_against_another_farms_runs(monkeypatch):
    async def case(w):
        runs = {key: [await w.run("owner", key) for _ in range(2)] for key in ("a", "b")}

        def body(key):
            pair = dict(
                zip(("baseline_execution_id", "candidate_execution_id"), runs[key], strict=True)
            )
            return {"field_id": w.field[key], "planned": {}, "actual": {},
                    "irrigation_comparison": pair}  # fmt: skip

        path = "/api/v1/outcome/measure"
        for who, key in (("a", "a"), ("owner", "b")):
            compared = (await w.ok(who, "POST", path, body(key)))["irrigation_comparison"]
            pair = [compared["baseline_execution_id"], compared["candidate_execution_id"]]
            assert pair == runs[key], (who, compared)
        missing = (404, "IRRIGATION_COMPARISON_EVIDENCE_NOT_FOUND")
        await w.refused("a", missing, "POST", path, body("b"))

    _run(monkeypatch, "on", case)


# ── the routes that make a decision out of a field's advice ──────────────────────────────────
@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
def test_a_weather_recommendation_is_kept_for_a_field_the_caller_may_write(monkeypatch, flag):
    from api.routers import weather

    async def plan(**_kwargs):
        return {"operations": [WINDOW], "recommended_now": [WINDOW], "top_recommendation": WINDOW}

    monkeypatch.setattr(weather, "weather_operation_plan", plan)

    async def case(w):
        await w.admin.execute(
            "UPDATE fields SET geom = ST_GeomFromText($1, 4326) WHERE tenant_id = $2::uuid",
            RING,
            w.tenant,
        )

        def ask(key):
            body = {"field_id": w.field[key], "lat": 15.302, "lon": 44.202, "dry_run": False}
            return "POST", "/api/v1/weather/recommendations/from-operation-plan", body

        if flag:
            hidden = await w.ask("a", *ask("b"))
            assert hidden.status_code == 404, hidden.text
            await w.refused("a", NO_FARM, *ask("none"))
        else:
            for key in ("b", "none"):
                await w.ok("nobody", *ask(key))
        await w.ok("a", *ask("a"))

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])
async def test_irrigation_advice_is_sent_for_approval_from_a_granted_farm_only(
    monkeypatch, decisions, flag
):
    """A field with no farm is readable, so its advice is made; the decision is not stored."""
    from api import farm_scope
    from core.canonical_schemas import UserRole

    monkeypatch.setattr(farm_scope, "_present", False)
    monkeypatch.delenv(farm_scope.FLAG, raising=False)
    if flag:
        monkeypatch.setenv(farm_scope.FLAG, flag)
    async with _Farm(monkeypatch, decisions) as farm:
        manager = farm.people["planner"]
        manager.role = UserRole.MANAGER
        await farm.root_policy()
        field, name = await farm.watered_field(), f"fd-{uuid.uuid4().hex[:8]}"
        path = f"/api/v1/fields/{field}/irrigation-recommendation"
        asked = {"submit_to_decision": True, "manual_execution": farm.declared(field, 0.8)}

        async def stored():
            return await farm.admin.fetchval(
                "SELECT count(*) FROM irrigation_system_specifications WHERE tenant_id = $1::uuid",
                farm.tenant,
            )

        async def queued():
            page = await farm.call("GET", "/api/v1/decisions/review-queue", person="reviewer")
            return page["count"]

        for body in ({"submit_to_decision": True}, asked):
            answer = await farm.call("POST", path, body, expect=403 if flag else 200)
            if flag:
                assert answer["detail"]["reason_code"] == "farm_access_denied"
                assert (await stored(), await queued()) == (0, 0)
            else:
                assert answer["approval_state"] == "pending_approval"
        if not flag:
            return
        await farm.admin.execute(
            "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
            name,
            farm.tenant,
        )
        await farm.admin.execute("UPDATE fields SET farm_id = $2 WHERE field_id = $1", field, name)
        await farm.call("POST", path, asked, expect=404)
        await farm.admin.execute(
            "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, is_active, granted_by)"
            " VALUES ($1::uuid, $2, $3, true, 'test:f180-n06')",
            farm.tenant,
            manager.user_id,
            name,
        )
        answer = await farm.call("POST", path, asked)
        assert answer["approval_state"] == "pending_approval"
        assert (await stored(), await queued()) == (1, 1)


def test_a_command_that_names_one_thing_and_another_farms_field_is_hidden(monkeypatch):
    async def case(w):
        name = f"thing-{w.tag}"
        await _command(w, {"entity_id": name, "field_id": w.field["b"]})
        for who, count in (("a", 0), ("owner", 1)):
            told = await w.ok(who, "GET", f"/api/v1/lineage/anything/{name}")
            assert told["commands_count"] == count, who

    _run(monkeypatch, "on", case)


def test_a_ledger_row_of_another_farm_cannot_be_linked(monkeypatch):
    async def case(w):
        monkeypatch.setenv("FEATURE_UNIFIED_LINEAGE", "1")
        for key in ("b", "a"):
            row = f"led-{key}-{w.tag}"
            await w.admin.execute(
                "INSERT INTO execution_ledger (ledger_id, tenant_id, decision_id, field_id,"
                " action_type, outcome, content_hash)"
                " VALUES ($1, $2::uuid, 'd', $3, 'irrigate', 'executed', $1)",
                row,
                w.tenant,
                w.field[key],
            )
            link = ("POST", "/api/v1/lineage/link")
            body = {"ref_type": "execution", "ref_id": row, "lineage_id": f"lin-{w.tag}"}
            if key == "b":
                await w.refused("a", (404, "LINEAGE_REF_NOT_FOUND"), *link, body)
            else:
                await w.ok("a", *link, body)

    _run(monkeypatch, "on", case)


def test_an_opening_that_names_two_fields_needs_both(monkeypatch, decisions):
    async def case(w):
        from api import irrigation_runtime_orchestrator as orchestrator

        asked = []

        async def blocked(conn, *, tenant_id, field_id):
            asked.append(field_id)
            return "water_hazard"

        monkeypatch.setattr(orchestrator, "water_quality_action_blocker", blocked)
        candidate = await w.candidate("a")
        body = {
            "dispatch_authorization_id": "x",
            "execution_plan_id": "p",
            "decision_id": candidate["decision_id"],
            "target_type": "equipment",
            "target_id": "v1",
            "operation_type": "irrigation",
            "command_payload": {
                "command": "OPEN",
                "field_id": w.field["a"],
                "device_id": "v1",
                "payload": {"field_id": w.field["b"]},
            },
            "idempotency_key": "k",
        }
        await w.refused("a", NO_FIELD, "POST", "/api/v1/dispatch-authorizations/x/execute", body)
        assert asked == []

    _run(monkeypatch, "on", case, decisions)


def test_the_groups_of_the_whole_tenant_are_not_told_to_one_farm(monkeypatch):
    async def case(w):
        from api import decision_service_client as client

        async def dataset(**_):
            return {
                "authoritative": True,
                "persisted": True,
                "read_only": True,
                "model_id": "m",
                "feature_set_id": None,
                "count": 2,
                "weighted_success_rate": 0.5,
                "dataset_fingerprint": "whole",
                "agronomic_cohorts": {"of-b": 1},
                "agronomic_cohort_fingerprint": "whole",
                "by_decision_type": {},
                "items": [
                    {
                        "field_id": w.field[key],
                        "decision_type": "irrigation",
                        "weight": 1.0,
                        "success": True,
                    }
                    for key in ("a", "b")
                ],
            }

        monkeypatch.setattr(client, "get_calibration_dataset", dataset)
        path = "/api/v1/learning/calibration-dataset"
        assert (await w.ok("a", "GET", path, model_id="m"))["agronomic_cohorts"] is None

    _run(monkeypatch, "on", case)


@pytest.mark.parametrize("what", ["decision_id", "execution_plan_id", "dispatch_authorization_id"])
def test_a_mismatch_is_told_to_a_manager_as_not_found(monkeypatch, what):
    """Else the answer says that the other farm's record exists."""
    _platform()
    from types import SimpleNamespace

    from api import farm_scope
    from fastapi import HTTPException

    monkeypatch.setenv(farm_scope.FLAG, "on")
    manager, owner = SimpleNamespace(role="manager"), SimpleNamespace(role="owner")
    for detail in (f"{what}_mismatch", {"detail": f"{what}_mismatch"}):
        with pytest.raises(HTTPException) as told:
            farm_scope.refuse_mismatch(manager, HTTPException(409, detail), "decision_not_found")
        assert told.value.status_code == 404 and "mismatch" not in str(told.value.detail)
        assert farm_scope.refuse_mismatch(owner, HTTPException(409, detail), "x") is None


def test_a_field_that_moves_while_the_queue_is_read_keeps_its_dispatch(monkeypatch):
    async def case(w):
        row = (await _dispatches(w, ("a",)))["a"]
        async with w.admin.transaction():
            await w.admin.execute(
                "UPDATE fields SET farm_id = $2 WHERE field_id = $1", w.field["a"], w.farm["b"]
            )
            taken = asyncio.create_task(w.ask("a", "POST", "/api/v1/decision/dispatch/consume"))
            waits = (
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            )
            async with asyncio.timeout(10):
                while not await w.admin.fetchval(waits):
                    assert not taken.done(), "the reader did not wait for the field"
                    await asyncio.sleep(0.02)
        assert _code(await taken) == NO_FIELD
        state = "SELECT exec_status FROM dispatch_decisions WHERE decision_id = $1"
        assert await w.admin.fetchval(state, row) == "queued"

    _run(monkeypatch, "on", case)


def test_dispatches_asked_for_by_field_follow_the_grants(monkeypatch):
    async def case(w):
        ids = await _dispatches(w)
        path = "/api/v1/decision/dispatch/decisions"
        for who, key, found in (("a", "b", False), ("a", "a", True), ("owner", "b", True)):
            page = await w.ok(who, "GET", path, field_id=w.field[key])
            assert (ids[key] in str(page)) is found, (who, key)

    _run(monkeypatch, "on", case)


def test_an_outcome_recorded_on_another_farms_field_is_not_explained(monkeypatch):
    async def case(w):
        monkeypatch.setenv("FEATURE_DECISION_STUDIO", "1")
        name = f"dec-{w.tag}"
        await w.admin.execute(
            "INSERT INTO decision_record (decision_id, tenant_id, field_id, decision_type,"
            " decision_value) VALUES ($1, $2::uuid, $3, 'irrigation', '{}')",
            name,
            w.tenant,
            w.field["a"],
        )
        for key in ("a", "b"):
            await w.admin.execute(
                "INSERT INTO outcome_record (outcome_id, tenant_id, decision_id, field_id, planned,"
                " actual, metrics) VALUES ($1, $2::uuid, $3, $4, '{}', '{}', '{}')",
                f"out-{key}-{w.tag}",
                w.tenant,
                name,
                w.field[key],
            )
        for who, seen in (("a", {"a"}), ("owner", {"a", "b"})):
            text = str(await w.ok(who, "GET", f"/api/v1/decision/{name}/explain"))
            assert {key for key in ("a", "b") if f"out-{key}-{w.tag}" in text} == seen, who

    _run(monkeypatch, "on", case)


@pytest.mark.parametrize("flag", ["on", None])
def test_calibration_summary_has_only_granted_counts_and_no_private_rows(monkeypatch, flag):
    async def case(w):
        from api import decision_service_client as client

        path = "/api/v1/learning/calibration-dataset"
        whole = {
            "tenant_id": str(w.tenant),
            "authoritative": True,
            "persisted": True,
            "read_only": True,
            "model_id": "m",
            "feature_set_id": None,
            "count": 3,
            "dataset_fingerprint": "private",
            "items": [
                {"field_id": w.field[key], "weight": 1.0, "actual": {"private": True}}
                for key in ("a", "b", "none")
            ],
        }

        async def dataset(**_kwargs):
            return whole

        monkeypatch.setattr(client, "get_calibration_dataset", dataset)
        for who, count in (("owner", 3), ("a", 1), ("nobody", 0)):
            data = await w.ok(who, "GET", path, model_id="m", summary_only=True)
            assert data == {
                "tenant_id": str(w.tenant),
                "authoritative": True,
                "persisted": True,
                "read_only": True,
                "model_id": "m",
                "feature_set_id": None,
                "count": count,
                "scoped_only": who != "owner",
                "summary_only": True,
            }
        whole["tenant_id"] = "another"
        response = await w.ask("owner", "GET", path, model_id="m", summary_only=True)
        assert response.status_code == 503 and "private" not in response.text

    _run(monkeypatch, flag, case)
