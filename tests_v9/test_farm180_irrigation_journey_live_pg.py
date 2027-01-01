"""The irrigation journey of a 180 ha farm, end to end, live PostgreSQL.

Evidence, advice, decision, authorization, reservation, OPEN and CLOSE, measured use, water
ledger, settlement, the next advice, and the outcome kept for learning. The purpose is to find
where the loop is open, so a link that product code does not make is written down, not hidden:

* ``CARRIED`` names every value this test had to carry by hand, and the full loop asserts that
  list exactly. Closing a link in the product makes the list wrong, which is the signal to edit it.
* ``xfail(strict=True)`` marks a step the journey needs and the product does not do; it carries the
  gap's name and turns red the day the product does it. Other gaps are asserted as they are today.

Real here: the platform's HTTP routes over ASGI with signed access tokens, decision-service and
weather-service as processes, actuator-service's dispatch and ack code, the daily ledger worker,
the settlement sweep as the scheduler registers it, and PostgreSQL under the restricted role.

Simulated, at the narrowest edge: the MQTT broker, the valve (its signed acks), the meter (rows in
``device_telemetry``), the weather provider's forecast and archive, soil-service's measured
profile (two tests), the NATS delivery to the learning worker, and time: the run is dated
yesterday by moving its command rows, so that "tomorrow's" advice can be asked for today. Fields,
devices, wells, seasons and the first days of the ledger are rows inserted by the test. The budget
and the water results are synthetic. No valve, meter, broker or weather provider is certified.

Requires TEST_DATABASE_URL (restricted role) and TEST_DATABASE_ADMIN_URL.
FARM180_JOURNEY_CERTIFICATION_REQUIRED=1 turns every skip into a failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import functools
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

_CERTIFICATION_REQUIRED = os.getenv("FARM180_JOURNEY_CERTIFICATION_REQUIRED") == "1"
pytestmark = [
    pytest.mark.integration,
    # On the tests, not on the module: a module skipped at collection is a skip in the unit job too.
    pytest.mark.skipif(
        not _CERTIFICATION_REQUIRED
        and not (os.getenv("TEST_DATABASE_ADMIN_URL") and os.getenv("TEST_DATABASE_URL")),
        reason="needs TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL (live DB, restricted role)",
    ),
]
if _CERTIFICATION_REQUIRED:  # the imported fixtures read their own switches at import
    os.environ.setdefault("AUTOMATIC_AS_APPLIED_CERTIFICATION_REQUIRED", "1")
    os.environ.setdefault("AQUIFER_BUDGET_CERTIFICATION_REQUIRED", "1")

import asyncpg  # noqa: E402
import httpx  # noqa: E402
from test_aquifer_budget_live_pg import (  # noqa: E402
    _insert_budget,
    _scope,
    _seed_governed_path,
)
from test_manual_irrigation_reservation_live_pg import (  # noqa: E402
    AQUIFER,
    AUTHORITY,
    manual_live,  # noqa: F401 — fixture
)

from shared import automatic_irrigation_run as automatic_run  # noqa: E402
from tests_v9.test_automatic_as_applied_producer_live_pg import _TZ, _local_noon  # noqa: E402
from tests_v9.test_automatic_irrigation_reservation_sweep_live_pg import WellWorld  # noqa: E402
from tests_v9.test_automatic_settlement_sweep_live_pg import (  # noqa: E402
    MIN,
    _today,
    decision_service,  # noqa: F401 — fixture
)

ROOT = Path(__file__).resolve().parents[1]
UTC = dt.UTC
HOUR = 60 * MIN
MANUAL = "/api/v1/irrigation/engineering"
JWT_SECRET = "farm180-journey-" + uuid.uuid4().hex
RUN_FLAGS = (automatic_run.FLAG, automatic_run.RUNNER_FLAG)

# ── the hand calculation ────────────────────────────────────────────────────────────────────
# 1 mm over 1 ha is 10 m3. A field stores what infiltrates: gross mm x its efficiency (0.80).
#
# Field A, 4 ha: a 3 mm gross dose is 3 x 4 x 10 = 120 m3, which 240 m3/h (two wells of 33 L/s)
# deliver in 120 / 240 h = 30 min, exactly the longest opening the valve accepts (1800 s).
# The valve is closed at 25 min and the meter reads 100 m3: 100 / (4 x 10) = 2.5 mm gross,
# 2.5 x 0.80 = 2.0 mm stored. The depletion goes 64 -> 62 mm and the advised refill, 80 % of it,
# 51.2 -> 49.6 mm. Of the 120 m3 reserved, 100 are used and 20 go back to the aquifer.
A_DOSE_MM, A_DOSE_M3, A_USED_M3, A_STORED_MM = 3.0, 120, 100, 2.0
# Field B, 56 ha, by a person: a light daily pivot pass. Depletion 2 mm (the test's own shallow
# root zone), refill 1.6 mm net, so 1.6 / 0.80 = 2 mm are pumped: 2 x 56 x 10 = 1120 m3, which is
# 160 m3/h over 7 hours. The meter reads 1100 m3: 1100 / 560 = 1.964 mm gross, 1.571 mm stored.
# The day's share cannot serve A and B at once: 1221 - 120 = 1101 < 1120. It can once A has settled
# at what it used: 1221 - 100 = 1121 >= 1120. The 20 m3 returned are what lets B in.
B_REFILL_MM, B_GROSS_MM, B_M3, B_USED_M3 = 1.6, 2.0, 1120, 1100
SHARE_M3 = 1221
ROUNDING = Decimal("0.01")  # a reserved flow is rounded up to 1e-4 m3/h

# ── what no code carries from one step to the next ──────────────────────────────────────────
# name: (what the test did by hand, where the product stops)
CARRIED = {
    "dose": (
        "gross mm of the plan: the advice says net refill mm and nothing divides by efficiency",
        "decision_review.py:188 ExecutionPlanRequest.constraints is free-form",
    ),
    "duration": (
        "seconds of the OPEN from m3 and the well's flow",
        "WATER-DECISION-BRIDGE-IRRIGATE-WITHOUT-DURATION-01, water_decision_bridge.py:283",
    ),
    "window": ("start and end of the plan", "decision_review.py:184"),
    "valve": ("the field's valve as the plan's target", "decision_review.py:187"),
    "evidence_ids": (
        "weather and resource snapshot ids of the authorization, never resolved",
        "decision-service main.py:1592 _refuse_malformed_snapshot_ids",
    ),
    "close": (
        "the CLOSE, through a second decision, approval, plan and authorization, because the runs"
        " here are placed in the past",
        "the actuator sends it itself when FEATURE_ACTUATOR_END_CLOSE is on",
    ),
    "no_other_water_today": (
        "a person's report of 0 mm, without which the next day has no advice",
        "phase_runtime_workers.py: irrigation_unobserved",
    ),
}


def _id(person: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"farm180/{person}"))


class GapStillOpen(Exception):
    """Raised only by the last line of an ``xfail`` test, so a broken setup is not a pass."""


@pytest.fixture(scope="module")
def signed_identities():
    """One signing secret for the platform and decision-service, which then verifies who
    approves (ADR-0053) instead of taking the platform's word."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SAHOOL_JWT_SECRET", JWT_SECRET)
        mp.setenv("JWT_SECRET", JWT_SECRET)
        # Collection of device tests can initialize the platform before this
        # fixture. Keep both services on this test's ephemeral key in that case.
        # The context restores both cached values after the journey.
        runtime = sys.modules.get("api.platform_runtime")
        if runtime is not None and not runtime.JWT_PUBLIC_KEY:
            mp.setattr(runtime, "JWT_SECRET", JWT_SECRET)
            mp.setattr(runtime, "JWT_VERIFY_KEY", JWT_SECRET)
        mp.setenv("DECISION_REQUIRE_SIGNED_APPROVER", "true")
        mp.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "true")  # production's default
        for flag in RUN_FLAGS:  # read by the decision-service process when it starts
            mp.setenv(flag, "true")
        yield JWT_SECRET


@pytest.fixture(scope="module")
def weather_service():
    """The real weather-service process: it computes ET0 and is never asked for a forecast."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--port", str(port)]
        + ["--log-level", "warning"],
        cwd=ROOT / "services" / "weather-service",
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(150):
            assert process.poll() is None, "weather-service did not start"
            try:
                httpx.get(f"{url}/healthz", timeout=2, trust_env=False)
                break
            except httpx.HTTPError:
                time.sleep(0.2)
        yield url
    finally:
        process.terminate()
        process.wait(timeout=20)


class Farm(WellWorld):
    """180 ha: A 4, B 56 and C 40 ha and the zones of E (30 + 20) on two wells of one aquifer,
    D 30 ha on a saline source. C has a valve and no meter; D is the only field with a limit."""

    AREAS = {"A": 4.0, "B": 56.0, "C": 40.0, "D": 30.0, "E": 50.0}
    PEOPLE = {
        "agronomist": "agronomist",
        "approver": "manager",
        "authorizer": "manager",
        "operator": "manager",
        "verifier": "manager",
        "viewer": "viewer",
    }

    def __init__(self, monkeypatch, service, weather_url, ctx):
        super().__init__(monkeypatch, service, ctx)
        self.weather_url = weather_url
        self.carried: list[str] = []
        # The clock is the real one, so the share is today's; the device evidence of a run is
        # dated yesterday noon (_local_noon), which leaves a whole ledger day before the advice.
        now = dt.datetime.now(UTC)
        self.period = (now - 2 * HOUR, now + 22 * HOUR)

    async def __aenter__(self):
        await super().__aenter__()
        from api import (
            main,
            weather_service_client,
        )
        from api.routers import irrigation_recommendation

        self.main, tag = main, uuid.uuid4().hex[:8]
        self.fields = {
            "A": self.field_id,
            "B": self.ctx["f2"],
            "C": f"farm180-c-{tag}",
            "D": self.ctx["other"],
            "E": f"farm180-e-{tag}",
        }
        self.valves = {"A": self.actuator}
        self.seasons = {"A": self.season_id}
        for key, field in self.fields.items():
            await self._field(key, field, tag)
        await self._pipes()
        for key, value in {
            "WEATHER_SERVICE_URL": self.weather_url,
            "SOIL_SERVICE_URL": "http://127.0.0.1:1",
            "WATER_LEDGER_AUTO_ENABLED": "1",
            "SAHOOL_ENV": "development",
        }.items():
            self.mp.setenv(key, value)
        self.mp.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)
        self.mp.setattr(
            irrigation_recommendation,
            "_field_weather_snapshot",
            functools.partial(
                weather_service_client.field_irrigation_weather_snapshot,
                forecast_loader=self._forecast,
            ),
        )
        self.mp.setattr(weather_service_client, "get_weather_forecast", self._forecast)
        self.mp.setattr(weather_service_client, "get_weather_historical", self._archive)
        self.platform = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://platform",
        )
        # The jobs role of the daily worker: BYPASSRLS, on the tables the worker writes.
        await self.admin.execute(
            "GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO"
            f' "{self.jobs_role}"; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO'
            f' "{self.jobs_role}"'
        )
        return self

    async def __aexit__(self, *exc):
        try:
            await self.platform.aclose()
            # The base fixture deletes fields with cascades disabled. Clean
            # dependent rows created by alerts and field-state refreshes first.
            for table in (
                "alerts",
                "field_state",
                "seasons",
                "management_zones",
                "irrigation_water_quality_samples",
            ):
                await self._planted(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", self.tenant)
        finally:
            await super().__aexit__(*exc)

    async def _field(self, key: str, field: str, tag: str):
        """One field with its season, valve and three ledger days (depletion mm): the balance a
        person entered, which every field needs before its first automatic irrigation, and two
        days the worker computed on it."""
        if key != "A":  # A's row, valve, meter and ledger days come from the shared harness
            await self.admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, area_ha,"
                " irrigation_efficiency_pct) VALUES ($1, $1, $2::uuid, 15.3, 44.2, 'wheat', 1, 80)",
                field,
                self.tenant,
            )
        await self.admin.execute(
            "UPDATE fields SET area_ha = $2, elevation_m = 2300 WHERE field_id = $1",
            field,
            self.AREAS[key],
        )
        self.seasons.setdefault(key, f"farm180-s-{key.lower()}-{tag}")
        await self.admin.execute(
            "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date, status)"
            " VALUES ($1, $2::uuid, $3, '[\"wheat\"]'::jsonb, $4, 'active')",
            self.seasons[key],
            self.tenant,
            field,
            _today() - dt.timedelta(days=70),
        )
        if key not in self.valves:
            self.valves[key] = f"farm180-valve-{key.lower()}-{tag}"
            await self.add_device(self.valves[key], "actuator", self.tenant, field)
            await self.admin.execute(
                "UPDATE iot_devices SET status = 'online', last_seen_at = now()"
                " WHERE device_id = $1",
                self.valves[key],
            )
        await self.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", field)
        taw, raw, depletions = (4, 2, (1, 1.5, 2)) if key == "B" else (120, 60, (56, 60, 64))
        # B's row of today is already written, so its evidence outlives a seven hour plan.
        days = (2, 1, 0) if key == "B" else (3, 2, 1)
        for days_ago, depletion in zip(days, depletions, strict=True):
            await self.admin.execute(
                "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm,"
                " deficit_mm, decision, confidence, created_by, etc_mm, irrigation_mm, rain_mm,"
                " rain_source, taw_mm, raw_mm) VALUES ($1::uuid, $2, $3, $4, $4,"
                " $7, 0.7, $8, $9, 0, 0, 'station_observed', $5, $6)",
                self.tenant,
                field,
                # canonical_water_state.py refuses a row dated after today in UTC, which the
                # field's own day is between 21:00 and 24:00 UTC.
                min(_today(), dt.datetime.now(UTC).date()) - dt.timedelta(days=days_ago),
                depletion,
                taw,
                raw,
                None if days_ago == days[0] else "auto:daily_balance",
                "farm180-operator" if days_ago == days[0] else "water-balance-auto",
                0.5 if key == "B" else 4.0,
            )

    async def _pipes(self):
        """C and E draw on the second well of the shared source, D on the saline one."""
        for key, origin in (("C", "n2"), ("E", "n2"), ("D", "n3")):
            node = f"valve_{key}"
            self.ctx[node] = uuid.uuid4()
            await self.admin.execute(
                "INSERT INTO irrigation_hydraulic_nodes (id, tenant_id, project_id, node_type,"
                " elevation_m) VALUES ($1, $2, $3, 'valve', 0)",
                self.ctx[node],
                self.ctx["tenant"],
                self.ctx["project"],
            )
            if key != "D":
                await self.admin.execute(
                    "INSERT INTO field_irrigation_source_assignments (tenant_id, field_id,"
                    " water_source_id, valid_from) VALUES ($1, $2, $3, now() - interval '9 days')",
                    self.ctx["tenant"],
                    self.fields[key],
                    self.ctx["source"],
                )
            await _seed_governed_path(
                self.ctx, ("field", self.fields[key]), origin=origin, terminal=node
            )

    # ── the weather provider (simulated): the same dry day, every day ──
    @staticmethod
    async def _forecast(_lat, _lon, *, days=7, **_kw):
        day = {
            "temp_max_c": 28.0,
            "temp_min_c": 12.0,
            "precipitation_mm": 0.0,
            "rh_mean_pct": 40.0,
            "wind_mean_10m_ms": 3.0,
            "solar_radiation_mj_m2": 22.0,
        }
        first_date = _today()
        return {
            "source": "open-meteo",
            "timezone": _TZ,
            "model": "best_match",
            "source_kind": "model_grid_cell",
            "source_snapshot_id": "farm180-forecast",
            "days": [
                {"date": (first_date + dt.timedelta(days=k)).isoformat(), **day}
                for k in range(days)
            ],
        }

    async def _archive(self, _lat, _lon, *, start_date, end_date, tenant_id=None):
        return {"source": "open-meteo-archive", "model": "era5", "days": []}

    # ── people ──
    def token(self, person: str, tenant: str | None = None) -> str:
        from core.canonical_schemas import UserRole, UserSchema

        return self.main.create_token(
            UserSchema(
                user_id=_id(person),
                tenant_id=tenant or self.tenant,
                role=UserRole(self.PEOPLE[person]),
                name_ar="u",
            )
        )

    async def call(self, person, method, path, body=None, *, tenant=None, params=None, expect=200):
        """One HTTP request to the platform as ``person``, with a signed access token."""
        response = await self.platform.request(
            method,
            path,
            json=body,
            params=params,
            headers={"Authorization": f"Bearer {self.token(person, tenant)}"},
        )
        assert response.status_code == expect, (path, response.status_code, response.text[:600])
        return response.json()

    async def measured_soil(self, *, capacity=0.27, wilting=0.12):
        """The farm gets what the product prefers: a measured soil profile and a root policy."""
        self.soil = {"field_capacity": capacity, "wilting_point": wilting, "infiltration": 20}
        from api import canonical_root_zone_profile, canonical_water_state

        self.mp.setattr(canonical_water_state, "get_weather_forecast", self._forecast)
        self.mp.setattr(canonical_root_zone_profile, "get_soil_hydraulic_profile", self._soil)
        await self.admin.execute(
            "INSERT INTO crop_root_policies (tenant_id, crop_id, initial_depth_m, maximum_depth_m,"
            " policy_version, evidence_ids, status, valid_from) VALUES ($1, 'wheat', 0.3, 1.0,"
            " 'farm180-1', '[\"farm180-root-survey\"]', 'validated', now() - interval '1 day')",
            self.ctx["tenant"],
        )

    async def _soil(self, *, tenant_id, field_id):
        """soil-service's measured profile (simulated): one loam layer from a laboratory."""
        measured = {"origin": "measured", "confidence": 0.95}
        return {
            "profile_id": f"farm180-soil-{field_id}",
            "source_soil_profile_hash": "f" * 64,
            "generated_at": dt.datetime.now(UTC).isoformat(),
            "executable": True,
            "layers": [
                {
                    "depth_from_cm": 0,
                    "depth_to_cm": 150,
                    **{name: {"value": value, **measured} for name, value in self.soil.items()},
                }
            ],
        }

    async def advice(self, key: str, *, submit=False, **declared) -> dict:
        return await self.call(
            "agronomist",
            "POST",
            f"/api/v1/fields/{self.fields[key]}/irrigation-recommendation",
            {"submit_to_decision": submit, **declared},
        )

    # ── decision -> authorization -> command, through the platform's routes ──
    async def queued(self, decision_id: str) -> dict:
        queue = await self.call("approver", "GET", "/api/v1/decisions/review-queue")
        return next(i for i in queue["items"] if i["decision_id"] == decision_id)

    async def review(self, decision_id: str, action="approve", person="approver") -> dict:
        """The approver signs the version shown in the queue."""
        item = await self.queued(decision_id)
        value = json.loads(item["decision_value"])
        body = {
            "action": action,
            "reason": "seen",
            "candidate_lineage_id": value["candidate_lineage_id"],
            "decision_value_digest": item["decision_value_digest"],
            "expected_state": "pending_approval",
            "idempotency_key": f"r-{decision_id}",
            "policy_version": "p1",
        }
        path = f"/api/v1/decisions/{decision_id}/review"
        done = await self.call(person, "POST", path, body)
        return {**done, "body": body, "path": path}

    async def authorize(
        self, key, decision_id, review, *, mm=None, start, end, zones=None, evidence="w1", plan=None
    ) -> dict:
        """The plan of an approved decision and the authorization to dispatch it."""
        lineage = review["candidate_lineage_id"]
        plan_body = {
            "review_id": review["review_id"],
            "candidate_lineage_id": lineage,
            "operation_type": "irrigation",
            "planned_start": start.isoformat(),
            "planned_end": end.isoformat(),
            "target_zone_ids": zones or [self.fields[key]],
            "required_resources": [{"type": "irrigation_device", "target_id": self.valves[key]}],
            "constraints": {"max_irrigation_mm": mm} if mm else {},
            "idempotency_key": f"p-{decision_id}",
            **(plan or {}),
        }
        plan_path = f"/api/v1/decisions/{decision_id}/execution-plan"
        plan = await self.call("approver", "POST", plan_path, plan_body)
        body = {
            "decision_id": decision_id,
            "review_id": review["review_id"],
            "candidate_lineage_id": lineage,
            "policy_version": "p1",
            "weather_snapshot_id": evidence,
            "resource_snapshot_id": "r1",
            "idempotency_key": f"a-{decision_id}",
        }
        path = f"/api/v1/execution-plans/{plan['execution_plan_id']}/authorize-dispatch"
        done = await self.call("authorizer", "POST", path, body)
        return {
            "tenant": self.tenant,
            "device": self.valves[key],
            "decision_id": decision_id,
            "plan_id": plan["execution_plan_id"],
            "authorization_id": done["dispatch_authorization_id"],
            "operation": plan_body["operation_type"],
            "steps": [(plan_path, plan_body, "approver"), (path, body, "authorizer")],
        }

    async def execute(
        self, key, req, verb="open", duration=1800, expect=200, zone=None, again=""
    ) -> dict:
        payload = {"execution_plan_id": req["plan_id"]}
        if verb == "open":
            payload["duration_sec"] = duration
            if req.get("wire_id"):
                payload["idempotency_key"] = req["wire_id"]
        command = {
            "device_id": req["device"],
            "command": verb,
            "field_id": self.fields[key],
            "payload": payload,
        }
        body = {
            "dispatch_authorization_id": req["authorization_id"],
            "execution_plan_id": req["plan_id"],
            "decision_id": req["decision_id"],
            "target_type": "equipment",
            "target_id": req["device"],
            "operation_type": req["operation"],
            "command_payload": command | ({"zone_id": zone} if zone else {}),
            "idempotency_key": f"x-{req['decision_id']}-{verb}{again}",
        }
        path = f"/api/v1/dispatch-authorizations/{req['authorization_id']}/execute"
        answer = await self.call("operator", "POST", path, body, expect=expect)
        if expect == 200:
            req["command_id"] = answer["execution_request_id"]
            req["steps"].append((path, body, "operator"))
        return answer

    async def prepared(self, key, *, mm, opened, zones=None) -> tuple[dict, dict]:
        """Advice, a person's approval, a plan and an authorization for one opening."""
        advice = await self.advice(key, submit=True)
        assert advice.get("approval_state") == "pending_approval", advice
        review = await self.review(advice["decision_id"])
        self.carried += ["dose", "window", "valve", "evidence_ids"]
        req = await self.authorize(
            key,
            advice["decision_id"],
            review,
            mm=mm,
            start=opened,
            end=dt.datetime.now(UTC) + HOUR,
            zones=zones,
            evidence=advice["et0"]["weather_snapshot_id"],
        )
        req["steps"].insert(0, (review["path"], review["body"], "approver"))
        return advice, req

    async def opened(self, key, *, mm, at, duration=1800, **kw) -> dict:
        """The whole way to an open valve: the device has acknowledged the OPEN at ``at``."""
        req = (await self.prepared(key, mm=mm, opened=at, **kw))[1]
        self.carried.append("duration")
        req["execute"] = await self.execute(key, req, duration=duration)
        assert await self.dispatch() == 1
        await self.device_ack(req, at)
        return req

    async def close_request(self, key) -> dict:
        """A person's CLOSE, through a decision of its own: the run it ends lies in the past, so
        the actuator's own CLOSE at the end of the duration (its test is below) is not asked."""
        self.carried.append("close")
        tag = f"close-{uuid.uuid4().hex}"
        recorded = await self._post(
            "/v1/decisions/record",
            {
                "field_id": self.fields[key],
                "decision_type": "irrigation",
                "stage": "candidate",
                "decision_value": {"candidate_lineage_id": tag, "action": "close"},
                "created_by": "the-test",
            },
            self.tenant,
        )
        review = await self.review(recorded["decision_id"])
        now = dt.datetime.now(UTC)
        req = await self.authorize(key, recorded["decision_id"], review, start=now, end=now + HOUR)
        await self.execute(key, req, "close")
        return req

    async def closed(self, key, at) -> dict:
        req = await self.close_request(key)
        assert await self.dispatch() == 1
        await self.device_ack(req, at)
        return req

    # ── a person irrigates field B ──
    async def manual_plan(
        self, *, hours=7, m3=B_M3, depth=B_GROSS_MM, expect=200, decided=None, created=200
    ):
        """Advice, approval and plan of field B, and the execution of it for the operator."""
        now = dt.datetime.now(UTC)
        window = (now - 4 * MIN, now + hours * HOUR)
        if not (decision := decided):
            advice = await self.advice("B", submit=True)
            assert advice["recommendation"]["target_refill_mm"] == pytest.approx(B_REFILL_MM)
            decision = advice["decision_id"]
        review = await self.review(decision)
        plan = await self.call(
            "approver",
            "POST",
            f"/api/v1/decisions/{decision}/execution-plan",
            {
                "review_id": review["review_id"],
                "candidate_lineage_id": review["candidate_lineage_id"],
                "operation_type": "manual_irrigation",
                "planned_start": window[0].isoformat(),
                "planned_end": window[1].isoformat(),
                "target_zone_ids": [self.fields["B"]],
                "constraints": {
                    "field_id": self.fields["B"],
                    "season_id": self.seasons["B"],
                    "system_id": "farm180-pivot",
                    "target_depth_mm": depth,
                    "target_volume_m3": m3,
                    "water_truth_digest": "e" * 64,  # any 64 hex digits are accepted
                },
                "idempotency_key": f"m-{decision}",
            },
            expect=expect,
        )
        if expect != 200:
            return plan
        self.manual_plan_id = plan["execution_plan_id"]
        return await self.manual_run(expect=created)

    async def manual_run(self, *, expect=200):
        """The execution of the last manual plan: its id, or the refusal to make one."""
        made = await self.call(
            "operator",
            "POST",
            f"{MANUAL}/manual-executions",
            {
                "execution_plan_id": self.manual_plan_id,
                "mode": "manual_measured",
                "idempotency_key": f"me-{self.manual_plan_id}",
            },
            expect=expect,
        )
        return made["execution_id"] if expect == 200 else made

    async def manual(self, execution_id, step, body=None, *, person="operator", expect=200):
        body = {"target_state": step} if body is None else body
        action = step if step in ("confirm", "verify", "reconcile") else "transition"
        path = f"{MANUAL}/manual-executions/{execution_id}/{action}"
        return await self.call(person, "POST", path, body, expect=expect)

    async def run_by_hand(self, execution, m3) -> dict:
        """Started, stopped, confirmed by the operator, verified and booked by another person."""
        await self.manual(execution, "started")
        await self.manual(execution, "stopped")
        return await self.booked_by_hand(execution, m3)

    async def confirmed_by_hand(self, execution, m3) -> dict:
        now, evidence = dt.datetime.now(UTC), "a" * 64
        confirmation = {
            "started_at": (now - 3 * MIN).isoformat(),
            "stopped_at": (now - MIN).isoformat(),
            "completion_ratio": 1,
            "meter_start_m3": 500,
            "meter_end_m3": 500 + m3,
            "evidence_digests": [evidence],
            "deviation_reason": "synthetic: seven hours of pumping are not simulated",
        }
        return await self.manual(execution, "confirm", {"confirmation": confirmation})

    async def booked_by_hand(self, execution, m3) -> dict:
        confirmed, evidence = await self.confirmed_by_hand(execution, m3), "a" * 64
        verification = {
            "as_applied_digest": confirmed["as_applied_digest"],
            "reviewer_id": _id("verifier"),
            "reviewed_at": dt.datetime.now(UTC).isoformat(),
            "evidence_digests": [evidence],
            "volume_verified": True,
            "timing_verified": True,
            "field_verified": True,
        }
        body = {"verification": verification}
        await self.manual(execution, "verify", body, person="verifier")
        return await self.manual(execution, "reconcile", {}, person="verifier")

    # ── books ──
    async def budget(self, share, source="source", aquifer=AQUIFER):
        await _insert_budget(
            self.ctx["approver"],
            self.ctx,
            share=str(share),
            source=self.ctx[source],
            kind="approved",
            aquifer=aquifer,
            authority=AUTHORITY,
            valid_from=self.period[0],
            valid_to=self.period[1] + dt.timedelta(days=1),
            period=self.period,
        )

    async def aquifer(self, key="A") -> tuple[Decimal, ...]:
        """(settled, reserved, used but not booked, remaining) of the field's aquifer, m3.

        Always checked: they add up to the share, and the first two equal what the reservation
        rows themselves say, so no m3 is counted twice or lost on the way.
        """
        from api.irrigation_source_binding import approved_aquifer_plan_budget
        from api.platform_runtime import tenant_connection

        now = dt.datetime.now(UTC)
        async with tenant_connection(self._user()) as conn:
            plan = await approved_aquifer_plan_budget(
                conn,
                tenant_id=self.tenant,
                field_id=self.fields[key],
                start=now + 2 * MIN,
                end=now + 3 * MIN,
            )
        (view,) = plan.periods
        assert view.deficit_m3 == 0
        books = (view.used_m3, view.unsettled_reserved_m3, view.unbooked_use_m3, view.remaining_m3)
        assert sum(books) == view.share_m3, books
        await _scope(self.admin, self.ctx["tenant"])
        settled, held = await self.admin.fetchrow(
            "SELECT COALESCE(sum(aquifer_settled_proven_m3), 0), COALESCE(sum(CASE WHEN r.state"
            " IN ('reserved', 'active') THEN reserved_flow_m3h * extract(epoch FROM"
            " upper(active_interval) - lower(active_interval))::numeric / 3600 END), 0)"
            "  FROM irrigation_resource_reservations r JOIN hydraulic_capacity_evaluations e"
            " USING (tenant_id, evaluation_id) WHERE tenant_id = $1 AND e.derating_factors"
            " -> 'period_volume_budgets' -> (r.resource_node_id::text) ->> 'shared_resource_id'"
            " = $2",
            self.ctx["tenant"],
            view.shared_resource_id,
        )
        assert settled == books[0] and abs(held - books[1]) < ROUNDING, (settled, held, books)
        return books

    async def held_rows(self) -> int:
        return await self.admin.fetchval(
            "SELECT count(*) FROM irrigation_resource_reservations WHERE tenant_id = $1",
            self.ctx["tenant"],
        )

    async def ledger(self, key, days_ago) -> dict:
        row = await self.admin.fetchrow(
            "SELECT depletion_mm::float, irrigation_mm::float, etc_mm::float, decision"
            " FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            self.fields[key],
            _today() - dt.timedelta(days=days_ago),
        )
        return dict(row) if row else {}

    async def next_morning(self):
        """The real daily worker writes today's row of every field of this farm."""
        from api.phase_runtime_workers import run_water_ledger_once

        assert await run_water_ledger_once(self.jobs_pool) >= len(self.fields)

    async def report_no_other_water(self, key, expect=200):
        self.carried.append("no_other_water_today")
        return await self.call(
            "operator",
            "POST",
            f"/api/v1/fields/{self.fields[key]}/water-ledger",
            {"ledger_date": _today().isoformat(), "irrigation_mm": 0},
            expect=expect,
        )

    async def completions(self, plan_id) -> list:
        return await self.admin.fetch(
            "SELECT event_id::text, event_type, tenant_id::text, payload FROM events"
            " WHERE tenant_id = $1 AND event_type = 'irrigation.execution.completed'"
            " AND $2 IN (entity_id, payload ->> 'execution_plan_id')",
            self.ctx["tenant"],
            plan_id,
        )

    async def envelope(self, event) -> dict:
        """The event as the outbox hands it to the learning worker."""
        from api.event_bus import outbox_envelope

        return outbox_envelope(
            await self.admin.fetchrow(
                "SELECT e.*, o.nats_subject FROM events e JOIN event_outbox o USING (event_id)"
                " WHERE e.event_id::text = $1",
                event["event_id"],
            )
        )

    async def decision_row(self, req) -> dict:
        conn = await asyncpg.connect(self.decision_dsn)
        try:
            row = await conn.fetchrow(
                "SELECT status, receipt_id, receipt_payload FROM decision_execution_requests"
                " WHERE execution_request_id = $1",
                req["command_id"],
            )
        finally:
            await conn.close()
        return dict(row)

    async def footprint(self) -> dict:
        """Row counts of everything a replay could have written twice."""
        platform = {
            table: await self.admin.fetchval(
                f"SELECT count(*) FROM {table} WHERE tenant_id = $1", self.ctx["tenant"]
            )
            for table in (
                "irrigation_resource_reservations",
                "device_commands_log",
                "as_applied_irrigation_runs",
                "as_applied_irrigation_receipts",
                "as_applied_irrigation_observations",
                "irrigation_water_ledger_reconciliations",
                "irrigation_manual_executions",
                "irrigation_manual_execution_events",
                "irrigation_manual_ledger_reconciliations",
                "water_ledger",
                "events",
            )
        }
        conn = await asyncpg.connect(self.decision_dsn)
        try:
            owner = {
                table: await conn.fetchval(
                    f"SELECT count(*) FROM {table} WHERE tenant_id = $1", self.ctx["tenant"]
                )
                for table in (
                    "decision_record",
                    "decision_reviews",
                    "decision_execution_plans",
                    "decision_dispatch_authorizations",
                    "decision_execution_requests",
                )
            }
        finally:
            await conn.close()
        return platform | owner


async def test_forecast_keeps_the_farm_calendar_across_utc_midnight(monkeypatch):
    from tests_v9.test_automatic_as_applied_producer_live_pg import _midday_zone

    collected = dt.datetime(2026, 12, 31, 23, 59, 25, tzinfo=UTC)
    requested = dt.datetime(2027, 1, 1, 0, 0, 17, tzinfo=UTC)
    zone = _midday_zone(collected)
    first = requested.astimezone(ZoneInfo(zone)).date()
    assert first == collected.date() != requested.date()
    # A second clock read would move the forecast to a different calendar day.
    clock = iter([first, first + dt.timedelta(days=1)])
    monkeypatch.setattr(sys.modules[__name__], "_TZ", zone)
    monkeypatch.setattr(
        sys.modules[__name__], "_today", lambda: next(clock, first + dt.timedelta(days=1))
    )

    forecast = await Farm._forecast(15, 44)
    assert forecast.get("timezone") == zone
    assert [day["date"] for day in forecast["days"]] == [
        (first + dt.timedelta(days=offset)).isoformat() for offset in range(7)
    ]


@pytest.fixture
async def farm(monkeypatch, signed_identities, decision_service, weather_service, manual_live):  # noqa: F811
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", "true")
    async with Farm(monkeypatch, decision_service, weather_service, manual_live) as live:
        yield live

    # Use the independent setup connection after all parent teardowns commit.
    for table in ("alerts", "field_state", "irrigation_manual_execution_events"):
        assert not await manual_live["admin"].fetchval(
            f"SELECT EXISTS (SELECT 1 FROM {table} WHERE tenant_id = $1::uuid)",
            manual_live["tenant"],
        ), f"Farm180 teardown left {table} rows behind"


async def _irrigate_a(farm, *, used=A_USED_M3, minutes=25) -> tuple[dict, dt.datetime]:
    """Field A yesterday at noon: 3 mm planned, closed after ``minutes``, metered ``used`` m3."""
    noon = _local_noon(1)
    run = await farm.opened("A", mm=A_DOSE_MM, at=noon)
    run["close"] = await farm.closed("A", noon + minutes * MIN)
    await farm.metered(noon - 2 * MIN, noon + (minutes + 2) * MIN, used)
    return run, noon


# ── 1. the loop on one field, every number followed ─────────────────────────────────────────
async def test_the_loop_closes_on_a_measured_field_and_the_next_advice_reads_the_water(farm):
    total = await farm.admin.fetchval(
        "SELECT sum(area_ha)::float FROM fields WHERE tenant_id = $1::uuid", farm.tenant
    )
    assert total == 180.0
    await farm.budget(SHARE_M3)
    before = await farm.advice("A")
    assert before["et0"]["method"] == "fao56_penman_monteith"
    assert before["inputs"]["applied_water_status"] == "recorded"
    assert before["inputs"]["depletion_mm"] == 64.0
    assert before["recommendation"]["target_refill_mm"] == pytest.approx(64 * 0.8)

    run, _ = await _irrigate_a(farm)
    held = run["execute"]["water_reservation"]
    assert A_DOSE_M3 <= Decimal(held["reserved_m3"]) < A_DOSE_M3 + ROUNDING
    used, reserved, unbooked, _ = await farm.aquifer()
    assert (used, unbooked) == (0, 0) and abs(reserved - A_DOSE_M3) < ROUNDING

    await farm.tick()  # the scheduler's own settlement task; no step of it is called here

    assert [b["m3"] for b in await farm.booked(run)] == [A_USED_M3]
    assert await farm.aquifer() == (A_USED_M3, 0, 0, SHARE_M3 - A_USED_M3)
    day = await farm.ledger("A", 1)
    assert day["irrigation_mm"] == pytest.approx(A_STORED_MM)
    assert day["depletion_mm"] == pytest.approx(64 - A_STORED_MM)
    after = await farm.advice("A")
    assert after["inputs"]["depletion_mm"] == pytest.approx(62.0)
    assert after["recommendation"]["target_refill_mm"] == pytest.approx(62 * 0.8)
    # The daily need is one day's ETc; it does not know the water applied, only the refill does.
    assert (
        after["recommendation"]["net_irrigation_mm"]
        == before["recommendation"]["net_irrigation_mm"]
    )

    # The next morning. FARM180-NEXT-DAY-ADVICE-NEEDS-A-ZERO-REPORT-01: the measured day is
    # known, but today's row says "irrigation not observed", so there is no advice at all until
    # a person reports that nothing else was applied today.
    await farm.next_morning()
    blind = await farm.advice("A")
    assert (blind["status"], blind["recommendation"]) == ("insufficient_data", None)
    assert blind["inputs"]["applied_water_status"] == "unrecorded"
    await farm.report_no_other_water("A")
    await farm.next_morning()
    today = await farm.ledger("A", 0)
    etc = today["etc_mm"]
    assert etc == pytest.approx(before["et0"]["et0_mm"] * 1.15, abs=0.06)  # wheat, mid-season
    morning = await farm.advice("A")
    assert morning["inputs"]["depletion_mm"] == pytest.approx(62 + etc, abs=0.02)
    assert morning["recommendation"]["target_refill_mm"] == pytest.approx(
        (62 + etc) * 0.8, abs=0.06
    )

    # The twin: C had the same soil, crop and weather, and no water. It is 2.0 mm drier.
    await farm.report_no_other_water("C")
    await farm.next_morning()
    twin = await farm.advice("C")
    drier = twin["inputs"]["depletion_mm"] - morning["inputs"]["depletion_mm"]
    assert drier == pytest.approx(A_STORED_MM, abs=0.02)

    # Every value a person had to carry because no code does.
    assert set(farm.carried) == set(CARRIED)


@pytest.mark.xfail(
    strict=True, raises=GapStillOpen, reason="FARM180-NEXT-DAY-ADVICE-NEEDS-A-ZERO-REPORT-01"
)
async def test_the_next_morning_has_advice_without_a_person(farm):
    await farm.budget(SHARE_M3)
    await _irrigate_a(farm)
    await farm.tick()
    await farm.next_morning()
    advice = await farm.advice("A")
    if advice["status"] != "recommendation_ready":
        raise GapStillOpen(advice["limitations"])


async def test_daily_report_is_required_only_without_measured_water(farm):
    """What the product does today; whether it stays so is not decided yet (the gap above).
    A zero report belongs to one field and one day."""
    await farm.budget(SHARE_M3)
    await _irrigate_a(farm)
    await farm.tick()
    measured = await farm.advice("A")
    assert measured["inputs"]["applied_water_status"] == "recorded"
    assert measured["status"] == "recommendation_ready"
    assert measured["recommendation"]["target_refill_mm"] == pytest.approx(62 * 0.8)
    assert "no_other_water_today" not in farm.carried

    async def withheld():
        advice = await farm.advice("A")
        assert (advice["status"], advice["recommendation"]) == ("insufficient_data", None)
        assert advice["inputs"]["applied_water_status"] == "unrecorded"
        assert advice["inputs"]["irrigation_known"] is False
        assert advice["inputs"]["depletion_mm"] is None

    await farm.next_morning()
    await withheld()  # Yesterday's meter reading cannot stand in for today's water.
    await farm.report_no_other_water("C")
    await farm.next_morning()
    await withheld()  # Nor can a neighbouring field's declaration or a worker replay.

    await farm.report_no_other_water("A")
    await farm.next_morning()
    today = await farm.ledger("A", 0)
    assert today["irrigation_mm"] == 0
    assert (await farm.ledger("A", 1))["irrigation_mm"] == pytest.approx(A_STORED_MM)
    released = await farm.advice("A")
    assert released["status"] == "recommendation_ready"
    assert released["inputs"]["applied_water_status"] == "recorded"
    assert released["inputs"]["irrigation_known"] is True
    assert released["recommendation"]["target_refill_mm"] == pytest.approx(
        (62 + today["etc_mm"]) * 0.8, abs=0.06
    )


# ── 2. a run nobody measured ────────────────────────────────────────────────────────────────
async def test_an_unmeasured_run_changes_no_number_and_withholds_the_next_advice(farm):
    """Field C has a valve and no meter: 0.3 mm over 40 ha is the same 120 m3."""
    await farm.budget(SHARE_M3)
    _, noon = await _irrigate_a(farm)
    run = await farm.opened("C", mm=0.3, at=noon)
    await farm.closed("C", noon + 25 * MIN)
    await farm.tick()
    assert await farm.booked(run) == []
    day = await farm.ledger("C", 1)
    assert (day["depletion_mm"], day["irrigation_mm"]) == (64.0, 0.0)
    after = await farm.advice("C")
    assert (after["status"], after["recommendation"]) == ("insufficient_data", None)
    assert after["inputs"]["applied_water_status"] == "volume_untracked"
    assert after["inputs"]["depletion_upper_bound_mm"] == 64.0
    # The water is not lent to anybody else: it stays reserved, with nothing booked.
    # 1221 = 100 settled (A) + 120 held (C) + 0 unbooked + 1001 remaining.
    used, reserved, unbooked, left = await farm.aquifer("C")
    assert (used, unbooked) == (A_USED_M3, 0) and abs(reserved - A_DOSE_M3) < ROUNDING
    assert abs(left - 1001) < ROUNDING


# ── 3. one aquifer, two fields ──────────────────────────────────────────────────────────────
async def test_the_water_returned_by_one_field_is_what_lets_the_other_start(farm):
    await farm.budget(SHARE_M3)
    noon = _local_noon(1)
    await farm.opened("A", mm=A_DOSE_MM, at=noon)
    execution = await farm.manual_plan()
    refused = await farm.manual(execution, "approved", expect=409)
    assert refused["detail"] == "PERIOD_VOLUME_EXCEEDED"
    used, reserved, _, left = await farm.aquifer()
    assert used == 0 and abs(reserved - A_DOSE_M3) < ROUNDING and left < B_M3

    await farm.closed("A", noon + 25 * MIN)
    await farm.metered(noon - 2 * MIN, noon + 27 * MIN, A_USED_M3)
    await farm.tick()
    assert (await farm.aquifer())[3] == SHARE_M3 - A_USED_M3 >= B_M3
    await farm.manual(execution, "approved")
    used, reserved, _, _ = await farm.aquifer("B")
    assert used == A_USED_M3 and abs(reserved - B_M3) < ROUNDING

    # B runs and its meter reads 1100 m3: 20 more go back.
    booked = await farm.run_by_hand(execution, B_USED_M3)
    # 1100 m3 / (56 ha x 10) = 1.964 mm gross, x 0.80 = 1.571 mm stored of the 1.6 advised.
    assert booked["applied_depth_mm"] == pytest.approx(1100 / 560, abs=1e-3)
    assert booked["infiltrated_depth_mm"] == pytest.approx(1100 / 560 * 0.8, abs=1e-3)
    assert (await farm.ledger("B", 0))["irrigation_mm"] == pytest.approx(1.571, abs=1e-3)
    assert await farm.aquifer("B") == (1200, 0, 0, SHARE_M3 - 1200)

    # The outcome for learning: the product emits it; only its transport (NATS) is played here.
    from workers.canonical_execution_learning_worker import handle_envelope

    (event,) = await farm.completions(farm.manual_plan_id)
    envelope = {**dict(event), "payload": json.loads(event["payload"])}
    first = await handle_envelope(farm.app_pool, envelope)
    again = await handle_envelope(farm.app_pool, envelope)
    assert (first["status"], again["status"]) == ("recorded", "replay")
    assert first["executed_as_approved"] == "yes"
    # It says the water was applied as planned, not that it helped: nothing here observes that.
    (outcome,) = await farm.admin.fetch(
        "SELECT outcome_status, payload FROM irrigation_outcome_evidence WHERE tenant_id = $1",
        farm.ctx["tenant"],
    )
    questions = json.loads(outcome["payload"])["questions"]
    assert questions["outcome_improved"]["answer"] == "not_measured"


async def test_a_manual_plan_that_takes_the_net_depth_for_the_pumped_one_is_refused(farm):
    """1.6 mm is what B must store. Pumped as such it would leave the field 20 % short."""
    await farm.budget(SHARE_M3)
    refused = await farm.manual_plan(depth=B_REFILL_MM, m3=896, expect=409)
    assert "plan_depth_is_net_not_gross" in json.dumps(refused)
    assert await farm.aquifer("B") == (0, 0, 0, SHARE_M3)


async def test_measured_soil_evidence_keeps_the_daily_ledger_of_the_whole_farm(farm):
    """The better evidence, a measured soil profile and a validated root policy, does not cost
    the farm its daily balance: every field still gets its row of today."""
    from api.phase_runtime_workers import run_water_ledger_once

    await farm.measured_soil()
    await run_water_ledger_once(farm.jobs_pool)
    assert [k for k in "ACDE" if (await farm.ledger(k, 0)).get("depletion_mm")] == list("ACDE")


async def test_the_product_turns_the_advised_net_depth_into_gross_volume(farm):
    """Net mm to gross mm and m3 is the product's own sum when the irrigation system is declared
    with the request for advice: 51.2 / 0.8 = 64 mm, and 64 x 4 x 10 = 2560 m3."""
    await farm.measured_soil()
    now = dt.datetime.now(UTC)
    declared = {
        "season_id": farm.seasons["A"],
        "system_id": "farm180-pivot",
        "irrigated_area_ha": 4,
        "application_efficiency": 0.8,
        "source_reference": "farm180 declaration",
        "observed_at": (now - 5 * MIN).isoformat(),
        "valid_from": now.isoformat(),
        "valid_until": (now + 10 * MIN).isoformat(),
    }
    path = f"/api/v1/fields/{farm.fields['A']}/irrigation-recommendation"
    body = {"submit_to_decision": True, "manual_execution": declared}
    headers = {"Authorization": f"Bearer {farm.token('agronomist', farm.tenant)}"}
    # Water a person stated for tomorrow, before its balance is known: no full dose on top of it.
    await _stated(farm, days_ago=-1, irrigation_mm=60.0)
    response = await farm.platform.post(path, json=body, headers=headers)
    assert (response.status_code, "manual_canonical_water" in response.text) == (409, True)
    await farm._planted(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date > $2",
        farm.fields["A"],
        _today(),
    )
    response = await farm.platform.post(path, json=body, headers=headers)
    assert response.status_code == 200, response.text
    advice = response.json()
    value = json.loads((await farm.queued(advice["decision_id"]))["decision_value"])
    source = value["manual_execution_source"]
    assert advice["recommendation"]["target_refill_mm"] == pytest.approx(51.2)
    assert source["target_depth_mm"] == pytest.approx(51.2 / 0.8)
    assert source["target_volume_m3"] == pytest.approx(64 * 4 * 10)


async def test_two_fields_asking_at_the_same_moment_are_not_both_promised_the_water(farm):
    import asyncio

    await farm.budget(1200)  # either 120 or 1120, never both
    execution = await farm.manual_plan()
    _, req = await farm.prepared("A", mm=A_DOSE_MM, opened=dt.datetime.now(UTC))
    results = await asyncio.gather(
        farm.execute("A", req), farm.manual(execution, "approved"), return_exceptions=True
    )
    refused = [r for r in results if isinstance(r, BaseException)]
    assert len(refused) == 1 and "409" in str(refused[0]), results
    _, reserved, _, left = await farm.aquifer()
    assert min(abs(reserved - A_DOSE_M3), abs(reserved - B_M3)) < ROUNDING and left >= 0


# ── 4. more water than planned, and a connection that breaks mid-run ─────────────────────────
async def test_a_broken_connection_delays_the_close_and_loses_no_water(farm, monkeypatch):
    await farm.budget(SHARE_M3)
    noon = _local_noon(1)
    run = await farm.opened("A", mm=A_DOSE_MM, at=noon)

    class Dead(farm.actuator_mod.MQTTClient):
        async def publish(self, *_a, **_k):
            raise ConnectionResetError("the link to the broker is down")

    alive = farm.actuator_mod.MQTTClient
    monkeypatch.setattr(farm.actuator_mod, "MQTTClient", Dead)
    close = await farm.close_request("A")
    assert await farm.dispatch() == 0
    assert (await farm.decision_row(close))["receipt_id"] is None  # still owed, not failed
    monkeypatch.setattr(farm.actuator_mod, "MQTTClient", alive)
    assert await farm.dispatch() == 1
    await farm.device_ack(close, noon + 29 * MIN)
    await farm.metered(noon - 2 * MIN, noon + 31 * MIN, 130)  # 10 m3 above the reservation
    await farm.tick()
    # A worker retry after the link recovers cannot debit the same meter delta twice.
    await farm.sweep()
    assert [b["m3"] for b in await farm.booked(run)] == [130.0]
    assert await farm.aquifer() == (130, 0, 0, SHARE_M3 - 130)
    assert (await farm.ledger("A", 1))["irrigation_mm"] == pytest.approx(130 / 40 * 0.8)
    assert any("AUTOMATIC_USE_EXCEEDED_RESERVATION" in e["flags"] for e in await farm.flagged(run))


async def test_a_run_whose_link_never_returns_is_neither_booked_nor_forgotten(farm):
    """FARM180-NO-CLOSE-AT-END-OF-DURATION-01: the device's own timer closes the valve, which is
    not a confirmed CLOSE, so metered water stays an estimate and the field gets no advice."""
    await farm.budget(SHARE_M3)
    noon = _local_noon(1)
    run = await farm.opened("A", mm=A_DOSE_MM, at=noon)
    await farm.metered(noon - 2 * MIN, noon + 32 * MIN, 118)
    await farm.tick()
    (item,) = [i for i in await farm.sweep() if i["command_id"] == run["command_id"]]
    assert item["outcome"] == "unsettled" and "NO_DEVICE_CONFIRMED_CLOSE" in item["reasons"]
    held = item["water_reservation"]
    assert held["quality"] == "estimated_provisional" and held["reservation_held"] is True
    assert await farm.booked(run) == []
    used, reserved, unbooked, _ = await farm.aquifer()
    assert (used, unbooked) == (0, 0) and abs(reserved - A_DOSE_M3) < ROUNDING
    advice = await farm.advice("A")
    assert advice["status"] == "insufficient_data"
    assert advice["inputs"]["applied_water_status"] == "volume_untracked"


async def test_the_valve_is_closed_by_the_product_when_the_duration_ends(farm, monkeypatch):
    """With the actuator's end-close on, nobody asks: the CLOSE goes out at the end of the
    opening's own time, and once the device confirmed it the valve is closed on record."""
    import asyncio

    await farm.budget(SHARE_M3)
    mod = farm.actuator_mod
    monkeypatch.setattr(mod, "FEATURE_ACTUATOR_END_CLOSE", "true")
    monkeypatch.setattr(mod, "ACTUATOR_END_CLOSE_TENANT_IDS", farm.tenant)
    monkeypatch.setattr(mod, "_END_CLOSE_TICK_SEC", 0.05)
    run = await farm.opened("A", mm=A_DOSE_MM, at=dt.datetime.now(UTC), duration=2)

    async def closes():
        return await farm.admin.fetch(
            "SELECT command_id, triggered_by FROM device_commands_log"
            " WHERE device_id = $1 AND command = 'close' AND delivery_state = 'published'",
            farm.actuator,
        )

    assert await closes() == []
    loop = asyncio.create_task(mod.end_close_loop())
    try:
        for _ in range(100):
            if found := await closes():
                break
            await asyncio.sleep(0.1)
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    ((command_id, asked_by),) = found
    assert asked_by == "open_end"
    await farm.device_ack({**run, "command_id": command_id}, dt.datetime.now(UTC))
    state = await farm.admin.fetchval(
        "SELECT delivery_state FROM device_commands_log WHERE command_id = $1", command_id
    )
    assert state == "device_acked"


# ── 5. the water itself ─────────────────────────────────────────────────────────────────────
async def test_a_saline_or_untested_source_stops_the_valve_and_a_good_result_frees_it(farm):
    await farm.budget(500, "other_source", "cert-fixture:aquifer-saline")
    await farm.admin.execute(
        "UPDATE irrigation_water_sources SET maximum_allowed_ec_ds_m = 3 WHERE id = $1",
        farm.ctx["other_source"],
    )
    now = dt.datetime.now(UTC)
    advice, req = await farm.prepared("D", mm=0.4, opened=now)

    samples = f"/api/v1/irrigation/water-sources/{farm.ctx['other_source']}/quality-samples"

    async def sampled(ec, hours_ago):
        return await farm.call(
            "agronomist",
            "POST",
            samples,
            {
                "sampled_at": (now - hours_ago * HOUR).isoformat(),
                "quality": "certified",
                "ec_ds_m": str(ec),
                "laboratory": "Synthetic Lab",
                "report_ref": f"farm180-{ec}",
            },
            expect=201,
        )

    missing = await farm.execute("D", req, expect=409)
    assert missing["detail"] == "water_quality_sample_required"
    await sampled(4.2, 3)
    saline = await farm.execute("D", req, expect=409)
    assert saline["detail"] == "water_salinity_gate_blocked"
    assert await farm.held_rows() == 0 and await farm.dispatch() == 0
    # FARM180-ADVICE-IGNORES-SOURCE-SALINITY-01: the advice is the same with 4.2 dS/m on file.
    after = await farm.advice("D")
    assert after["recommendation"] == advice["recommendation"]
    # A newer good result lifts the hazard only when a second specialist has confirmed it.
    good = await sampled(1.8, 1)
    assert good["pending_second_approval"] is True
    still = await farm.execute("D", req, expect=409)
    assert still["detail"] == "water_salinity_gate_blocked"
    await farm.call(
        "approver", "POST", samples, {"approves_sample_id": good["sample_id"]}, expect=201
    )
    freed = await farm.execute("D", req)
    assert 120 <= Decimal(freed["water_reservation"]["reserved_m3"]) < 120 + ROUNDING
    assert await farm.dispatch() == 1


# ── 6. a person says no ─────────────────────────────────────────────────────────────────────
async def test_a_refused_decision_reserves_nothing_and_cannot_be_planned(farm):
    await farm.budget(SHARE_M3)
    advice = await farm.advice("A", submit=True)
    review = await farm.review(advice["decision_id"], "reject")
    assert review["state"] == "rejected" and review["reviewed_by"] == _id("approver")
    refused = await farm.call(
        "approver",
        "POST",
        f"/api/v1/decisions/{advice['decision_id']}/execution-plan",
        {
            "review_id": review["review_id"],
            "candidate_lineage_id": review["candidate_lineage_id"],
            "operation_type": "irrigation",
            "idempotency_key": "after-the-no",
        },
        expect=409,
    )
    assert "decision_not_approved" in json.dumps(refused)
    assert await farm.dispatch() == 0 and await farm.held_rows() == 0
    assert await farm.aquifer() == (0, 0, 0, SHARE_M3)


async def test_who_may_not_approve_or_authorize(farm):
    await farm.budget(SHARE_M3)
    advice = await farm.advice("A", submit=True)
    path = f"/api/v1/decisions/{advice['decision_id']}/review"
    await farm.call("viewer", "POST", path, {}, expect=403)
    review = await farm.review(advice["decision_id"], person="authorizer")
    now = dt.datetime.now(UTC)
    with pytest.raises(AssertionError, match="separation_of_duties_violation"):
        await farm.authorize(
            "A", advice["decision_id"], review, mm=A_DOSE_MM, start=now, end=now + HOUR
        )
    assert await farm.held_rows() == 0


# ── 7. everything twice ─────────────────────────────────────────────────────────────────────
async def test_replaying_every_command_of_a_settled_run_changes_nothing(farm):
    await farm.budget(SHARE_M3)
    run, noon = await _irrigate_a(farm)
    await farm.tick()
    books, rows = await farm.aquifer(), await farm.footprint()
    day = await farm.ledger("A", 1)
    for req in (run, run["close"]):
        # Also the last step, the command itself: who retries a lost answer learns it was sent.
        for path, body, person in req["steps"]:
            answer = await farm.call(person, "POST", path, body)
            assert answer["replay"] is True, path
    assert await farm.dispatch() == 0
    await farm.metered(noon - 2 * MIN, noon + 27 * MIN, A_USED_M3)
    await farm.tick()
    await farm.sweep()
    assert await farm.footprint() == rows
    assert await farm.aquifer() == books and await farm.ledger("A", 1) == day


# ── 8. the neighbour ────────────────────────────────────────────────────────────────────────
async def test_another_tenant_sees_and_changes_nothing(farm):
    await farm.budget(SHARE_M3)
    run, _ = await _irrigate_a(farm)
    await farm.tick()
    books, rows = await farm.aquifer(), await farm.footprint()
    field, other = farm.fields["A"], farm.other
    advice = f"/api/v1/fields/{field}/irrigation-recommendation"
    await farm.call("operator", "POST", advice, {}, tenant=other, expect=404)
    await farm.call(
        "operator", "GET", f"/api/v1/fields/{field}/water-ledger", tenant=other, expect=404
    )
    queue = await farm.call("approver", "GET", "/api/v1/decisions/review-queue", tenant=other)
    assert queue["items"] == []
    for path, body, person in run["steps"]:
        response = await farm.platform.post(
            path, json=body, headers={"Authorization": f"Bearer {farm.token(person, other)}"}
        )
        assert response.status_code in (404, 409), (path, response.status_code, response.text)
        assert run["plan_id"] not in response.text
    assert await farm.dispatch(other) == 0 and await farm.sweep(tenant=other) == []
    async with farm.app_pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", other)
        for table in ("irrigation_resource_reservations", "irrigation_water_allocations"):
            assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0, table
    assert await farm.aquifer() == books and await farm.footprint() == rows


# ── 10. the outcome, for learning ───────────────────────────────────────────────────────────
async def test_a_successful_automatic_run_cannot_be_recorded_as_a_success(farm):
    """FARM180-AUTOMATIC-SUCCESS-OUTCOME-IMPOSSIBLE-01. An arbitrary reference
    and a broker receipt still do not prove device acknowledgement or delivery."""
    await farm.budget(SHARE_M3)
    run, _ = await _irrigate_a(farm)
    await farm.tick()
    assert len(await farm.booked(run)) == 1
    row = await farm.decision_row(run)
    path = f"/api/v1/execution-requests/{run['command_id']}/verify-outcome"
    body = {
        "execution_plan_id": run["plan_id"],
        "dispatch_authorization_id": run["authorization_id"],
        "decision_id": run["decision_id"],
        "receipt_id": row["receipt_id"],
        "verification_state": "verified_success",
        "evidence_snapshot_id": "farm180-evidence",
        "actual": {"m3": A_USED_M3},
        "idempotency_key": "o1",
    }
    refused = await farm.call("verifier", "POST", path, body, expect=409)
    assert "receipt_lacks_device_ack" in json.dumps(refused)
    failure = {**body, "verification_state": "verified_failure", "idempotency_key": "o2"}
    assert (await farm.call("verifier", "POST", path, failure))["success"] is False


@pytest.mark.parametrize("distinct_wire_id", [False, True])
async def test_metered_outcome_needs_the_matching_owner_and_is_recorded_once(
    farm, monkeypatch, distinct_wire_id
):
    from workers.canonical_execution_learning_worker import handle_envelope

    from tests_v9.test_automatic_settlement_sweep_live_pg import OUTCOME_TEST_KEY

    await farm.budget(SHARE_M3)
    if distinct_wire_id:
        noon = _local_noon(1)
        _, run = await farm.prepared("A", mm=A_DOSE_MM, opened=noon)
        run["wire_id"] = "meter-" + run["plan_id"]
        run["execute"] = await farm.execute("A", run)
        assert await farm.dispatch() == 1
        assert run["wire_id"] != run["command_id"]
        await farm.device_ack({**run, "command_id": run["wire_id"]}, noon)
        await farm.closed("A", noon + 25 * MIN)
        await farm.metered(noon - 2 * MIN, noon + 27 * MIN, A_USED_M3)
    else:
        run, _ = await _irrigate_a(farm)
    await farm.tick()
    (event,) = await farm.completions(run["plan_id"])
    envelope = await farm.envelope(event)
    row = await farm.decision_row(run)
    path = f"/api/v1/execution-requests/{run['command_id']}/verify-outcome"
    body = {
        "execution_plan_id": run["plan_id"],
        "dispatch_authorization_id": run["authorization_id"],
        "decision_id": run["decision_id"],
        "receipt_id": row["receipt_id"],
        "verification_state": "verified_success",
        "evidence_snapshot_id": "irrigation_" + envelope["payload"]["ledger_event_digest"],
        "actual": {"m3": A_USED_M3},
        "idempotency_key": "metered",
    }

    async def counts():
        conn = await asyncpg.connect(farm.decision_dsn)
        try:
            return tuple(
                await conn.fetchrow(
                    """SELECT (SELECT count(*) FROM outcome_record WHERE tenant_id=$1::uuid AND execution_request_id=$2),
                          (SELECT count(*) FROM decision_outbox_events WHERE tenant_id=$1::uuid
                           AND event_type='EXECUTION_OUTCOME_VERIFIED' AND payload->>'execution_request_id'=$2)""",
                    farm.tenant,
                    run["command_id"],
                )
            )
        finally:
            await conn.close()

    monkeypatch.delenv("IRRIGATION_OUTCOME_SIGNING_KEY", raising=False)
    await farm.call("verifier", "POST", path, body, expect=409)
    monkeypatch.setenv("IRRIGATION_OUTCOME_SIGNING_KEY", OUTCOME_TEST_KEY)
    for change in (
        {"evidence_snapshot_id": "irrigation_" + "0" * 64},
        {"receipt_id": "other"},
        {"execution_plan_id": "other"},
        {"actual": {"m3": A_USED_M3 + 1}},
        {"metrics": {"unverified": 1}},
    ):
        await farm.call("verifier", "POST", path, {**body, **change}, expect=409)
    await farm.call("verifier", "POST", path, body, tenant=farm.other, expect=404)
    assert await counts() == (0, 0)
    first = await farm.call("verifier", "POST", path, body)
    replay = await farm.call("verifier", "POST", path, body)
    assert first["success"] and not first["replay"]
    assert replay["replay"] and replay["outcome_id"] == first["outcome_id"]
    assert await counts() == (1, 1)
    assert len(await farm.completions(run["plan_id"])) == 1
    results = [await handle_envelope(farm.app_pool, envelope) for _ in range(2)]
    assert [r["status"] for r in results] == ["completed", "replayed"]


@pytest.mark.parametrize("gap", ["meter", "broker", "simulated", "command_digest", "runtime_drift"])
async def test_metered_outcome_refuses_lost_or_inconsistent_evidence(farm, monkeypatch, gap):
    """Only the broker case stops before the device ACK. The others use a real booking."""
    from tests_v9.test_automatic_settlement_sweep_live_pg import OUTCOME_TEST_KEY

    monkeypatch.setenv("IRRIGATION_OUTCOME_SIGNING_KEY", OUTCOME_TEST_KEY)
    await farm.budget(SHARE_M3)
    if gap == "broker":
        _, run = await farm.prepared("A", mm=A_DOSE_MM, opened=_local_noon(1))
        run["execute"] = await farm.execute("A", run, duration=1800)
        assert await farm.dispatch() == 1
        assert not await farm.completions(run["plan_id"])
        pointer = {"ledger_event_digest": "0" * 64}
    else:
        run, _ = await _irrigate_a(farm)
        await farm.tick()
        (event,) = await farm.completions(run["plan_id"])
        pointer = (await farm.envelope(event))["payload"]
    row = await farm.decision_row(run)
    path = f"/api/v1/execution-requests/{run['command_id']}/verify-outcome"
    body = {
        "execution_plan_id": run["plan_id"],
        "dispatch_authorization_id": run["authorization_id"],
        "decision_id": run["decision_id"],
        "receipt_id": row["receipt_id"],
        "verification_state": "verified_success",
        "evidence_snapshot_id": "irrigation_" + pointer["ledger_event_digest"],
        "actual": {"m3": A_USED_M3},
        "idempotency_key": "incomplete",
    }
    conn = await asyncpg.connect(farm.decision_dsn)
    try:
        if gap == "meter":
            # The observation ledger is append-only. Exercise an unavailable
            # read at the owner boundary without modifying that history.
            from api import irrigation_closed_loop_runtime as runtime

            async def no_measurements(*args, **kwargs):
                return []

            monkeypatch.setattr(runtime, "_load_observations", no_measurements)
        elif gap == "runtime_drift":
            # The owner row no longer agrees with the snapshot that was booked.
            await farm._planted(
                "UPDATE canonical_as_applied_irrigation_truths "
                "SET actual_runtime_minutes=actual_runtime_minutes+1 WHERE run_id=$1::uuid",
                pointer["run_id"],
            )
        elif gap == "command_digest":
            assert (
                await farm.admin.execute(
                    """UPDATE device_commands_log SET payload=payload||'{"duration_sec":2}'::jsonb
                   WHERE command_id=$1""",
                    run["command_id"],
                )
                == "UPDATE 1"
            )
        elif gap == "simulated":
            assert (
                await conn.execute(
                    """UPDATE decision_execution_requests SET receipt_payload=receipt_payload ||
                   '{"actuator_mode":"simulation","simulated":true}'::jsonb WHERE execution_request_id=$1""",
                    run["command_id"],
                )
                == "UPDATE 1"
            )
        await farm.call("verifier", "POST", path, body, expect=409)
        for query in (
            "SELECT count(*) FROM outcome_record WHERE execution_request_id=$1",
            """SELECT count(*) FROM decision_outbox_events WHERE event_type='EXECUTION_OUTCOME_VERIFIED'
               AND payload->>'execution_request_id'=$1""",
        ):
            assert await conn.fetchval(query, run["command_id"]) == 0
    finally:
        await conn.close()


async def test_a_settled_automatic_run_tells_the_learning_worker(farm):
    from workers.canonical_execution_learning_worker import handle_envelope

    await farm.budget(SHARE_M3)
    run, _ = await _irrigate_a(farm)
    await farm.tick()
    assert len(await farm.booked(run)) == 1
    (event,) = await farm.completions(run["plan_id"])
    envelope = await farm.envelope(event)
    assert envelope["payload"]["source"] == "automatic"
    answers = [await handle_envelope(farm.app_pool, envelope) for _ in range(2)]
    assert [a["status"] for a in answers] == ["completed", "replayed"]


async def test_a_report_may_not_take_measured_water_out_of_the_balance(farm):
    """A's valve run of yesterday and B's manual irrigation of today are booked. Who says the day
    had less is told so; who says it had more, or states the depletion itself, is believed."""
    await farm.budget(SHARE_M3)
    await _irrigate_a(farm)
    await farm.tick()
    execution = await farm.manual_plan()
    await farm.manual(execution, "approved")
    await farm.run_by_hand(execution, B_M3)

    async def report(key, days_ago, expect=200, **figures):
        day = (_today() - dt.timedelta(days=days_ago)).isoformat()
        path = f"/api/v1/fields/{farm.fields[key]}/water-ledger"
        return await farm.call(
            "operator", "POST", path, {"ledger_date": day, **figures}, expect=expect
        )

    booked = {"A": (await farm.ledger("A", 1), 1), "B": (await farm.ledger("B", 0), 0)}
    for key, (row, day) in booked.items():
        stored = row["irrigation_mm"]
        assert stored > 0.5
        for less in (0, None, stored - 0.007):
            detail = (await report(key, day, 409, irrigation_mm=less, stage="mid"))["detail"]
            assert detail["error"] == "irrigation_below_measured_water"
            assert detail["booked_mm"] == pytest.approx(stored, abs=0.006)
            assert f"{stored:.2f}" in detail["message_ar"]
            assert await farm.ledger(key, day) == row
        await report(key, day, 409, irrigation_mm=0, depletion_mm=None)  # states no balance
        await report(key, day, irrigation_mm=stored - 0.004)  # as told, to the hundredth
        await report(key, day, irrigation_mm=stored)
        await report(key, day, irrigation_mm=stored + 3)
        assert (await farm.ledger(key, day))["irrigation_mm"] == pytest.approx(stored + 3)
    await report("A", 1, irrigation_mm=0, depletion_mm=61)
    assert (await farm.ledger("A", 1))["depletion_mm"] == 61
    await report("A", 0, irrigation_mm=0)  # another day of the same field
    await report("B", 1, irrigation_mm=0)
    await report("C", 1, irrigation_mm=0)  # the same day of another field


# ── the owner's layout: two pivots of 50 ha of wheat, 80 ha of other fields ──────────────────
class PivotFarm(Farm):
    """A and C are the pivots, on two wells of one source, in young wheat on sand that holds 30 mm
    in a metre: a small dose, often.

    7.5 mm depleted, 80 % of it refilled: 6 mm net, 7.5 gross, 3750 m3 on 50 ha. At the 240 m3/h
    each valve was measured to pass that is 56 250 s: 32 openings of 1757 s, 300 s apart.
    """

    AREAS = {"A": 50.0, "C": 50.0, "B": 40.0, "D": 20.0, "E": 20.0}
    PEOPLE = {**Farm.PEOPLE, "technician": "manager"}
    PIVOT_M3, OPENINGS, OPENING_SEC, SOAK_SEC = 3750.0, 32, 1757, 300

    async def commission(self, key):
        """What a valve needs before its first automatic run: its flow, measured by one person
        and approved by another, and the soak an agronomist sets."""
        from api.platform_runtime import tenant_connection
        from api.routers import rbac
        from core.canonical_schemas import UserRole, UserSchema

        now, path = dt.datetime.now(UTC), f"{MANUAL}/commissioning/certificates"
        owner = UserSchema(
            user_id=_id("owner"), tenant_id=self.tenant, role=UserRole.OWNER, name_ar="u"
        )
        async with tenant_connection(owner) as conn:
            await rbac.grant_specialty(
                conn, owner, _id("agronomist"), "irrigation", reason="farm180 agronomist"
            )
        await self._planted(  # a valve that stood there before its flow was measured
            "INSERT INTO irrigation_valves (valve_id, tenant_id, name, field_id, device_id,"
            " created_at) VALUES ($1, $2::uuid, $1, $3, $1, now() - interval '1 year')",
            self.valves[key],
            self.tenant,
            self.fields[key],
        )

        async def record(person, name, **body):
            self.platform.headers["Idempotency-Key"] = str(uuid.uuid4())
            try:
                return await self.call(person, "POST", path, {"record": name, **body})
            finally:
                del self.platform.headers["Idempotency-Key"]

        test = await record(
            "technician",
            "valve_flow_test",
            valve_id=self.valves[key],
            measured_volume_m3=60.0,
            duration_sec=900,
            instrument="portable ultrasonic meter",
            tested_at=(now - MIN / 60).isoformat(),
        )
        await record(
            "agronomist",
            "valve_flow_approval",
            record_id=test["record_id"],
            content_digest=test["content_digest"],
        )
        await record(
            "agronomist",
            "field_soak",
            field_id=self.fields[key],
            soak_sec=self.SOAK_SEC,
            reason="sand, no runoff",
        )

    async def _moved(self, *changes):
        """Times in decision-service's own rows, moved into the past instead of waited for."""
        conn = await asyncpg.connect(self.decision_dsn)
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL session_replication_role = replica")
                for sql, *args in changes:
                    await conn.execute(sql, *args)
        finally:
            await conn.close()

    async def a_night_ago(self, req):
        """The run needs 18 hours: what was approved just now is moved 19 hours back."""
        back = dt.timedelta(hours=19)
        await self._moved(
            (
                "UPDATE decision_execution_plans SET planned_start = planned_start - $2::interval,"
                " planned_end = planned_end - $2::interval, constraints = constraints ||"
                " jsonb_build_object('valid_from', planned_start - $2::interval,"
                " 'valid_until', planned_end - $2::interval) WHERE execution_plan_id = $1",
                req["plan_id"],
                back,
            ),
            (
                "UPDATE decision_record SET created_at = created_at - $2::interval"
                " WHERE decision_id = $1",
                req["decision_id"],
                back,
            ),
            (
                "UPDATE decision_reviews SET reviewed_at = reviewed_at - $2::interval"
                " WHERE decision_id = $1",
                req["decision_id"],
                back,
            ),
        )

    async def opening(self, key, req, number, at, m3):
        """One opening of a pivot: confirmed by its valve at ``at``, closed, metered."""
        state = await self.rt._read_plan_state(req["plan_id"], tenant_id=self.tenant)
        asked = state["automatic_run"]["openings"][-1]
        assert asked["run_opening"] == number
        command = {
            "tenant": self.tenant,
            "device": self.valves[key],
            "command_id": asked["execution_request_id"],
        }
        await self.device_ack(command, at)
        await self._moved(
            (
                "UPDATE decision_execution_delivery_attempts SET claimed_at = $2"
                " WHERE execution_request_id = $1",
                asked["execution_request_id"],
                at - MIN / 30,
            )
        )
        closed = at + dt.timedelta(seconds=self.OPENING_SEC)
        closing = SimpleNamespace(
            tenant_id=self.tenant, execution_plan_id=req["plan_id"], run_opening=None
        )
        await self.command(closing, "close", closed, device=self.valves[key])
        for when, total in ((at - MIN, number - 1), (closed + MIN, number)):
            await self.reading(
                "water_meter_total", 1000.0 + total * m3, "m3", when, device=self.meters[key]
            )

    async def runner(self) -> dict[str, int]:
        counts = await self.rt.run_live_automatic_runs(self.jobs_pool)
        return {name: number for name, number in counts.items() if number}

    async def sealed(self, key, hours=20) -> tuple[dict, dict]:
        """Advice sealed as a run of openings, approved, planned and authorized by its people."""
        now = dt.datetime.now(UTC)
        window = {
            "season_id": self.seasons[key],
            "valid_from": now.isoformat(),
            "valid_until": (now + hours * HOUR).isoformat(),
        }
        advice = await self.advice(key, submit=True, automatic_execution=window)
        assert advice.get("approval_state") == "pending_approval", advice
        value = json.loads((await self.queued(advice["decision_id"]))["decision_value"])
        source = value["automatic_execution_source"]
        review = await self.review(advice["decision_id"])
        bodies = ("flow_evidence", "soak_evidence", "water_truth")
        req = await self.authorize(
            key,
            advice["decision_id"],
            review,
            start=dt.datetime.fromisoformat(source["valid_from"]),
            end=dt.datetime.fromisoformat(source["valid_until"]),
            plan={
                "operation_type": automatic_run.OPERATION,
                "target_zone_ids": [],
                "constraints": {k: v for k, v in source.items() if k not in bodies},
                "required_resources": [{"device_id": source["actuator_device_id"]}],
            },
        )
        return source, req


@pytest.fixture
async def pivots(monkeypatch, signed_identities, decision_service, weather_service, manual_live):  # noqa: F811
    from api import scheduler

    for flag in ("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", *RUN_FLAGS):
        monkeypatch.setenv(flag, "true")
    async with PivotFarm(monkeypatch, decision_service, weather_service, manual_live) as live:
        await live.measured_soil(capacity=0.08, wilting=0.05)
        await live.admin.execute(
            "UPDATE seasons SET sowing_date = $2 WHERE tenant_id = $1",
            live.ctx["tenant"],
            _today() - dt.timedelta(days=10),
        )
        await live.admin.execute(
            "UPDATE water_ledger SET depletion_mm = 7.5 - 1.5 * ($2::date - ledger_date),"
            " deficit_mm = 7.5 - 1.5 * ($2::date - ledger_date), etc_mm = 1.5, taw_mm = 15,"
            " raw_mm = 7.5, created_at = now() - interval '2 days', updated_at = now()"
            " - interval '2 days' WHERE field_id = ANY($1::text[])",
            [live.fields["A"], live.fields["C"]],
            min(_today(), dt.datetime.now(UTC).date()) - dt.timedelta(days=1),
        )
        live.meters = {"A": live.meter, "C": f"{live.meter}-c"}
        await live.add_device(
            live.meters["C"], "water_meter", live.tenant, live.fields["C"], live.valves["C"]
        )
        live.first_opening = dt.datetime.now(UTC) - 18.9 * HOUR
        named = scheduler.list_sweep_tenant_ids

        async def ours(pool, *, sweep):  # a shared database keeps other tests' tenants
            return sorted({live.tenant} & set(await named(pool, sweep=sweep)))

        monkeypatch.setattr(scheduler, "list_sweep_tenant_ids", ours)
        for key in ("A", "C"):
            await live.commission(key)
        yield live


async def test_two_pivots_are_irrigated_by_one_approval_each_until_the_next_advice(pivots):
    """The whole loop of a large field: one approval, 32 openings the product asks for by itself,
    each measured by the pivot's own meter, one settlement, and an advice that knows the water."""
    from workers.canonical_execution_learning_worker import handle_envelope

    farm, used = pivots, {"A": 116.0, "C": 118.0}
    await farm.budget(2 * farm.PIVOT_M3 + 10)
    runs = {}
    for key in ("A", "C"):
        source, req = await farm.sealed(key)
        assert (source["net_depth_mm"], source["target_volume_m3"]) == (6.0, farm.PIVOT_M3)
        assert (source["opening_count"], source["opening_duration_sec"], source["soak_sec"]) == (
            farm.OPENINGS,
            farm.OPENING_SEC,
            farm.SOAK_SEC,
        )
        await farm.execute(key, req, duration=farm.OPENING_SEC)
        await farm.a_night_ago(req)
        runs[key] = req
    settled, held, _, left = await farm.aquifer()
    assert settled == 0 and abs(held - 2 * 3750) < ROUNDING and abs(left - 10) < ROUNDING

    for number in range(1, farm.OPENINGS + 1):
        at = farm.first_opening + (number - 1) * dt.timedelta(
            seconds=farm.OPENING_SEC + farm.SOAK_SEC
        )
        assert await farm.dispatch() == 2, number
        for key in ("A", "C"):
            await farm.opening(key, runs[key], number, at, used[key])
        last = number == farm.OPENINGS
        assert await farm.runner() == {"ended" if last else "opening_asked": 2}, number
    for key in ("A", "C"):
        run = (await farm.rt._read_plan_state(runs[key]["plan_id"], tenant_id=farm.tenant))[
            "automatic_run"
        ]
        assert (run["end_reason"], len(run["openings"])) == ("completed", farm.OPENINGS)
    assert await farm.runner() == {}
    await farm.tick()
    total = {key: farm.OPENINGS * m3 for key, m3 in used.items()}  # 3712 and 3776 m3
    assert await farm.aquifer() == (sum(total.values()), 0, 0, 7510 - sum(total.values()))
    for key in ("A", "C"):
        assert await farm.states(runs[key]) == ["released", "released"]
        assert sum(b["m3"] for b in await farm.booked(runs[key])) == total[key]

    # The next advice knows every m3, on the two days the night spans, and nobody reported it.
    await farm.next_morning()
    for key in ("A", "C"):
        days = [await farm.ledger(key, back) for back in (1, 0)]
        stored = total[key] / 500 * 0.8  # 500 m3 is 1 mm on 50 ha; 80 % of it stays
        assert sum(day["irrigation_mm"] for day in days) == pytest.approx(stored)
        advice = await farm.advice(key)
        assert (advice["status"], advice["inputs"]["applied_water_status"]) == (
            "recommendation_ready",
            "recorded",
        )
        assert advice["inputs"]["depletion_mm"] == pytest.approx(
            7.5 + days[1]["etc_mm"] - stored, abs=0.02
        )
        assert advice["recommendation"]["should_irrigate"] is False

    # The report every other morning needs may not take measured water out of the balance.
    if days[1]["irrigation_mm"]:  # the night may have ended before midnight
        answer = await farm.report_no_other_water("C", expect=409)
        assert answer["detail"]["error"] == "irrigation_below_measured_water"
        assert await farm.ledger("C", 0) == days[1]

    # The learning loop hears of each run once, as a whole, with the balance the ledger has.
    for key in ("A", "C"):
        (event,) = await farm.completions(runs[key]["plan_id"])
        envelope = await farm.envelope(event)
        assert (
            envelope["payload"].items()
            >= {
                "source": "automatic_run",
                "openings": farm.OPENINGS,
                "signed_openings": farm.OPENINGS,
                "end_reason": "completed",
            }.items()
        )
        answers = [await handle_envelope(farm.app_pool, envelope) for _ in range(2)]
        assert [a["status"] for a in answers] == ["completed", "replayed"]
        assert answers[0]["applied_depth_mm"] == pytest.approx(total[key] / 500)
        assert answers[0]["applied_volume_quality"] == "measured_meter"
        kept = json.loads(
            await farm.admin.fetchval(
                "SELECT payload FROM irrigation_outcome_evidence WHERE execution_plan_id = $1",
                runs[key]["plan_id"],
            )
        )
        days = [await farm.ledger(key, back) for back in (0, 1)]
        end = next(day for day in days if day["irrigation_mm"])
        assert kept["depletion_after_mm"] == pytest.approx(
            end["depletion_mm"] - end["etc_mm"], abs=0.02
        )


# ── what the farm's size does to the loop ───────────────────────────────────────────────────
async def test_one_decision_opens_the_valve_once_for_half_an_hour_at_most(farm):
    """FARM180-ONE-SHORT-OPENING-PER-DECISION-01. A's advised 51.2 mm net is 64 mm gross, 2560 m3
    on 4 ha: 22 openings of 120 m3, each with its own advice, approval, plan and authorization.
    On C, 40 ha, 25 600 m3: 214 of them, 107 hours of both wells."""
    import math

    await farm.budget(SHARE_M3)
    advice, req = await farm.prepared("A", mm=A_DOSE_MM, opened=dt.datetime.now(UTC))
    gross_mm = advice["recommendation"]["target_refill_mm"] / 0.80
    assert math.ceil(gross_mm * 4 * 10 / A_DOSE_M3) == 22
    assert math.ceil(gross_mm * 40 * 10 / A_DOSE_M3) == 214
    too_long = await farm.execute("A", req, duration=1801, expect=409)
    assert "duration" in json.dumps(too_long), too_long
    await farm.execute("A", req)
    path, body, person = req["steps"][-1]
    again = await farm.call(
        person, "POST", path, {**body, "idempotency_key": "second-opening"}, expect=409
    )
    assert "execution_request_already_exists" in json.dumps(again)
    path, body, person = req["steps"][1]
    again = await farm.call(
        person, "POST", path, {**body, "idempotency_key": "second-plan"}, expect=409
    )
    assert "execution_plan_already_exists" in json.dumps(again)


async def test_a_zone_without_area_never_reserves_or_opens(farm):
    """FARM180-ZONE-RUN-NEVER-SETTLES-01: no area means no whole-field charge."""
    await farm.budget(SHARE_M3)
    zone = f"farm180-zone-{uuid.uuid4().hex[:8]}"
    for name in (zone, f"{zone}-b"):
        await farm.admin.execute(
            "INSERT INTO management_zones (zone_id, field_id, tenant_id) VALUES ($1, $2, $3)",
            name,
            farm.fields["E"],
            farm.ctx["tenant"],
        )
    noon = _local_noon(1)
    _, req = await farm.prepared("E", mm=0.4, opened=noon, zones=[farm.fields["E"], zone])
    for named in (zone, None):
        refused = await farm.execute("E", req, zone=named, expect=409)
        assert "target_zone_mismatch" in json.dumps(refused)
        assert await farm.dispatch() == 0
        used, reserved, _, _ = await farm.aquifer("E")
        assert used == reserved == 0
    # A plan for the zone alone does not even open the valve.
    _, alone = await farm.prepared("C", mm=0.3, opened=noon, zones=[zone])
    refused = await farm.execute("C", alone, zone=zone, expect=409)
    assert "target_zone_mismatch" in json.dumps(refused)


# ── 11. the deficit the platform proposes by itself, and the ledger row it was read from ─────
async def _ledger_ages(farm):
    """Time passes: what a person stated is older than the next decision."""
    await farm._planted(
        "UPDATE water_ledger SET created_at = created_at - interval '1 hour',"
        " updated_at = updated_at - interval '1 hour' WHERE tenant_id = $1::uuid",
        farm.tenant,
    )


async def _proposals(farm, key="A") -> list[dict]:
    """What the daily worker's bridge proposed for the field, oldest first."""
    rows = await farm.admin.fetch(
        "SELECT payload FROM events WHERE tenant_id = $1::uuid AND entity_id = $2"
        " AND event_type = 'decision.water_deficit' ORDER BY occurred_at",
        farm.tenant,
        farm.fields[key],
    )
    return [json.loads(row["payload"]) for row in rows]


async def _worker_proposes(farm, key="A", policy="water-deficit.v1") -> dict:
    """One pass of the real worker with the bridge on; the field's newest proposal."""
    from api.phase_runtime_workers import run_water_ledger_once

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("WATER_DEFICIT_POLICY_VERSION", policy)
        mp.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
        mp.setenv("WATER_DEFICIT_DECISION_THRESHOLD_MM", "1")
        assert await run_water_ledger_once(farm.jobs_pool) > 0
    newest = (await _proposals(farm, key))[-1]
    assert newest["status"] == "candidate_created", newest
    return newest


async def _authorized_proposal(farm, key="A", **worker) -> dict:
    """The bridge's proposal, approved, planned and authorized by people."""
    decision = (await _worker_proposes(farm, key, **worker))["decision_id"]
    now = dt.datetime.now(UTC)
    return await farm.authorize(
        key,
        decision,
        await farm.review(decision),
        mm=A_DOSE_MM,
        start=now - MIN,
        end=now + HOUR,
    )


async def _row(farm, sql, key="A", days_ago=0):
    """A change of the field's day that is not made through the platform's own routes."""
    await farm._planted(
        f"UPDATE water_ledger SET {sql} WHERE field_id = $1 AND ledger_date = $2",
        farm.fields[key],
        _today() - dt.timedelta(days=days_ago),
    )


async def _stated(farm, key="A", days_ago=0, **entry):
    """A person's entry on the field's day, through the platform's route."""
    day = (_today() - dt.timedelta(days=days_ago)).isoformat()
    path = f"/api/v1/fields/{farm.fields[key]}/water-ledger"
    await farm.call("operator", "POST", path, {"ledger_date": day, **entry})


async def _hold(farm) -> list[tuple[str, str]]:
    from api.water_ledger_auto import applied_water_facts

    async with farm.jobs_pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", farm.tenant)
        facts = await applied_water_facts(conn, farm.fields["A"])
    reasons = (facts["applied_water_hold"] or {"reasons": []})["reasons"]
    return [(reason["code"], reason["ledger_date"]) for reason in reasons]


@pytest.mark.parametrize("computed", [False, True])
async def test_rain_on_a_day_a_later_balance_was_stated_before_holds_the_field(farm, computed):
    """Tomorrow's balance, stated this morning, does not know what fell this evening."""
    today = _today().isoformat()
    await farm._planted("DELETE FROM water_ledger WHERE tenant_id = $1::uuid", farm.tenant)
    await _stated(farm, days_ago=1, depletion_mm=55)
    if computed:
        await farm.next_morning()
    await _stated(farm, days_ago=-1, depletion_mm=60)
    assert await _hold(farm) == []
    await _stated(farm, rain_mm=60)
    await farm.next_morning()
    assert await _hold(farm) == [("rain_not_in_balance", today)]
    await _stated(farm, days_ago=-1, depletion_mm=5)
    assert await _hold(farm) == []


async def test_rain_stated_after_a_balance_holds_the_field_until_a_new_one(farm):
    """The next day starts from the balance alone, so rain put on its day later is in no figure."""

    async def hold():
        return await _hold(farm)

    yesterday = (_today() - dt.timedelta(days=1)).isoformat()
    await farm._planted("DELETE FROM water_ledger WHERE tenant_id = $1::uuid", farm.tenant)
    await _stated(
        farm, days_ago=1, depletion_mm=40, rain_mm=5
    )  # said together: the balance knew it
    await farm.next_morning()
    before = (await farm.ledger("A", 0))["depletion_mm"]
    assert "rain_reported_after_balance" not in {code for code, _day in await hold()}
    await _stated(farm, days_ago=1, rain_mm=30)
    await farm.next_morning()
    assert (await farm.ledger("A", 0))["depletion_mm"] == before  # counted by nobody
    assert ("rain_reported_after_balance", yesterday) in await hold()
    await _stated(farm, depletion_mm=20)
    assert await hold() == []


def _named(answer) -> tuple[str, str]:
    """The name of a refusal and its words for a person."""
    assert set(answer["detail"]) >= {"code", "message_ar"}, answer
    return answer["detail"]["code"], answer["detail"]["message_ar"]


async def _decision_db(farm, sql, *args):
    conn = await asyncpg.connect(farm.decision_dsn)
    try:
        async with conn.transaction():
            await conn.execute("SET LOCAL session_replication_role = replica")
            assert (await conn.execute(sql, *args)).endswith(" 1")
    finally:
        await conn.close()


async def test_a_proposal_runs_only_while_its_ledger_row_is_the_one_it_was_read_from(farm):
    """Every way the row can stop being that one refuses by its own name, with nothing reserved
    and nothing sent. Put back, with only rounding and a label changed, the same request runs."""
    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    req = await _authorized_proposal(farm)
    role = await farm.app_pool.fetchval("SELECT current_user")
    kept = json.dumps((await _decision_value(farm, req["decision_id"])).get("ledger_version"))

    async def refused(code, expect=409):
        name, words = _named(await farm.execute("A", req, expect=expect))
        assert name == code and any("\u0600" <= c <= "\u06ff" for c in words), (name, words)
        assert await farm.held_rows() == 0 and await farm.dispatch() == 0

    async def version_is(value):
        await _decision_db(
            farm,
            "UPDATE decision_record SET decision_value = CASE WHEN $2::jsonb IS NULL"
            " THEN decision_value - 'ledger_version'"
            " ELSE decision_value || jsonb_build_object('ledger_version', $2::jsonb) END"
            " WHERE decision_id = $1",
            req["decision_id"],
            value,
        )

    for change, back, code in (
        (
            "depletion_mm = depletion_mm - 5, deficit_mm = deficit_mm - 5",
            "depletion_mm = depletion_mm + 5, deficit_mm = deficit_mm + 5",
            "water_ledger_row_changed",
        ),
        ("raw_mm = raw_mm - 1", "raw_mm = raw_mm + 1", "water_ledger_row_changed"),
        ("taw_mm = taw_mm + 1", "taw_mm = taw_mm - 1", "water_ledger_row_changed"),
        (
            "confidence = confidence / 2",
            "confidence = confidence * 2",
            "water_ledger_row_changed",
        ),
        (
            "decision = replace(decision, 'irrigation_unobserved', 'irrigation_volume_untracked')",
            "decision = replace(decision, 'irrigation_volume_untracked', 'irrigation_unobserved')",
            "water_ledger_row_changed",
        ),
        (
            f"tenant_id = '{farm.other}'",
            f"tenant_id = '{farm.tenant}'",
            "water_ledger_row_not_found",
        ),
    ):
        await _row(farm, change)
        await refused(code)
        await _row(farm, back)
    # Gone altogether: only the next pass of the worker would write the day again.
    await _row(farm, "ledger_date = ledger_date - 300")
    await refused("water_ledger_row_not_found")
    await _row(farm, "ledger_date = ledger_date + 300", days_ago=300)
    # The day before it changed and this one was not recomputed: it is known to be wrong, though its
    # own figures are the same.
    await _row(farm, "depletion_mm = depletion_mm + 3", days_ago=1)
    answer = await farm.execute("A", req, expect=409)
    assert _named(answer)[0] == "water_ledger_day_held"
    reasons = answer["detail"]["applied_water_hold"]["reasons"]
    assert "ledger_day_not_recomputed" in {reason["code"] for reason in reasons}, reasons
    assert await farm.held_rows() == 0 and await farm.dispatch() == 0
    await _row(farm, "depletion_mm = depletion_mm - 3", days_ago=1)
    # A later day, stated before the decision, needs less water than the proposal gives.
    await farm._planted(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, deficit_mm,"
        " created_by, created_at, updated_at) SELECT tenant_id, field_id, ledger_date + 1, 1, 0,"
        " 'farm180-operator', now() - interval '1 day', now() - interval '1 day'"
        " FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        farm.fields["A"],
        _today(),
    )
    await refused("water_ledger_balance_ahead")
    # Water stated for tomorrow before the decision, which no balance holds.
    for figure in ("irrigation_mm", "rain_mm"):
        await _row(farm, f"depletion_mm = NULL, deficit_mm = NULL, {figure} = 60", days_ago=-1)
        await refused("water_ledger_water_ahead")
        await _row(farm, f"{figure} = 0", days_ago=-1)
    # A dry balance for tomorrow, then rain put on the same day: the balance does not know it.
    dry = "depletion_mm = 100, deficit_mm = 99, rain_mm = 60, rain_provenance = "
    dry += "jsonb_build_object('stated_at', now())"
    await _row(farm, dry, days_ago=-1)
    await refused("water_ledger_day_held")
    await _row(
        farm,
        "depletion_mm = NULL, deficit_mm = NULL, rain_mm = 0, rain_provenance = NULL",
        days_ago=-1,
    )
    # Water with no balance on a day that is further off is a mistyped date, not tomorrow's water.
    await farm._planted(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, irrigation_mm, created_by,"
        " created_at, updated_at) SELECT tenant_id, field_id, ledger_date + 2, 60,"
        " 'farm180-operator', now() - interval '1 day', now() - interval '1 day'"
        " FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        farm.fields["A"],
        _today(),
    )
    # Zero is how a person takes it back, and it stops nothing: the same request runs below.
    # Could not look is not "unchanged".
    await farm.admin.execute(f'REVOKE SELECT ON water_ledger FROM "{role}"')
    try:
        await refused("water_ledger_check_unavailable", expect=503)
    finally:
        await farm.admin.execute(f'GRANT SELECT ON water_ledger TO "{role}"')
    # A decision made before proposals kept their row's version, and one whose version was edited.
    await version_is(None)
    await refused("water_ledger_version_missing")
    await version_is(kept.replace('"field_id": "', '"field_id": "x'))
    await refused("water_ledger_version_missing")
    await version_is(kept)

    await _row(
        farm,
        "depletion_mm = depletion_mm + 0.01, deficit_mm = deficit_mm + 0.01, updated_at = now(),"
        " stage = 'other', decision = decision || ';depletion_fraction_default'",
    )
    answer = await farm.execute("A", req)
    assert answer["water_reservation"]["reservation_ids"] and await farm.held_rows() > 0
    path, body, person = req["steps"][-1]
    # The command exists: who asks again learns so, whatever became of the row since.
    await _row(farm, "depletion_mm = 1, deficit_mm = 0")
    assert (await farm.call(person, "POST", path, body))["replay"] is True
    again = await farm.call(
        person, "POST", path, {**body, "idempotency_key": "another"}, expect=409
    )
    assert "execution_request_already_exists" in json.dumps(again), again
    assert await farm.dispatch() == 1


async def _decision_value(farm, decision_id) -> dict:
    conn = await asyncpg.connect(farm.decision_dsn)
    try:
        return json.loads(
            await conn.fetchval(
                "SELECT decision_value::text FROM decision_record WHERE decision_id = $1",
                decision_id,
            )
        )
    finally:
        await conn.close()


async def test_a_persons_correction_stops_the_old_proposal_and_brings_a_new_one(farm):
    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    old = await _authorized_proposal(farm)
    # The same balance, rounding aside, is the same proposal: no second one for a person to read.
    await _row(farm, "depletion_mm = depletion_mm + 0.005", days_ago=1)
    await _worker_proposes(farm)
    assert len(await _proposals(farm)) == 1

    # A person states yesterday's balance and changes nothing: today's figures stand, yet the
    # proposal did not know the statement.
    await _stated(farm, days_ago=1, depletion_mm=64.005, decision="seen at noon")
    code, _ = _named(await farm.execute("A", old, expect=409))
    assert code == "field_water_stated_since"
    # Then it is corrected, which the days after it follow at once.
    await _stated(farm, days_ago=1, depletion_mm=50)
    code, _ = _named(await farm.execute("A", old, expect=409))
    assert code == "water_ledger_row_changed"
    # The next pass proposes the smaller deficit.
    new = await _worker_proposes(farm)
    assert new["decision_id"] != old["decision_id"] and len(await _proposals(farm)) == 2
    code, _ = _named(await farm.execute("A", old, expect=409))
    assert code == "water_ledger_row_changed"
    # It came within a minute of the statement, which it cannot be proven to have known. So the
    # pass after it proposes once more, though the balance is the same.
    await _ledger_ages(farm)
    await farm._planted(
        "UPDATE events SET occurred_at = occurred_at - interval '1 hour'"
        " WHERE tenant_id = $1::uuid AND event_type = 'decision.water_deficit'",
        farm.tenant,
    )
    third = await _authorized_proposal(farm)
    values = [await _decision_value(farm, d) for d in (new["decision_id"], third["decision_id"])]
    assert third["decision_id"] not in (old["decision_id"], new["decision_id"])
    assert values[0]["ledger_version"]["digest"] == values[1]["ledger_version"]["digest"]
    assert await farm.held_rows() == 0
    assert (await farm.execute("A", third))["water_reservation"]["reservation_ids"]
    code, _ = _named(await farm.execute("A", old, expect=409))
    assert code == "water_ledger_row_changed"

    # A balance stated for today is the person's day: the worker proposes nothing on it.
    await _stated(farm, "C", depletion_mm=30)
    held = len(await _proposals(farm, "C"))
    await _worker_proposes(farm)
    assert len(await _proposals(farm, "C")) == held


@pytest.mark.parametrize("reserving", ["true", "false"])
async def test_an_old_proposal_does_not_come_back_with_its_balance(farm, monkeypatch, reserving):
    """The balance goes up and comes back: the first proposal holds the figures of the third. One
    proposal of the day waters the field, whether or not water is reserved for it."""
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", reserving)
    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)

    async def at(yesterday):  # known an hour ago: no proposal is refused for the statement itself
        await _stated(farm, days_ago=1, depletion_mm=yesterday)
        await _ledger_ages(farm)
        return await _authorized_proposal(farm)

    first, second, third = await at(64), await at(67), await at(64)
    fourth = await _authorized_proposal(farm, policy="another-policy")  # the balance stands still
    assert len({req["decision_id"] for req in (first, second, third, fourth)}) == 4
    for old, why in (
        (first, "water_ledger_proposal_superseded"),
        (second, "water_ledger_row_changed"),
        (third, "water_ledger_proposal_superseded"),
    ):
        assert _named(await farm.execute("A", old, expect=409))[0] == why
        assert await farm.held_rows() == 0
    await farm.execute("A", fourth)
    fifth = await _authorized_proposal(farm)
    code, words = _named(await farm.execute("A", fifth, expect=409))
    assert code == "water_ledger_day_already_requested" and "انتظِر" not in words
    assert _named(await farm.execute("A", first, expect=409))[0] == (
        "water_ledger_day_already_requested"
    )
    assert await farm.dispatch() == 1


@pytest.mark.parametrize("reserving", ["true", "false"])
async def test_water_held_for_another_decision_stops_a_proposal_of_the_ledger(
    farm, monkeypatch, reserving
):
    """The water is held for an ordinary decision, whose opening waits to be sent. Whether or not
    the platform still reserves when the ledger's proposal is asked for, one opening is sent."""
    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    now = dt.datetime.now(UTC)
    _advice, ordinary = await farm.prepared("A", mm=A_DOSE_MM, opened=now - MIN)
    proposal = await _authorized_proposal(farm)
    await farm.execute("A", ordinary)
    held = await farm.held_rows()
    assert held > 0
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", reserving)
    answer = await farm.execute("A", proposal, expect=409)
    assert "AQUIFER_FIELD_WATER_ALREADY_HELD" in json.dumps(answer), answer
    assert await farm.held_rows() == held and await farm.dispatch() == 1


async def test_a_rejected_newest_proposal_is_no_promise_of_another(farm):
    """The older one stays refused, and while the balance stands still nothing new is proposed."""
    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    old = await _authorized_proposal(farm)
    newest = await _worker_proposes(farm, policy="another-policy")
    await farm.review(newest["decision_id"], action="reject")
    code, words = _named(await farm.execute("A", old, expect=409))
    assert code == "water_ledger_proposal_superseded" and "انتظِر" not in words
    assert "وقد لا يصدر اقتراحٌ آخر" in words
    held = len(await _proposals(farm))
    await _worker_proposes(farm, policy="another-policy")
    assert len(await _proposals(farm)) == held


@pytest.mark.parametrize("reserving", ["true", "false"])
async def test_a_refusal_met_after_the_check_has_its_words_too(farm, monkeypatch, reserving):
    """A newer proposal is recorded, or carried out, between the platform's check and the request:
    decision-service alone sees it. What the late one held is given back."""
    from api import decision_service_client

    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", reserving)
    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    late = await _authorized_proposal(farm)
    ask, held = decision_service_client.create_execution_request, []

    async def holding():
        return await farm.admin.fetchval(
            "SELECT count(*) FROM irrigation_resource_reservations"
            " WHERE tenant_id = $1::uuid AND state = 'reserved'",
            farm.tenant,
        )

    async def meanwhile(*args, **kwargs):
        monkeypatch.setattr(decision_service_client, "create_execution_request", ask)
        held.append(await holding())
        newer = await _authorized_proposal(farm, policy="another-policy")
        if reserving == "false":  # else the field's water is held for the late one
            await farm.execute("A", newer)
        return await ask(*args, **kwargs)

    monkeypatch.setattr(decision_service_client, "create_execution_request", meanwhile)
    code, words = _named(await farm.execute("A", late, expect=409))
    assert (
        code
        == {
            "true": "water_ledger_proposal_superseded",
            "false": "water_ledger_day_already_requested",
        }[reserving]
    )
    assert (held[0] > 0) is (reserving == "true") and await holding() == 0
    assert "لم تحجز ماءً" not in words and "ما حجزته" in words


async def test_a_task_is_checked_whatever_its_command_is_called(farm, monkeypatch):
    """A person reads the whole task, not its command alone."""
    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    req = await _authorized_proposal(farm)
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", "false")  # else none is taken
    await _row(farm, "deficit_mm = deficit_mm - 5")
    body = {
        "dispatch_authorization_id": req["authorization_id"],
        "execution_plan_id": req["plan_id"],
        "decision_id": req["decision_id"],
        "target_type": "task",
        "target_id": req["device"],
        "operation_type": req["operation"],
        "command_payload": {
            "instruction": "irrigate",
            "max_irrigation_mm": 3,
            "command": "close",
            "field_id": farm.fields["A"],
        },
        "idempotency_key": "task",
    }
    path = f"/api/v1/dispatch-authorizations/{req['authorization_id']}/execute"
    answer = await farm.call("operator", "POST", path, body, expect=409)
    assert _named(answer)[0] == "water_ledger_row_changed"
    assert await farm.held_rows() == 0
    body |= {"target_type": "equipment", "idempotency_key": "valve"}
    body["command_payload"] = {
        "device_id": req["device"],
        "command": "close",
        "field_id": farm.fields["A"],
    }
    await farm.call("operator", "POST", path, body)


async def test_a_refusal_does_not_deny_the_water_an_earlier_attempt_holds(farm, monkeypatch):
    """The first attempt holds water and gets no answer: its request may exist, so it is kept."""
    from api import decision_service_client
    from fastapi import HTTPException

    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    req = await _authorized_proposal(farm)

    async def no_answer(*_args, **_kwargs):
        raise HTTPException(502, "decision-service")

    with monkeypatch.context() as mp:
        mp.setattr(decision_service_client, "create_execution_request", no_answer)
        await farm.execute("A", req, expect=503)
    held = await farm.held_rows()
    assert held > 0
    await _row(farm, "deficit_mm = deficit_mm - 5")
    code, words = _named(await farm.execute("A", req, expect=409))
    assert code == "water_ledger_row_changed" and await farm.held_rows() == held
    assert "لم يُحجَز ماءٌ" not in words and "محاولةٌ سابقة" in words


async def test_a_correction_being_written_is_waited_for(farm):
    """The field's ledger is locked for the comparison, as it is for every correction."""
    from api.water_ledger_compute import lock_field_ledger

    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    req = await _authorized_proposal(farm)
    person = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
    try:
        async with person.transaction():
            await lock_field_ledger(person, farm.fields["A"])
            await person.execute(
                "UPDATE water_ledger SET deficit_mm = deficit_mm - 5"
                " WHERE field_id = $1 AND ledger_date = $2",
                farm.fields["A"],
                _today(),
            )
            asked = asyncio.create_task(farm.execute("A", req, expect=409))
            await asyncio.sleep(1)
            assert not asked.done()
    finally:
        await person.close()
    assert _named(await asked)[0] == "water_ledger_row_changed"


async def test_the_comparison_is_of_one_tenant_one_field_and_one_plan(farm):
    """Asked past the row security, and with versions that are whole but of something else."""
    from api import water_decision_bridge as bridge
    from api.irrigation_automatic_reservation import AutomaticReservationRefused
    from api.water_ledger_compute import ledger_timezone

    from shared import water_ledger_version as versions

    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    req, other = await _authorized_proposal(farm), await _authorized_proposal(farm, "C")
    plan = await bridge._ledger_plan(req["plan_id"], tenant_id=farm.tenant)

    async def said(plan=plan, now=None):
        async with farm.admin.transaction():
            await farm.admin.execute(
                "SELECT set_config('app.current_tenant', $1, true)", farm.tenant
            )
            try:
                return await bridge._require_current_row(
                    farm.admin,
                    tenant_id=farm.tenant,
                    authorization_id=req["authorization_id"],
                    plan=plan,
                    device_id=req["device"],
                    now=now or dt.datetime.now(UTC),
                )
            except AutomaticReservationRefused as exc:
                return exc.detail["code"]

    version = plan["ledger_version"]
    assert await said() == version["digest"]
    for identity in ({"tenant_id": farm.other}, {"field_id": farm.fields["C"]}):
        figures = version["figures"] | identity
        whole = version | {"figures": figures, "digest": versions._digest(figures)}
        assert versions.readable_version(whole)
        assert await said(plan | {"ledger_version": whole}) == "water_ledger_version_missing"
    # Row security would hide this row too; the question does not lean on it.
    await _row(farm, f"tenant_id = '{farm.other}'")
    assert await said() == "water_ledger_row_not_found"
    await _row(farm, f"tenant_id = '{farm.tenant}'")
    # A later balance that does not say what the field needs confirms nothing.
    for deficit in ("NULL", "'NaN'"):
        await farm._planted(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, deficit_mm,"
            " created_by, created_at, updated_at) SELECT tenant_id, field_id, ledger_date + 1, 1,"
            f" {deficit}, 'farm180-operator', now() - interval '1 day', now() - interval '1 day'"
            " FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            farm.fields["A"],
            _today(),
        )
        assert await said() == "water_ledger_balance_ahead"
        assert await said(now=dt.datetime.now(UTC) + dt.timedelta(days=1)) == (
            "water_ledger_later_balance"
        )
        await farm._planted(
            "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date > $2",
            farm.fields["A"],
            _today(),
        )
    # The next day, by its newest row: who stated what of it is another question (``created_at``).
    figures, tomorrow = version["figures"], dt.datetime.now(UTC) + dt.timedelta(days=1)
    lacks, raw = figures["deficit_mm"], figures["raw_mm"]
    assert lacks > 1 and raw > 0
    await farm._planted(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, created_by, created_at,"
        " updated_at) SELECT tenant_id, field_id, ledger_date + 1, 'farm180-operator',"
        " now() - interval '1 day', now() - interval '1 day'"
        " FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        farm.fields["A"],
        _today(),
    )
    assert await said() == version["digest"]  # a day still ahead, with nothing to say
    assert await said(now=tomorrow) == "water_ledger_later_day_open"
    for depletion, deficit, its_raw, answer in (
        (raw + lacks, lacks, raw, version["digest"]),
        (raw + lacks, lacks, "NULL", version["digest"]),
        (1, lacks, raw, "water_ledger_later_balance"),
        (1, lacks, "NULL", "water_ledger_later_balance"),
        (raw + lacks - 1, lacks, raw, "water_ledger_later_balance"),
        (raw + lacks, lacks - 1, raw, "water_ledger_later_balance"),
        (raw + lacks, lacks, raw + 5, "water_ledger_later_balance"),
    ):
        await farm._planted(
            f"UPDATE water_ledger SET depletion_mm = {depletion}, deficit_mm = {deficit},"
            f" raw_mm = {its_raw} WHERE field_id = $1 AND ledger_date > $2",
            farm.fields["A"],
            _today(),
        )
        assert await said(now=tomorrow) == answer, (depletion, deficit, its_raw)
        ahead = answer.replace("later_balance", "balance_ahead")
        assert await said() == ahead, (depletion, deficit, its_raw)
    # A dry balance written for a day still ahead never speaks for the day that has begun.
    await farm._planted(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, deficit_mm,"
        " raw_mm, created_by, created_at, updated_at) SELECT tenant_id, field_id, ledger_date + 2,"
        f" {raw + lacks}, {lacks}, {raw}, 'farm180-operator',"
        " now() - interval '1 day', now() - interval '1 day'"
        " FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        farm.fields["A"],
        _today(),
    )
    for its_figures, answer in (
        ("depletion_mm = NULL, deficit_mm = NULL", "water_ledger_later_day_open"),
        ("depletion_mm = 1, deficit_mm = 0", "water_ledger_later_balance"),
        (f"depletion_mm = {raw + lacks}, deficit_mm = {lacks}", version["digest"]),
    ):
        await farm._planted(
            f"UPDATE water_ledger SET {its_figures}, raw_mm = {raw}"
            " WHERE field_id = $1 AND ledger_date = $2::date + 1",
            farm.fields["A"],
            _today(),
        )
        assert await said(now=tomorrow) == answer, its_figures
    # A day begins at the field's midnight (Aden, three hours before UTC's).
    await farm._planted(
        "UPDATE water_ledger SET depletion_mm = NULL, deficit_mm = NULL"
        " WHERE field_id = $1 AND ledger_date > $2",
        farm.fields["A"],
        _today(),
    )
    midnight = dt.datetime.combine(
        _today() + dt.timedelta(days=1), dt.time(), ZoneInfo(ledger_timezone())
    )
    assert await said(now=midnight - dt.timedelta(minutes=1)) == version["digest"]
    assert await said(now=midnight) == "water_ledger_later_day_open"
    await farm._planted(
        "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date > $2",
        farm.fields["A"],
        _today(),
    )
    # An authorization of one proposal with the plan of another: the owner names the mistake.
    await _row(farm, "deficit_mm = deficit_mm - 5", "C")
    mixed = {**req, "plan_id": other["plan_id"], "decision_id": other["decision_id"]}
    answer = await farm.execute("A", mixed, expect=409)
    assert "execution_plan_id_mismatch" in json.dumps(answer), answer


@pytest.mark.parametrize("figure", ["NaN", "Infinity"])
async def test_a_figure_that_is_no_number_is_refused_by_name(farm, figure):
    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    req = await _authorized_proposal(farm)
    for column in ("deficit_mm", "depletion_mm", "confidence"):
        kept = await farm.admin.fetchval(
            f"SELECT {column} FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            farm.fields["A"],
            _today(),
        )
        await _row(farm, f"{column} = '{figure}'")
        code, words = _named(await farm.execute("A", req, expect=409))
        assert code == "water_ledger_row_unreadable" and words, column
        assert await farm.held_rows() == 0
        await _row(farm, f"{column} = {kept!r}")
    await farm.execute("A", req)


async def test_decision_service_asks_for_the_platforms_word_and_never_for_a_close(farm):
    """The routes of decision-service, called without the platform: no opening of such a decision
    is requested on the caller's word, nor on another version's. A CLOSE always is."""
    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    await _ledger_ages(farm)
    req = await _authorized_proposal(farm)
    value = await _decision_value(farm, req["decision_id"])
    digest = (value.get("ledger_version") or {}).get("digest")
    path = f"/v1/dispatch-authorizations/{req['authorization_id']}/execute"

    def body(verb):
        payload = {"execution_plan_id": req["plan_id"]}
        if verb == "open":
            payload["duration_sec"] = 600
        return {
            "dispatch_authorization_id": req["authorization_id"],
            "execution_plan_id": req["plan_id"],
            "decision_id": req["decision_id"],
            "target_type": "equipment",
            "target_id": req["device"],
            "operation_type": "irrigation",
            "command_payload": {
                "device_id": req["device"],
                "command": verb,
                "field_id": farm.fields["A"],
                "payload": payload,
            },
            "idempotency_key": f"direct-{verb}",
        }

    async def asked(verb="open", said=None, *, key=None, service="sahool-platform", signed=None):
        query = "" if said is None else f"?ledger_version={said}"
        headers = {"X-Tenant-Id": farm.tenant, "X-Requested-By": "someone"}
        if key:
            headers |= tenant_assertion_headers(
                key=key,
                key_id="current",
                service=service,
                tenant_id=farm.tenant,
                method="POST",
                path=path + (query if signed is None else f"?ledger_version={signed}"),
            )
        answer = await farm.http.post(path + query, json=body(verb), headers=headers)
        return answer.status_code, answer.json().get("detail")

    token = os.environ["DECISION_SERVICE_TOKEN"]
    assert await asked() == (409, "water_ledger_check_required")
    assert await asked(said=digest) == (403, "water_ledger_check_invalid")
    assert await asked(said=digest, key="k" * 48) == (403, "water_ledger_check_invalid")
    assert await asked(said=digest, key=token, service="edge") == (
        403,
        "water_ledger_check_invalid",
    )
    assert await asked(said=digest, key=token, signed="0" * 64) == (
        403,
        "water_ledger_check_invalid",
    )
    assert await asked(said="0" * 64, key=token) == (409, "water_ledger_check_required")
    assert await farm.dispatch() == 0
    # The ledger says something else by now, and the valve may still be closed.
    await _row(farm, "depletion_mm = 1, deficit_mm = 0")
    assert (await asked("close"))[0] == 200
    assert await farm.dispatch() == 1


async def test_a_queued_opening_waits_for_a_balance_that_can_be_read_and_dies_with_a_new_one(farm):
    """Between the request and the valve the balance may still be corrected."""
    from api.irrigation_runtime_orchestrator import automatic_irrigation_preopen
    from fastapi import HTTPException

    await farm.budget(SHARE_M3)
    now = dt.datetime.now(UTC)
    source = farm.ctx["source"]
    await farm.admin.execute(
        "UPDATE irrigation_water_sources SET maximum_allowed_ec_ds_m = 3 WHERE id = $1", source
    )
    await farm.call(
        "agronomist",
        "POST",
        f"/api/v1/irrigation/water-sources/{source}/quality-samples",
        {
            "sampled_at": (now - HOUR).isoformat(),
            "quality": "certified",
            "ec_ds_m": "1.2",
            "laboratory": "Synthetic Lab",
            "report_ref": "farm180-ledger",
        },
        expect=201,
    )
    await _ledger_ages(farm)
    req = await _authorized_proposal(farm)
    await farm.execute("A", req)

    deficit = await farm.admin.fetchval(
        "SELECT deficit_mm FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
        farm.fields["A"],
        _today(),
    )

    async def preopen(**named):
        asked = {
            "execution_request_id": req["command_id"],
            "dispatch_authorization_id": req["authorization_id"],
            "execution_plan_id": req["plan_id"],
        }
        return await automatic_irrigation_preopen(
            actor=farm._user(),
            field_id=farm.fields["A"],
            device_id=req["device"],
            duration_ms=1_800_000,
            **(asked | named),
        )

    verdict = await preopen()
    assert (verdict["allowed"], verdict["reason"]) == (True, None), verdict
    async with _soil_ece(farm, "A", (1, 0, 1), (12, 30, 0)):
        verdict = await preopen()
        assert (verdict["allowed"], verdict["reason"]) == (False, "soil_salinity_review_required")
    await _row(farm, "deficit_mm = deficit_mm - 1")
    verdict = await preopen()
    assert (verdict["allowed"], verdict["reason"]) == (
        False,
        "water_ledger_decision_not_current",
    )
    await _row(farm, "deficit_mm = deficit_mm + 1")
    assert (await preopen())["allowed"] is True
    await _row(farm, "deficit_mm = 'NaN'")
    assert (await preopen())["reason"] == "water_ledger_decision_not_current"
    await _row(farm, f"deficit_mm = {deficit!r}")
    # What the bridge once announced is no record of what is being opened.
    await farm._planted(
        "DELETE FROM events WHERE tenant_id = $1::uuid AND event_type = 'decision.water_deficit'",
        farm.tenant,
    )
    assert (await preopen())["allowed"] is True
    await _row(farm, "deficit_mm = deficit_mm - 1")
    assert (await preopen())["reason"] == "water_ledger_decision_not_current"
    await _row(farm, f"deficit_mm = {deficit!r}")
    with pytest.raises(HTTPException) as unknown:  # an actuator that does not name the plan
        await preopen(execution_plan_id=None)
    assert (unknown.value.status_code, unknown.value.detail) == (503, "water_preopen_unavailable")
    with pytest.MonkeyPatch.context() as mp:  # the plan's owner does not answer
        mp.setenv("DECISION_SERVICE_URL", "http://127.0.0.1:1")
        with pytest.raises(HTTPException) as unknown:
            await preopen()
    assert (unknown.value.status_code, unknown.value.detail) == (503, "water_preopen_unavailable")
    await _stated(farm, depletion_mm=20)
    assert (await preopen())["reason"] == "water_ledger_decision_not_current"


async def test_a_queued_opening_of_a_superseded_proposal_is_not_opened(farm):
    """Requested while it was the newest; a newer one was recorded before its valve opened."""
    from api.water_decision_bridge import ledger_opening_blocker

    await farm.budget(SHARE_M3)
    await _ledger_ages(farm)
    req = await _authorized_proposal(farm)
    await farm.execute("A", req)

    async def blocked():
        return await ledger_opening_blocker(
            actor=farm._user(),
            field_id=farm.fields["A"],
            device_id=req["device"],
            dispatch_authorization_id=req["authorization_id"],
            execution_plan_id=req["plan_id"],
        )

    assert await blocked() is None
    await _worker_proposes(farm, policy="another-policy")
    assert await blocked() == "water_ledger_decision_not_current"


@contextlib.asynccontextmanager
async def _soil_ece(farm, key, *readings):
    """Laboratory ECe of the field, accepted now: (dS/m, top of its 30 cm, days since sampled)."""
    field = farm.fields[key]
    for value, top, days in readings:
        sample = str(uuid.uuid4())
        await farm.admin.execute(
            "INSERT INTO lab_samples (sample_id, tenant_id, field_id, kind, sampled_on,"
            " depth_cm_from, depth_cm_to, latitude, longitude, status, created_by)"
            " VALUES ($1, $2::uuid, $3, 'soil', $4, $5, $6, 15.4, 44.2, 'approved', 'lab')",
            sample,
            farm.tenant,
            field,
            _today() - dt.timedelta(days=days),
            top,
            top + 30,
        )
        await farm.admin.execute(
            "INSERT INTO soil_lab_results (result_id, tenant_id, sample_id, analyte, value_json,"
            " unit, method_code, quality_status, observed_at, approved_by, approved_at)"
            " VALUES ($1, $2::uuid, $3, 'ec_dsm', $4::jsonb, 'dS/m', 'saturated_paste',"
            " 'approved', now(), 'reviewer', now())",
            uuid.uuid4(),
            farm.tenant,
            sample,
            json.dumps(value),
        )
    try:
        yield
    finally:
        await farm.admin.execute(
            "DELETE FROM soil_lab_results r USING lab_samples s WHERE s.tenant_id = $1::uuid"
            " AND r.tenant_id = s.tenant_id AND r.sample_id = s.sample_id AND s.field_id = $2",
            farm.tenant,
            field,
        )
        await farm.admin.execute(
            "DELETE FROM lab_samples WHERE tenant_id = $1::uuid AND field_id = $2",
            farm.tenant,
            field,
        )


@pytest.mark.parametrize("critical", [(12, 0, 0), (12, 30, 0), (12, 60, 400)])
async def test_a_critical_soil_reading_accepted_after_the_authorization_stops_the_opening(
    farm, critical
):
    """At any depth, and past its age too: the owner asks for a person. Nothing is held."""
    await farm.budget(SHARE_M3)
    _, req = await farm.prepared("A", mm=0.4, opened=dt.datetime.now(UTC))
    async with _soil_ece(farm, "A", critical):
        refused = await farm.execute("A", req, expect=409)
        assert "SOIL_SALINITY_REVIEW_REQUIRED" in json.dumps(refused)
        assert await farm.held_rows() == 0 and await farm.dispatch() == 0
    # A later reading of the same depth answers it, and a low one alone never stopped anything.
    value, top, _ = critical
    async with _soil_ece(farm, "A", (value, top, 5), (2, top, 1)):
        await farm.execute("A", req)
        assert await farm.held_rows() > 0


# ── advice holds for the field it was given about (ADR-0055), over HTTP between the owners ───
CHANGED = "field_changed_since_advice"
AGENT_TOKEN, AGENT_KEY = "farm180-agent-token-value", "farm180-assertion-key-" + uuid.uuid4().hex


@pytest.fixture
def advisor(monkeypatch):
    """What the advisor needs to have the platform record its advice."""
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", AGENT_TOKEN)
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", AGENT_KEY)


async def _advised(farm, key) -> str:
    """The receipt of advice about the field as it is now."""
    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    path, field = "/internal/events/ai-advice", farm.fields[key]
    answer = await farm.platform.post(
        path,
        json={"tenant_id": farm.tenant, "field_id": field, "question": "irrigate today?"},
        headers={
            "X-Agent-Token": AGENT_TOKEN,
            **tenant_assertion_headers(
                key=AGENT_KEY,
                key_id="current",
                service="ai_agronomist",
                tenant_id=farm.tenant,
                method="POST",
                path=path,
            ),
        },
    )
    assert answer.status_code == 200 and answer.json()["receipt_id"], answer.text[:600]
    return answer.json()["receipt_id"]


async def _cited(farm, key, receipt=None) -> str:
    """A decision that cites this advice, or advice about the field as it is now, stored by
    decision-service."""
    from api import decision_service_client

    recorded = await decision_service_client.record_decision(
        {
            "field_id": farm.fields[key],
            "decision_type": "irrigation",
            "stage": "candidate",
            "decision_value": {
                "candidate_lineage_id": f"cited-{uuid.uuid4().hex}",
                "recommendation": {"should_irrigate": True, "target_refill_mm": B_GROSS_MM},
                "advice_receipt_id": receipt or await _advised(farm, key),
            },
            "created_by": "the-test",
        },
        tenant_id=farm.tenant,
    )
    return recorded["decision_id"]


async def _crop(farm, key, crop):
    path = f"/api/v1/fields/{farm.fields[key]}"
    await farm.call("operator", "PATCH", path, {"crop": crop})


def _void(answer) -> None:
    code, words = _named(answer)
    assert (code, answer["detail"]["reason"]) == ("ADVICE_AUDIT_RECEIPT_UNVERIFIED", CHANGED)
    assert "اطلب نصيحةً جديدة" in words


async def _reserved(farm) -> list[tuple[str, str | None]]:
    rows = await farm.admin.fetch(
        "SELECT DISTINCT state, release_reason FROM irrigation_resource_reservations"
        " WHERE tenant_id = $1 ORDER BY 1",
        farm.ctx["tenant"],
    )
    return [tuple(row) for row in rows]


async def _ready(farm, key) -> dict:
    """A cited decision with its approval, plan and authorization for one opening."""
    decision, now = await _cited(farm, key), dt.datetime.now(UTC)
    review = await farm.review(decision)
    return await farm.authorize(key, decision, review, mm=A_DOSE_MM, start=now, end=now + HOUR)


async def test_an_opening_on_advice_goes_out_only_while_its_field_is_the_same(farm, advisor):
    await farm.budget(SHARE_M3)
    void = await _ready(farm, "A")
    await _crop(farm, "A", "maize")
    _void(await farm.execute("A", void, expect=409))
    # The water was held before decision-service was asked, and all of it is back.
    assert await _reserved(farm) == [("cancelled", f"dispatch_refused:{CHANGED}")]
    assert await farm.aquifer() == (0, 0, 0, SHARE_M3) and await farm.dispatch() == 0

    # Asked again the advisor speaks of the field as it is, and the opening goes out.
    req = await _ready(farm, "A")
    held = await farm.execute("A", req)
    assert held["water_reservation"]["reservation_ids"]
    # From here the field may change: the opening is queued, and a second request is told of it.
    await _crop(farm, "A", "wheat")
    second = await farm.execute("A", req, expect=409, again="-again")
    assert "execution_request_already_exists" in json.dumps(second) and CHANGED not in str(second)
    assert await farm.dispatch() == 1
    # No CLOSE waits for the state of any advice.
    await farm.close_request("A")
    assert await farm.dispatch() == 1


async def test_a_run_on_advice_ends_at_the_first_opening_after_its_field_changed(
    pivots, advisor, monkeypatch
):
    """Each opening asks for itself: the ones before it are no answer for the field as it is now."""
    from api import decision_service_client

    farm, record = pivots, decision_service_client.record_decision
    await farm.budget(farm.PIVOT_M3 + 10)
    receipt = await _advised(farm, "A")

    async def citing(payload, **named):  # the run is proposed on that advice
        value = payload["decision_value"] | {"advice_receipt_id": receipt}
        return await record(payload | {"decision_value": value}, **named)

    with monkeypatch.context() as patched:
        patched.setattr(decision_service_client, "record_decision", citing)
        _, req = await farm.sealed("A")
    assert (await _decision_value(farm, req["decision_id"]))["advice_receipt_id"] == receipt
    await farm.execute("A", req, duration=farm.OPENING_SEC)
    await farm.a_night_ago(req)
    step = dt.timedelta(seconds=farm.OPENING_SEC + farm.SOAK_SEC)
    for number in (1, 2):
        assert await farm.dispatch() == 1, number
        await farm.opening("A", req, number, farm.first_opening + (number - 1) * step, 116.0)
        if number == 1:
            assert await farm.runner() == {"opening_asked": 1}
    await _crop(farm, "A", "maize")
    assert await farm.runner() == {"ended": 1}
    state = await farm.rt._read_plan_state(req["plan_id"], tenant_id=farm.tenant)
    run = state["automatic_run"]
    assert (run["end_reason"], len(run["openings"])) == (CHANGED, 2)
    assert await farm.dispatch() == 0 and await farm.runner() == {}


async def test_a_person_irrigates_on_advice_only_while_its_field_is_the_same(farm, advisor):
    """Nobody asks for an execution request here: creating, approving and starting ask instead."""
    await farm.budget(SHARE_M3)

    async def runs():
        return await farm.admin.fetch(
            "SELECT state FROM irrigation_manual_executions WHERE tenant_id = $1::uuid ORDER BY 1",
            farm.tenant,
        )

    await _crop(farm, "B", "barley")
    decided = await _cited(farm, "B")
    await _crop(farm, "B", "wheat")
    _void(await farm.manual_plan(decided=decided, created=409))
    assert await runs() == []
    # The field as the advice described it: the same advice holds again.
    await _crop(farm, "B", "barley")
    run = await farm.manual_run()
    await _crop(farm, "B", "wheat")
    _void(await farm.manual(run, "approved", expect=409))
    assert await farm.held_rows() == 0
    await _crop(farm, "B", "barley")
    await farm.manual(run, "approved")
    assert await _reserved(farm) == [("reserved", None)]
    await _crop(farm, "B", "wheat")
    _void(await farm.manual(run, "started", expect=409))
    assert [row["state"] for row in await runs()] == ["approved"]
    await farm.manual(run, "cancelled")  # and gives the water back
    assert await farm.aquifer("B") == (0, 0, 0, SHARE_M3)

    # The field changes while the water runs. It is stopped, and what ran is recorded as it was.
    run = await farm.manual_plan(decided=await _cited(farm, "B"))
    await farm.manual(run, "approved")
    await farm.manual(run, "started")
    await _crop(farm, "B", "barley")
    await farm.manual(run, "stopped")
    confirmed = await farm.confirmed_by_hand(run, B_USED_M3)
    assert confirmed["plan_violations"] == [CHANGED]


async def _analysed(farm, key):
    """A soil sample of the field with its result, approved by another person than entered it."""
    lab, seen = "/api/v1/lab", dt.datetime.now(UTC) - HOUR
    where = {"field_id": farm.fields[key], "kind": "soil", "latitude": 15.0, "longitude": 44.0}
    depth = {"sampled_on": str(seen.date()), "depth_cm_from": 0, "depth_cm_to": 30}
    sample = (await farm.call("operator", "POST", f"{lab}/samples", where | depth))["sample_id"]
    result = {"sample_id": sample, "ph": 7.9, "observed_at": seen.isoformat()}
    await farm.call("operator", "POST", f"{lab}/soil-results", result)
    path = f"{lab}/samples/{sample}/transition"
    await farm.call("approver", "POST", path, {"target_status": "approved"})


@pytest.mark.parametrize("recorded", [CHANGED, "advice_field_check_unavailable"])
async def test_a_soil_result_approved_since_voids_advice_and_records_what_ran(
    farm, advisor, monkeypatch, recorded
):
    from api import persisted_canonical_repositories as repositories
    from fastapi import HTTPException

    await farm.budget(SHARE_M3)
    try:
        receipt, ready = await _advised(farm, "A"), await _ready(farm, "A")
        await _analysed(farm, "A")
        with pytest.raises(HTTPException) as refused:
            await _cited(farm, "A", receipt)
        assert (refused.value.status_code, refused.value.detail["reason"]) == (422, CHANGED)
        _void(await farm.execute("A", ready, expect=409))
        assert await farm.dispatch() == 0

        # Approved while the water of a person's run is on: it is stopped, and recorded as it was.
        run = await farm.manual_plan(decided=await _cited(farm, "B"))
        await farm.manual(run, "approved")
        await farm.manual(run, "started")
        await _analysed(farm, "B")
        await farm.manual(run, "stopped")

        async def unreadable(conn, **_):
            return await conn.fetch("SELECT no_such_column FROM soil_lab_results")

        if recorded != CHANGED:  # nor does a failed read refuse what ran
            monkeypatch.setattr(repositories, "_advisor_soil_rows", unreadable)
        confirmed = await farm.confirmed_by_hand(run, B_USED_M3)
        assert confirmed["plan_violations"] == [recorded]
    finally:  # a result keeps its sample from being deleted with the field
        for table in ("soil_lab_results", "lab_samples"):
            await farm.admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", farm.tenant)


async def test_an_older_decision_service_stops_a_person_only_where_advice_is_cited(
    farm, advisor, monkeypatch
):
    """It says nothing of advice with the plan; its own list of decisions shows who cites it."""
    from api.routers import irrigation_engineering as route

    await farm.budget(SHARE_M3)
    newer = route.get_execution_plan_state

    async def older(plan_id, *, tenant_id=None):
        state = await newer(plan_id, tenant_id=tenant_id)
        assert state.pop("advice_check")
        return state

    monkeypatch.setattr(route, "get_execution_plan_state", older)
    refused = await farm.manual_plan(decided=await _cited(farm, "B"), created=503)
    assert refused["detail"] == "advice_field_check_unavailable"
    await farm.manual(await farm.manual_plan(), "approved")
