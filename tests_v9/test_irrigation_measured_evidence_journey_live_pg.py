"""Better evidence must not stop a farm's water, and a manual plan must state the water to pump.

Four defects a full-journey test of a 180 ha farm found, each on live PostgreSQL through the real
driver, the real platform routes and a real decision-service process:

* a measured soil profile with a validated root policy made the daily ledger skip the field: the
  profile's ``effective_at`` reached a ``timestamptz`` parameter as text, which asyncpg refuses and
  a mocked connection accepts;
* the advice route with a declared manual system answered 500, first for the same reason, then
  because the evidence held a ``date`` that the decision-service client cannot write as JSON;
* a manual plan of a decision without such a declaration had to state the decision's NET depth,
  while the reservation, the area and the ledger read the same number as the GROSS depth pumped;
* the advice said nothing when the field's own water source would refuse the opening.

Simulated, at the owners' edge: weather-service (forecast, ET0) and soil-service (the profile).

Requires TEST_DATABASE_URL (restricted role) and TEST_DATABASE_ADMIN_URL.
MEASURED_EVIDENCE_JOURNEY_CERTIFICATION_REQUIRED=1 turns every skip into a failure.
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
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import pytest

# Switch read before any import (test_certification_switch_precedes_importorskip).
_CERTIFICATION_REQUIRED = os.getenv("MEASURED_EVIDENCE_JOURNEY_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
    import httpx
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    httpx = pytest.importorskip("httpx")

from tests_v9.test_water_ledger_et0_provenance_live_pg import (  # noqa: E402
    _WHY,
    ADMIN_DSN,
    ROOT,
    _pm_product,
    _today,
    _World,
)

APP_DSN = os.getenv("TEST_DATABASE_URL", "")
_WHY = _WHY or ("" if APP_DSN else "TEST_DATABASE_URL not set")
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        "MEASURED_EVIDENCE_JOURNEY_CERTIFICATION_REQUIRED=1 but the live database is unusable: "
        + _WHY
    )
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]

UTC = dt.UTC
HOUR, MIN = dt.timedelta(hours=1), dt.timedelta(minutes=1)
DECISION = ROOT / "services" / "decision-service"
TOKEN = "measured-evidence-" + uuid.uuid4().hex
MANUAL = "/api/v1/irrigation/engineering/manual-executions"

# By hand. Field B, 56 ha, depletion 2 mm: the advised refill is 80 % of it, 1.6 mm NET. At an
# application efficiency of 0.80 the pump must give 1.6 / 0.80 = 2.0 mm GROSS, and 1 mm over
# 1 ha is 10 m3: 2.0 x 56 x 10 = 1120 m3. A meter that reads 1100 m3 proves 1100 / 560 =
# 1.964 mm gross, of which 1.964 x 0.80 = 1.571 mm entered the soil.
AREA_HA, NET_MM, GROSS_MM, GROSS_M3 = 56, 1.6, 2.0, 1120
METERED_M3, STORED_MM = 1100, 1100 / 560 * 0.8


@pytest.fixture(scope="module")
def decision_service():
    """A real decision-service, system of record, on a throwaway database as the app role."""
    name = f"mej_dec_{uuid.uuid4().hex[:10]}"

    def dsn(base: str) -> str:
        return urlunsplit(urlsplit(base)._replace(path=f"/{name}"))

    async def admin(sql: str, target: str = ADMIN_DSN):
        conn = await asyncpg.connect(target)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    role = urlsplit(APP_DSN).username
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    asyncio.run(admin(f'CREATE DATABASE "{name}"'))
    process = None
    try:
        subprocess.run(
            [sys.executable, "migration_runner.py", "--apply"],
            cwd=DECISION,
            env={
                **env,
                "DATABASE_URL": dsn(ADMIN_DSN),
                "DECISION_SERVICE_ALLOW_SCHEMA_CHANGE": "true",
            },
            check=True,
            capture_output=True,
            timeout=180,
        )
        asyncio.run(
            admin(
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role}"',
                dsn(ADMIN_DSN),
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
                "DATABASE_URL": dsn(APP_DSN),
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
        yield url
    finally:
        if process is not None:
            process.terminate()
            process.wait(timeout=20)
        asyncio.run(admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


class _Farm(_World):
    """Fields of one tenant, the daily worker's pool, and the platform's routes for two people."""

    def __init__(self, monkeypatch, decision_url=None):
        super().__init__(monkeypatch)
        self.decision_url = decision_url
        self.generated_at = dt.datetime.now(UTC) - 2 * HOUR
        self.profile_stamps: dict[str, str] = {}

    async def __aenter__(self):
        await super().__aenter__()
        import api.main as main
        from api import (
            canonical_root_zone_profile,
            canonical_water_state,
            weather_service_client,
        )
        from api.routers import irrigation_recommendation
        from core.canonical_schemas import UserRole, UserSchema

        self.people = {
            name: UserSchema(
                # An integer in text, as the auth service issues it (users.id).
                user_id=str(uuid.uuid4().int % 2_000_000_000),
                tenant_id=self.tenant,
                role=UserRole.OWNER,
                name_ar="u",
            )
            for name in ("planner", "reviewer")
        }
        self.acting = self.people["planner"]
        self.app_pool = await asyncpg.create_pool(APP_DSN, min_size=1, max_size=4)
        flags = await self.app_pool.fetchrow(
            "SELECT rolsuper OR rolbypassrls AS free FROM pg_roles WHERE rolname = current_user"
        )
        assert flags["free"] is False, "TEST_DATABASE_URL must be a NOBYPASSRLS role"
        self.mp.setattr(main, "_DB_POOL", self.app_pool)
        self.mp.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)
        self.mp.setitem(main.app.dependency_overrides, main.get_current_user, lambda: self.acting)
        for key, value in {
            "SOIL_SERVICE_URL": "http://127.0.0.1:1",
            "SAHOOL_ENV": "development",
            "DECISION_SERVICE_URL": self.decision_url or "http://127.0.0.1:1",
            "DECISION_SERVICE_TOKEN": TOKEN,
        }.items():
            self.mp.setenv(key, value)
        self.mp.delenv("REDIS_URL", raising=False)

        async def soil(*, tenant_id, field_id):
            return self._soil(field_id)

        async def series(**kw):
            n = len(kw["daily_dates"])
            return {"daily_et0_mm": [5.0] * n, "methods": ["fao56_penman_monteith"] * n}

        async def et0(**_kw):
            return {**_pm_product(), "valid_time": _today().isoformat()}

        self.mp.setattr(canonical_root_zone_profile, "get_soil_hydraulic_profile", soil)
        self.mp.setattr(canonical_water_state, "get_weather_forecast", self._forecast)
        self.mp.setattr(canonical_water_state, "get_et0_series", series)
        self.mp.setattr(irrigation_recommendation, "_engine_et0", et0)
        self.mp.setattr(
            irrigation_recommendation,
            "_field_weather_snapshot",
            functools.partial(
                weather_service_client.field_irrigation_weather_snapshot,
                forecast_loader=self._forecast,
            ),
        )
        self.platform = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://platform",
        )
        return self

    async def __aexit__(self, *exc):
        await self.platform.aclose()
        await self.app_pool.close()
        # Append-only evidence stays with its random tenant; the rest goes with the fields.
        await super().__aexit__(*exc)

    async def _forecast(self, _lat, _lon, *, days=7, **_kw):
        day = {
            "temp_max_c": 28.0,
            "temp_min_c": 12.0,
            "precipitation_mm": 0.0,
            "rh_mean_pct": 40.0,
            "wind_mean_10m_ms": 3.0,
            "solar_radiation_mj_m2": 22.0,
        }
        # canonical_water_state reads a forecast without a zone on the UTC calendar.
        first = dt.datetime.now(UTC).date()
        dates = [(first + dt.timedelta(days=k)).isoformat() for k in range(days)]
        return {"source": "open-meteo", "days": [{"date": d, **day} for d in dates]}

    def _soil(self, field_id):
        """soil-service's measured profile: one loam layer from a laboratory."""
        measured = {"origin": "measured", "confidence": 0.95}
        return {
            "profile_id": f"soil-{field_id}",
            "source_soil_profile_hash": "f" * 64,
            "generated_at": self.profile_stamps.get(field_id, self.generated_at.isoformat()),
            "executable": True,
            "layers": [
                {
                    "depth_from_cm": 0,
                    "depth_to_cm": 200,
                    "field_capacity": {"value": 0.27, **measured},
                    "wilting_point": {"value": 0.12, **measured},
                    "infiltration": {"value": 20, **measured},
                }
            ],
        }

    async def root_policy(self):
        await self.admin.execute(
            "INSERT INTO crop_root_policies (tenant_id, crop_id, initial_depth_m, maximum_depth_m,"
            " policy_version, evidence_ids, status, valid_from) VALUES ($1::uuid, 'maize', 0.3,"
            " 1.0, 'mej-1', '[\"root-survey-1\"]', 'validated', now() - interval '1 day')",
            self.tenant,
        )

    async def computed_field(self, balances, *, etc=4.0, taw=120, raw=60, efficiency=80):
        """A field whose last three ledger days are the worker's, with these stored balances."""
        field = await self.field(elevation=2300.0)
        await self.admin.execute(
            "UPDATE fields SET area_ha = $2, irrigation_efficiency_pct = $3 WHERE field_id = $1",
            field,
            AREA_HA,
            efficiency,
        )
        for days_ago, mm in zip((2, 1, 0), balances, strict=True):
            await self.ledger(
                field,
                self.last_day - dt.timedelta(days=days_ago),
                depletion_mm=mm,
                deficit_mm=max(0.0, mm - raw),
                decision="auto:bootstrap_assumed_field_capacity"
                if days_ago == 2
                else "auto:daily_balance",
                confidence=0.7,
                created_by="water-balance-auto",
                etc_mm=etc,
                irrigation_mm=0.0,
                rain_mm=0.0,
                rain_source="station_observed",
                taw_mm=taw,
                raw_mm=raw,
            )
        return field

    @property
    def last_day(self):
        return min(_today(), dt.datetime.now(UTC).date())

    async def state_depletion(self, field, mm) -> dict:
        """The grower measured the soil two days ago and enters its depletion for that day."""
        day = (self.last_day - dt.timedelta(days=2)).isoformat()
        path = f"/api/v1/fields/{field}/water-ledger"
        return await self.call("POST", path, {"ledger_date": day, "depletion_mm": mm})

    async def watered_field(self, *, stated=56, etc=4.0, **kw):
        """The worker opened the ledger at field capacity, the only start it can assume; the
        grower then stated the depletion found in the soil, and the platform carried it through
        the worker's two days since: ``stated``, plus one ``etc``, plus two."""
        field = await self.computed_field((etc, 2 * etc, 3 * etc), etc=etc, **kw)
        entry = await self.state_depletion(field, stated)
        assert len(entry["ledger_recomputed_dates"]) == 2, entry
        today = await self.row(field, self.last_day)
        assert float(today["depletion_mm"]) == pytest.approx(stated + 2 * etc)
        return field

    def declared(self, field, efficiency) -> dict:
        now = dt.datetime.now(UTC)
        return {
            "season_id": f"s-{field}",
            "system_id": "pivot-1",
            "irrigated_area_ha": 4,
            "application_efficiency": efficiency,
            "source_reference": "a synthetic survey",
            "observed_at": (now - 5 * MIN).isoformat(),
            "valid_from": (now - 4 * MIN).isoformat(),
            "valid_until": (now + 10 * MIN).isoformat(),
        }

    async def call(self, method, path, body=None, *, person="planner", expect=200):
        self.acting = self.people[person]
        response = await self.platform.request(method, path, json=body)
        assert response.status_code == expect, (path, response.status_code, response.text[:600])
        return response.json()

    async def advice(self, field, **body):
        path = f"/api/v1/fields/{field}/irrigation-recommendation"
        return await self.call("POST", path, body)

    async def approved(self, field, **body) -> dict:
        """Submitted advice, approved by another person: what a plan is then made from."""
        advice = await self.advice(field, submit_to_decision=True, **body)
        assert advice["approval_state"] == "pending_approval", advice["limitations"]
        decision = advice["decision_id"]
        queue = await self.call("GET", "/api/v1/decisions/review-queue", person="reviewer")
        item = next(i for i in queue["items"] if i["decision_id"] == decision)
        value = json.loads(item["decision_value"])
        review = await self.call(
            "POST",
            f"/api/v1/decisions/{decision}/review",
            {
                "action": "approve",
                "reason": "seen",
                "candidate_lineage_id": value["candidate_lineage_id"],
                "decision_value_digest": item["decision_value_digest"],
                "expected_state": "pending_approval",
                "idempotency_key": f"r-{decision}",
                "policy_version": "p1",
            },
            person="reviewer",
        )
        return {"advice": advice, "decision_id": decision, "value": value, **review}

    async def plan(self, approved, constraints, *, window=None, expect=200) -> dict:
        now = dt.datetime.now(UTC)
        start, end = window or ((now - 4 * MIN).isoformat(), (now + 7 * HOUR).isoformat())
        tag = uuid.uuid4().hex
        return await self.call(
            "POST",
            f"/api/v1/decisions/{approved['decision_id']}/execution-plan",
            {
                "review_id": approved["review_id"],
                "candidate_lineage_id": approved["candidate_lineage_id"],
                "operation_type": "manual_irrigation",
                "planned_start": start,
                "planned_end": end,
                "constraints": constraints,
                "idempotency_key": f"m-{tag}",
            },
            expect=expect,
        )

    def amount(self, field, depth_mm, volume_m3) -> dict:
        return {
            "field_id": field,
            "season_id": f"s-{field}",
            "system_id": "pivot-1",
            "target_depth_mm": depth_mm,
            "target_volume_m3": volume_m3,
            "water_truth_digest": "e" * 64,
        }

    async def run_by_hand(self, plan_id, m3) -> dict:
        """Create, start, stop, confirm by meter, verify by another person, book."""
        created = await self.call(
            "POST",
            MANUAL,
            {
                "execution_plan_id": plan_id,
                "mode": "manual_measured",
                "idempotency_key": f"me-{plan_id}",
            },
        )
        path, evidence = f"{MANUAL}/{created['execution_id']}", "a" * 64
        for state in ("approved", "started", "stopped"):
            await self.call("POST", f"{path}/transition", {"target_state": state})
        now = dt.datetime.now(UTC)
        confirmation = {
            "started_at": (now - 3 * MIN).isoformat(),
            "stopped_at": (now - MIN).isoformat(),
            "completion_ratio": 1,
            "meter_start_m3": 500,
            "meter_end_m3": 500 + m3,
            "evidence_digests": [evidence],
        }
        confirmed = await self.call("POST", f"{path}/confirm", {"confirmation": confirmation})
        verification = {
            "as_applied_digest": confirmed["as_applied_digest"],
            "reviewer_id": self.people["reviewer"].user_id,
            "reviewed_at": dt.datetime.now(UTC).isoformat(),
            "evidence_digests": [evidence],
            "volume_verified": True,
            "timing_verified": True,
            "field_verified": True,
        }
        await self.call("POST", f"{path}/verify", {"verification": verification}, person="reviewer")
        return await self.call("POST", f"{path}/reconcile", {}, person="reviewer")


# ── measured soil evidence and the daily ledger ─────────────────────────────────────────────
async def test_a_measured_soil_profile_does_not_stop_the_daily_ledger(monkeypatch):
    async with _Farm(monkeypatch) as farm:
        fields = [await farm.field(elevation=2300.0) for _ in range(5)]
        first, second, year_one, aden, bare = fields
        # A stamp nobody can read is one field's flaw: named on its profile, and no field skipped.
        # Year 1 in Aden parses, but its UTC instant is before the calendar begins.
        farm.profile_stamps[second] = "last spring"
        farm.profile_stamps[year_one] = "0001-01-01T00:00:00+03:00"
        farm.profile_stamps[aden] = "2026-12-01T09:30:00+03:00"
        farm.profile_stamps[bare] = "2026-12-01T09:30:00"  # no offset: read as UTC
        await farm.root_policy()
        await farm.workers.run_water_ledger_once(farm.pool)
        for field in fields:
            row = await farm.row(field, _today())
            assert row is not None, "the measured profile stopped the field's daily ledger"
            assert "root_zone_texture_fallback" not in row["decision"]
        profiles = {
            r["field_id"]: r
            for r in await farm.admin.fetch(
                "SELECT field_id, effective_at, now() - effective_at AS age, quality_status,"
                " payload FROM canonical_root_zone_profiles WHERE tenant_id = $1::uuid",
                farm.tenant,
            )
        }
        assert profiles[first]["effective_at"] == farm.generated_at
        assert json.loads(profiles[first]["payload"])["effective_at"] == (
            farm.generated_at.isoformat()
        )
        evidence = json.loads(profiles[first]["payload"])["evidence"]
        assert evidence["root_policy_evidence_ids"] == ["root-survey-1"]
        assert profiles[aden]["effective_at"] == dt.datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
        assert profiles[bare]["effective_at"] == dt.datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
        # Not the unreadable text and not an invented age: stored as of its evaluation, degraded.
        for field in (second, year_one):
            assert profiles[field]["age"] < dt.timedelta(minutes=5)
            assert profiles[field]["quality_status"] == "degraded"
            assert "soil hydraulic profile timestamp invalid" in profiles[field]["payload"]


async def test_a_stamp_without_an_offset_does_not_follow_the_servers_zone(monkeypatch):
    from api.canonical_root_zone_profile import _stored_instant

    monkeypatch.setenv("TZ", "Asia/Aden")
    time.tzset()
    try:
        stored = _stored_instant("2026-12-01T09:30:00", fallback="2026-12-02T00:00:00+00:00")
    finally:
        monkeypatch.undo()
        time.tzset()
    assert stored == dt.datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


async def test_a_replay_snapshot_stores_its_cursor_time(monkeypatch):
    """The same text-for-timestamptz mistake in the event replay's snapshot writer."""
    async with _Farm(monkeypatch) as farm:
        from api.event_replay import EventReplay, ReconstructedState, SnapshotCursor

        async with farm.admin.transaction():
            await farm.admin.execute(
                "SELECT set_config('app.current_tenant', $1, true)", farm.tenant
            )
            bus = SimpleNamespace(_acquire=lambda: contextlib.nullcontext(farm.admin))
            seen = "2026-12-20T06:00:00+03:00"
            zulu = "2026-12-20T03:00:00Z"
            for occurred_at in (seen, zulu, None):
                state = ReconstructedState(entity_id=f"f-{occurred_at}", entity_type="field")
                await EventReplay(bus).save_snapshot(
                    farm.tenant, state, SnapshotCursor(None, occurred_at, None, 1)
                )
            stored = await farm.admin.fetch(
                "DELETE FROM field_state_snapshots WHERE tenant_id = $1::uuid"
                " RETURNING entity_id, last_occurred_at",
                farm.tenant,
            )
        assert {r["entity_id"]: r["last_occurred_at"] for r in stored} == {
            f"f-{seen}": dt.datetime(2026, 12, 20, 3, tzinfo=UTC),
            f"f-{zulu}": dt.datetime(2026, 12, 20, 3, tzinfo=UTC),
            "f-None": None,
        }


# ── a balance that stands on nothing, and the entry that settles it ─────────────────────────
async def test_a_stated_depletion_releases_a_balance_its_own_figures_do_not_give(monkeypatch):
    """A ledger opened at field capacity with 4 mm of crop water use cannot stand at 56 mm. Its
    56, 60 and 64 mm are no basis for a refill until a person says what the soil holds; then the
    same figures are, because a measurement carries them."""
    async with _Farm(monkeypatch) as farm:
        field = await farm.computed_field((56, 60, 64))
        await farm.root_policy()
        held = await farm.advice(field)
        assert held["recommendation"] is None and held["status"] == "insufficient_data"
        assert held["inputs"]["applied_water_status"] == "volume_untracked"
        assert held["inputs"]["depletion_mm"] is None
        assert held["inputs"]["depletion_upper_bound_mm"] == 64
        path = f"/api/v1/fields/{field}/irrigation-recommendation"
        manual = {"submit_to_decision": True, "manual_execution": farm.declared(field, 0.8)}
        refused = await farm.call("POST", path, manual, expect=409)
        assert refused["detail"] == "manual_water_changed_or_applied_unknown"

        await farm.state_depletion(field, 56)
        released = await farm.advice(field)
        assert released["inputs"]["applied_water_status"] == "recorded"
        assert released["inputs"]["depletion_mm"] == 64
        assert released["recommendation"]["target_refill_mm"] == pytest.approx(51.2)


# ── the declared manual system ──────────────────────────────────────────────────────────────
async def test_a_declared_system_turns_the_net_refill_into_the_gross_volume(
    monkeypatch, decision_service
):
    async with _Farm(monkeypatch, decision_service) as farm:
        field = await farm.watered_field()
        await farm.root_policy()
        approved = await farm.approved(field, manual_execution=farm.declared(field, 0.8))
        application = approved["value"]["recommendation"]["application"]
        assert application == {
            "application_efficiency": 0.8,
            "source": "manual_execution",
            "gross_refill_mm": 64.0,
        }
        source = approved["value"]["manual_execution_source"]
        # 64 mm depleted, 51.2 net, 64 gross, over 4 ha.
        assert source["net_depth_mm"] == pytest.approx(51.2)
        assert source["target_depth_mm"] == pytest.approx(64)
        assert source["target_volume_m3"] == pytest.approx(2560)
        ledger = source["water_truth"]["canonical"]["evidence"]["ledger"]
        assert ledger["ledger_date"] == source["water_truth"]["canonical"]["ledger_date"]
        # The owner recomputes the evidence digests from the JSON it stored, and accepts them.
        window = (source["valid_from"], source["valid_until"])
        plan = await farm.plan(approved, source, window=window)
        assert plan["state"] == "planned"
        # The declaration names its author, whose account is a number and not a uuid.
        from api.farm_scope import person_uuid

        author = await farm.admin.fetchval(
            "SELECT created_by::text FROM irrigation_system_specifications WHERE field_id = $1",
            field,
        )
        assert author == person_uuid(farm.tenant, farm.people["planner"].user_id)
        assert author != person_uuid(farm.tenant, farm.people["reviewer"].user_id)
        # One efficiency from the plan to the ledger: 64 mm pumped, 51.2 mm booked.
        booked = await farm.run_by_hand(plan["execution_plan_id"], 2560)
        assert booked["applied_depth_mm"] == pytest.approx(64)
        assert booked["infiltrated_depth_mm"] == pytest.approx(51.2)


@pytest.mark.parametrize(
    "declared,recorded,reason,told",
    [
        # 51.2 mm net: 85.33 mm pumped and 68.27 mm booked, or 34.13 mm booked.
        (0.6, 80, "manual_efficiency_differs_from_field_record", "80.00%"),
        (0.9, 60, "manual_efficiency_differs_from_field_record", "60.00%"),
        # One hundredth of a point: the record would have kept it.
        (0.7999, 80, "manual_efficiency_differs_from_field_record", "79.99%"),
        # "0.8" typed as a percentage.
        (0.8, 0.8, "manual_efficiency_differs_from_field_record", "0.80%"),
        (0.8, None, "manual_field_efficiency_missing", "could not be booked"),
        (0.01, 1, "manual_application_efficiency_implausible", "1.00%"),
    ],
)
async def test_a_second_efficiency_is_refused_before_there_is_a_decision(
    monkeypatch, declared, recorded, reason, told
):
    async with _Farm(monkeypatch) as farm:
        submitted = []

        async def record(payload, _tenant):
            submitted.append(payload)
            return {}

        from api.routers import irrigation_recommendation

        monkeypatch.setattr(irrigation_recommendation, "_submit_candidate_to_decision", record)
        field = await farm.watered_field(efficiency=recorded)
        await farm.root_policy()
        path = f"/api/v1/fields/{field}/irrigation-recommendation"
        body = {"submit_to_decision": True, "manual_execution": farm.declared(field, declared)}
        refused = await farm.call("POST", path, body, expect=409)
        assert refused["detail"].startswith(reason) and told in refused["detail"]
        assert submitted == []
        assert not await farm.admin.fetchval(
            "SELECT count(*) FROM irrigation_system_specifications WHERE field_id = $1", field
        )


async def test_a_declared_efficiency_may_differ_by_the_records_rounding(monkeypatch):
    """66.67 % on record is two thirds: the record keeps two decimals of a percentage."""
    async with _Farm(monkeypatch) as farm:
        field = await farm.watered_field(efficiency=66.67)
        await farm.root_policy()
        advice = await farm.advice(
            field, submit_to_decision=True, manual_execution=farm.declared(field, 2 / 3)
        )
        assert advice["recommendation"]["application"]["application_efficiency"] == 2 / 3
        assert advice["recommendation"]["application"]["gross_refill_mm"] == pytest.approx(76.8)


# ── a manual plan without a declared system ─────────────────────────────────────────────────
async def test_a_manual_plan_states_the_depth_to_pump_and_books_what_the_soil_kept(
    monkeypatch, decision_service
):
    async with _Farm(monkeypatch, decision_service) as farm:
        field = await farm.watered_field(stated=1, etc=0.5, taw=4, raw=2)
        approved = await farm.approved(field)
        recommendation = approved["value"]["recommendation"]
        assert recommendation["target_refill_mm"] == pytest.approx(NET_MM)
        # The approver and the planner both read the depth to pump, with its efficiency.
        for shown in (recommendation, approved["advice"]["recommendation"]):
            assert shown["application"]["application_efficiency"] == pytest.approx(0.8)
            assert shown["application"]["gross_refill_mm"] == pytest.approx(GROSS_MM)
            assert "1.6 مم" in shown["rationale_ar"] and "2 مم" in shown["rationale_ar"]
            assert "80٪" in shown["rationale_ar"]

        for volume in (NET_MM * AREA_HA * 10, GROSS_M3):
            refused = await farm.plan(approved, farm.amount(field, NET_MM, volume), expect=409)
            assert "plan_depth_is_net_not_gross" in json.dumps(refused)
        plan = await farm.plan(approved, farm.amount(field, GROSS_MM, GROSS_M3))
        booked = await farm.run_by_hand(plan["execution_plan_id"], METERED_M3)
        assert booked["applied_depth_mm"] == pytest.approx(1100 / 560, abs=1e-3)
        assert booked["infiltrated_depth_mm"] == pytest.approx(STORED_MM, abs=1e-3)


@pytest.mark.parametrize(
    "recorded,problem",
    [
        (None, "application_efficiency_unknown"),
        (1, "application_efficiency_implausible"),  # 1.6 mm net would plan 160 mm
        (0.8, "application_efficiency_implausible"),  # a fraction typed as a percentage
    ],
)
async def test_without_a_usable_efficiency_the_plan_is_refused_by_name(
    monkeypatch, decision_service, recorded, problem
):
    async with _Farm(monkeypatch, decision_service) as farm:
        field = await farm.watered_field(stated=1, etc=0.5, taw=4, raw=2, efficiency=recorded)
        approved = await farm.approved(field)
        application = approved["value"]["recommendation"]["application"]
        assert application["gross_refill_mm"] is None
        assert application["application_efficiency"] == (
            None if recorded is None else pytest.approx(recorded / 100)
        )
        assert [n for n in approved["advice"]["limitations"] if n.startswith(problem)]
        depths = [NET_MM, GROSS_MM] + ([NET_MM / recorded * 100] if recorded else [])
        for depth in depths:
            refused = await farm.plan(approved, farm.amount(field, depth, GROSS_M3), expect=409)
            assert f"decision_{problem}" in json.dumps(refused)


# ── the water source of the advice ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("failure", [KeyError("status"), RuntimeError("unexpected")])
async def test_a_failed_source_check_is_a_warning_not_a_lost_advice(monkeypatch, caplog, failure):
    async with _Farm(monkeypatch) as farm:
        from api import irrigation_runtime_orchestrator as runtime

        field = await farm.watered_field()
        clean = await farm.advice(field)

        async def broken(*_a, **_k):
            raise failure

        monkeypatch.setattr(runtime, "resolve_active_bindings", broken)
        advice = await farm.advice(field)
        assert [n.split(" ")[0] for n in advice["limitations"] if n.startswith("water_")] == [
            "water_source_binding_unresolved"
        ]
        assert advice["recommendation"] == clean["recommendation"]
        assert f"Water source check failed for field {field}" in caplog.text


async def test_the_advice_names_a_source_that_would_refuse_the_opening(monkeypatch):
    async with _Farm(monkeypatch) as farm:
        from api.canonical_well_capability import water_quality_lock_key

        field = await farm.watered_field()
        clean = await farm.advice(field)
        assert not [n for n in clean["limitations"] if n.startswith("water_")]
        project, source = uuid.uuid4(), uuid.uuid4()
        await farm.admin.execute(
            "INSERT INTO irrigation_projects (id, tenant_id, name) VALUES ($1, $2::uuid, 'mej')",
            project,
            farm.tenant,
        )
        await farm.admin.execute(
            "INSERT INTO irrigation_water_sources (id, tenant_id, project_id, source_type, name,"
            " maximum_allowed_ec_ds_m) VALUES ($1, $2::uuid, $3, 'canal', 'mej', 3)",
            source,
            farm.tenant,
            project,
        )
        await farm.admin.execute(
            "INSERT INTO field_irrigation_source_assignments (tenant_id, field_id,"
            " water_source_id, valid_from) VALUES ($1::uuid, $2, $3, now() - interval '9 days')",
            farm.tenant,
            field,
            source,
        )

        async def named():
            advice = await farm.advice(field)
            # The warning changes no number, and it says so.
            assert advice["recommendation"] == clean["recommendation"]
            assert advice["confidence"] == clean["confidence"]
            return [n.split(" ")[0] for n in advice["limitations"] if n.startswith("water_")]

        assert await named() == ["water_quality_sample_required"]
        await farm.admin.execute(
            "INSERT INTO irrigation_water_quality_samples (tenant_id, water_source_id, sampled_at,"
            " quality, ec_ds_m) VALUES ($1::uuid, $2, now() - interval '3 hours', 'certified',"
            " 4.2)",
            farm.tenant,
            source,
        )
        # Advice never waits for a sample being written: a writer holds this source's lock.
        async with farm.admin.transaction():
            await farm.admin.execute(
                "SELECT pg_advisory_xact_lock($1)", water_quality_lock_key(farm.tenant, str(source))
            )
            assert await asyncio.wait_for(named(), 20) == ["water_salinity_gate_blocked"]
