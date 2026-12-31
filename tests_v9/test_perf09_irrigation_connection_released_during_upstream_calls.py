"""PERF-09: the hourly irrigation recommendation holds no pooled connection across HTTP.

The route used to open ``tenant_connection`` and await the orchestrator inside it. The
orchestrator awaits four upstream products (soil hydraulic profile, daily forecast, ET0 series,
hourly ETc), so one slow provider kept a connection and an open transaction for its whole
latency. The route now passes a ``TenantConnectionLease``; every upstream call runs with the
connection returned, and the domain rows are read again before the schedule is returned.

The pool below has exactly one connection. "Released" is therefore observable: a second
borrower can only get the connection while the request is waiting on its upstream call.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api import canonical_root_zone_profile as root_zone
from api import canonical_water_state as water
from api import irrigation_runtime_orchestrator as orchestrator
from api.canonical_energy_microgrid_capability import STANDARD_PRODUCT_VERSION
from api.canonical_hydraulic_capability import PRODUCT_VERSION as HYDRAULIC_VERSION
from api.canonical_irrigation_capability_graph import PRODUCT_VERSION as GRAPH_VERSION
from api.connection_lease import TenantConnectionLease, released
from freezegun import freeze_time

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

D = hashlib.sha256(b"x").hexdigest()
UPSTREAMS = ("forecast", "et0", "hourly_etc")


class Domain:
    """The rows the recommendation is computed from; tests change them mid-request."""

    def __init__(self):
        self.season_id = "s1"
        self.depletion_mm = 80.0
        self.ledger_notes = "auto:irrigation_unobserved"
        self.taw_mm: float | None = 100.0
        self.elevation_m = 400.0
        # The coordinates the water state records (see the _field_weather_context stub).
        self.lat = 15.0
        self.lon = 44.0
        self.area_ha = 50.0
        self.capability_digest = D
        self.executability_digest = D
        self.schedules: list[tuple] = []
        self.farm_scope_enforced = False
        self.actor_role = "manager"
        self.farm_id = "farm-1"


class Conn:
    def __init__(self, domain: Domain):
        self.d = domain

    async def fetchval(self, sql, *args):
        if "app.enforce_farm_scope" in sql:
            assert args == ("f1",)
            assert "FROM fields f" in sql and "f.farm_id IS NOT NULL" in sql
            return (
                not self.d.farm_scope_enforced
                or self.d.actor_role == "owner"
                or self.d.farm_id is not None
            )
        if "field_irrigation_source_assignments" in sql:
            return False
        if "FROM seasons" in sql:
            return self.d.season_id
        if "elevation_m" in sql:
            return self.d.elevation_m
        if "FROM calibration_audit" in sql:
            return None
        if "area_ha" in sql:
            return self.d.area_ha
        if "irrigation_efficiency_pct" in sql:
            return 80.0
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        if "field_irrigation_source_assignments" in sql:
            return []
        if "FROM water_ledger" in sql:
            return []  # the ledger chain window: no unconfirmed forecast rain
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        if "elevation_m, area_ha" in sql:
            return {
                "elevation_m": self.d.elevation_m,
                "area_ha": self.d.area_ha,
                "lat": self.d.lat,
                "lon": self.d.lon,
            }
        if "FROM seasons" in sql:
            return {
                "season_id": self.d.season_id,
                "sowing_date": datetime.now(UTC).date() - timedelta(days=60),
                "crops": ["wheat"],
                "cultivar": "",
            }
        if "FROM water_ledger" in sql:
            return {
                "ledger_date": datetime.now(UTC).date(),
                "depletion_mm": self.d.depletion_mm,
                "confidence": 0.95,
                "et0_mm": 5.0,
                "kc": 1.0,
                "etc_mm": 5.0,
                "rain_mm": 0.0,
                "taw_mm": self.d.taw_mm,
                "raw_mm": 55.0,
                "decision": self.d.ledger_notes,
            }
        if "canonical_irrigation_capability_graphs" in sql:
            now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
            return {
                "payload": {
                    "product_version": GRAPH_VERSION,
                    "status": "verified",
                    "operational_eligible": True,
                    "evidence": {
                        "energy_capability_digest": D,
                        "energy_product_version": STANDARD_PRODUCT_VERSION,
                        "battery_energy_evidence": {
                            "battery_horizon_ac_budget_kwh": 0,
                            "battery_digest": None,
                            "battery_observation": None,
                            "battery_observation_digest": None,
                        },
                        "hydraulic_capability_digest": D,
                        "hydraulic_product_version": HYDRAULIC_VERSION,
                    },
                    "maximum_flow_lps": 40.0,
                    "maximum_daily_depth_mm": 20.0,
                    "maximum_safe_depth_mm_event": 10.0,
                    "specific_energy_kwh_m3": 0.3,
                    "pump_starting_kva": 30.0,
                    "required_energy_load_ids": ["pump"],
                    "hourly_operating_windows": [
                        {
                            "hour": (now + timedelta(hours=i)).isoformat(),
                            "maximum_available_power_kw": 80.0,
                            "maximum_starting_kva": 100.0,
                            "energy_cost_per_kwh": 0.1,
                            "renewable_fraction": 0.8,
                            "permitted_load_ids": ["pump"],
                        }
                        for i in range(24)
                    ],
                },
                "well_id": None,
                "capability_digest": self.d.capability_digest,
                "status": "verified",
                "operational_eligible": True,
            }
        if "irrigation_executability_gates" in sql:
            return {
                "snapshot": {},
                "execution_allowed": True,
                "valid_until": datetime.now(UTC) + timedelta(days=1),
                "blocking_reasons": [],
                "executability_digest": self.d.executability_digest,
                "commissioning_certification_digest": D,
            }
        if "INSERT INTO hourly_irrigation_mpc_schedules" in sql:
            self.d.schedules.append(args)
            return {"schedule_id": "00000000-0000-0000-0000-000000000001"}
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        return "INSERT 0 1"


class OneConnectionPool:
    def __init__(self, domain: Domain):
        self.domain = domain
        self._slot = asyncio.Semaphore(1)
        self.held = 0
        self.opened = 0

    @asynccontextmanager
    async def scope(self):
        await self._slot.acquire()
        self.held += 1
        self.opened += 1
        try:
            yield Conn(self.domain)
        finally:
            self.held -= 1
            self._slot.release()

    async def peer_can_borrow(self, timeout: float = 0.02) -> bool:
        try:
            await asyncio.wait_for(self._slot.acquire(), timeout)
        except TimeoutError:
            return False
        self._slot.release()
        return True


@pytest.fixture
def harness(monkeypatch):
    domain = Domain()
    pool = OneConnectionPool(domain)
    seen: dict[str, dict] = {}
    hooks: dict[str, object] = {}

    async def observe(name: str):
        seen[name] = {"held": pool.held, "peer_borrowed": await pool.peer_can_borrow()}
        hook = hooks.get(name)
        if hook is not None:
            hook()

    async def forecast(lat, lon, *, days):
        await observe("forecast")
        today = datetime.now(UTC).date()
        return {
            "timezone": "UTC",
            "source": "synthetic",
            "days": [
                {
                    "date": (today + timedelta(days=i)).isoformat(),
                    "temp_min_c": 15.0,
                    "temp_max_c": 28.0,
                    "precipitation_mm": 0.0,
                }
                for i in range(days)
            ],
        }

    async def et0(**kwargs):
        await observe("et0")
        n = len(kwargs["daily_dates"])
        return {"daily_et0_mm": [5.0] * n, "methods": ["fao56_pm"] * n}

    async def hourly(**kwargs):
        await observe("hourly_etc")
        start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        return {
            "status": "verified",
            "quality_status": "provider_native",
            "content_digest": D,
            "hours": [
                {
                    "hour": (start + timedelta(hours=i)).isoformat().replace("+00:00", "Z"),
                    "et0_mm": 0.25,
                    "kc": 1.0,
                    "etc_mm": 0.25,
                    "effective_rain_mm": 0.0,
                    "net_crop_demand_mm": 0.25,
                    "content_digest": D,
                }
                for i in range(24)
            ],
        }

    monkeypatch.setattr(
        water,
        "_field_weather_context",
        AsyncMock(return_value=(15.0, 44.0, "wheat", "mid_season", 60)),
    )
    monkeypatch.setattr(
        water,
        "resolve_canonical_root_zone_profile",
        AsyncMock(
            return_value=SimpleNamespace(
                taw_mm=120.0,
                raw_fraction=0.5,
                raw_mm=60.0,
                root_depth_m=1.0,
                operational_eligible=True,
                limitations=[],
                soil_hydraulic_profile_id="synthetic-soil",
                profile_digest=D,
                root_policy_version="synthetic-policy",
                quality_status="verified",
                evidence={},
            )
        ),
    )
    monkeypatch.setattr(water, "get_weather_forecast", forecast)
    monkeypatch.setattr(water, "get_et0_series", et0)
    monkeypatch.setattr(orchestrator, "get_hourly_etc_product", hourly)
    return SimpleNamespace(domain=domain, pool=pool, seen=seen, hooks=hooks)


async def _with_lease(h, *, persist=True):
    async with TenantConnectionLease(h.pool.scope) as conn:
        return await orchestrator.orchestrate_irrigation_recommendation(
            conn, tenant_id="t1", field_id="f1", horizon_hours=24, persist=persist
        )


async def _with_plain_connection(h):
    async with h.pool.scope() as conn:
        return await orchestrator.orchestrate_irrigation_recommendation(
            conn, tenant_id="t1", field_id="f1", horizon_hours=24
        )


async def test_no_connection_is_held_during_any_of_the_upstream_calls(harness):
    out = await _with_lease(harness)
    assert out["mode"] == "operational", out
    assert set(harness.seen) == set(UPSTREAMS)
    for name in UPSTREAMS:
        assert harness.seen[name] == {"held": 0, "peer_borrowed": True}, name
    assert harness.pool.held == 0
    # one segment before each upstream call, one after the last
    assert harness.pool.opened == len(UPSTREAMS) + 1


async def test_a_plain_connection_is_what_the_lease_changes(harness):
    """Control: the same path with a plain connection starves the second borrower."""
    out = await _with_plain_connection(harness)
    assert out["mode"] == "operational", out
    for name in UPSTREAMS:
        assert harness.seen[name] == {"held": 1, "peer_borrowed": False}, name


async def test_the_lease_does_not_change_the_recommendation(harness):
    # Ledger age participates in the digest. Compare the connections at the same instant.
    with freeze_time("2026-01-15 12:00:00", real_asyncio=True):
        leased = await _with_lease(harness)
        plain = await _with_plain_connection(harness)
    assert leased["schedule_digest"] == plain["schedule_digest"]
    assert leased["orchestration_digest"] == plain["orchestration_digest"]
    assert leased["source_digests"] == plain["source_digests"]
    for out in (leased, plain):
        assert out["execution_allowed"] is False
        assert out["recommendation_only"] is True
        assert out["persistence_status"] == "persisted"


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda d: setattr(d, "depletion_mm", 20.0), "water_ledger"),
        (
            lambda d: setattr(d, "ledger_notes", "auto:depletion_fraction_expert:v-1"),
            "water_ledger",
        ),
        (lambda d: setattr(d, "season_id", "s2"), "season"),
        (lambda d: setattr(d, "elevation_m", 900.0), "field_elevation"),
        (lambda d: setattr(d, "lat", 16.1), "field_location"),
        (lambda d: setattr(d, "area_ha", 12.0), "field_area"),
        (lambda d: setattr(d, "capability_digest", "e" * 64), "irrigation_capability"),
        (lambda d: setattr(d, "executability_digest", "f" * 64), "executability_gate"),
    ],
    ids=[
        "ledger",
        "expert-threshold",
        "season",
        "elevation",
        "location",
        "area",
        "capability",
        "gate",
    ],
)
async def test_a_domain_fact_that_changes_during_the_wait_is_refused_not_stored(
    harness, change, named
):
    harness.hooks["hourly_etc"] = lambda: change(harness.domain)
    out = await _with_lease(harness)
    assert out["status"] == "blocked"
    assert out["reason"] == "domain_state_changed_during_evaluation"
    assert named in out["missing"]
    assert harness.domain.schedules == []
    assert harness.pool.held == 0


@pytest.mark.parametrize("after", [{"raw_fraction": 0.3, "version": "v-1"}, None])
async def test_a_persons_balance_follows_the_activation_still_in_force(harness, monkeypatch, after):
    """The row carries no threshold, so nothing in it shows a revocation during the wait."""
    from api import canonical_water_state
    from api import irrigation_runtime_orchestrator as runtime

    harness.domain.taw_mm, harness.domain.ledger_notes = None, "قياس بالمجسّ"
    in_force = [{"raw_fraction": 0.3, "version": "v-1"}]

    async def activation(conn, **_):
        return in_force[0]

    monkeypatch.setattr(canonical_water_state, "active_raw_activation", activation)
    monkeypatch.setattr(runtime, "active_raw_activation", activation)
    harness.hooks["hourly_etc"] = lambda: in_force.__setitem__(0, after)
    out = await _with_lease(harness)
    if after:
        assert len(harness.domain.schedules) == 1
    else:
        assert out["missing"] == ["water_ledger"]
        assert harness.domain.schedules == []


async def test_an_unchanged_domain_is_stored_exactly_once(harness):
    await _with_lease(harness)
    assert len(harness.domain.schedules) == 1


@pytest.mark.parametrize(
    ("enforced", "role", "farm_id", "persist", "allowed"),
    [
        (True, "manager", None, True, False),
        (True, "manager", "farm-1", True, True),
        (True, "owner", None, True, True),
        (False, "manager", None, True, True),
        (True, "manager", None, False, True),
    ],
    ids=["farm-less-manager", "granted-manager", "owner", "flag-off", "preview"],
)
async def test_hourly_schedule_respects_farm_write_scope(
    harness, enforced, role, farm_id, persist, allowed
):
    harness.domain.farm_scope_enforced = enforced
    harness.domain.actor_role = role
    harness.domain.farm_id = farm_id
    out = await _with_lease(harness, persist=persist)
    if not allowed:
        assert out["status"] == "blocked"
        assert out["reason"] == "field_write_scope_denied"
        assert harness.domain.schedules == []
    elif persist:
        assert out["persistence_status"] == "persisted"
        assert len(harness.domain.schedules) == 1
    else:
        assert out["persistence_status"] == "not_requested"
        assert harness.domain.schedules == []
    assert out["execution_allowed"] is False
    assert harness.pool.held == 0


async def test_farm_detached_during_upstream_wait_is_not_written(harness):
    harness.domain.farm_scope_enforced = True
    harness.hooks["hourly_etc"] = lambda: setattr(harness.domain, "farm_id", None)
    out = await _with_lease(harness)
    assert out["status"] == "blocked"
    assert out["reason"] == "field_write_scope_denied"
    assert harness.domain.schedules == []
    assert harness.pool.held == 0


@pytest.mark.parametrize("failing", UPSTREAMS)
async def test_an_upstream_failure_propagates_and_leaves_no_connection_held(harness, failing):
    def boom():
        raise RuntimeError("upstream down")

    harness.hooks[failing] = boom
    with pytest.raises(RuntimeError, match="upstream down"):
        await _with_lease(harness)
    assert harness.pool.held == 0
    assert harness.domain.schedules == []
    assert await harness.pool.peer_can_borrow()


async def test_the_soil_profile_call_also_runs_without_a_connection():
    """The fourth upstream call: soil-service, inside root-zone resolution."""
    domain = Domain()
    pool = OneConnectionPool(domain)
    observed = {}

    class PolicyConn(Conn):
        async def fetchrow(self, sql, *args):
            if "crop_root_policies" in sql:
                return {
                    "policy_id": "p1",
                    "initial_depth_m": 0.2,
                    "maximum_depth_m": 1.0,
                    "effective_fraction": 0.8,
                    "policy_version": "v1",
                    "evidence_ids": [],
                    "variety": "",
                }
            return await super().fetchrow(sql, *args)

    @asynccontextmanager
    async def scope():
        async with pool.scope():
            yield PolicyConn(domain)

    async def soil_profile(**kwargs):
        observed["held"] = pool.held
        observed["peer_borrowed"] = await pool.peer_can_borrow()
        return None

    original = root_zone.get_soil_hydraulic_profile
    root_zone.get_soil_hydraulic_profile = soil_profile
    try:
        async with TenantConnectionLease(scope) as conn:
            out = await root_zone.resolve_canonical_root_zone_profile(
                conn,
                tenant_id="t1",
                field_id="f1",
                season_id="s1",
                crop="wheat",
                phenology_progress=0.5,
                raw_fraction=0.5,
            )
    finally:
        root_zone.get_soil_hydraulic_profile = original
    assert out == {"status": "blocked", "reason": "governed_soil_hydraulic_profile_missing"}
    assert observed == {"held": 0, "peer_borrowed": True}
    assert pool.held == 0


async def test_using_the_connection_while_it_is_released_is_an_error_not_a_silent_reopen():
    pool = OneConnectionPool(Domain())
    async with TenantConnectionLease(pool.scope) as conn:
        async with conn.released():
            with pytest.raises(RuntimeError, match="released"):
                conn.fetchval  # noqa: B018
        assert await conn.fetchval("SELECT area_ha FROM fields") == 50.0
    assert pool.held == 0


async def test_released_is_a_no_op_for_a_plain_connection():
    pool = OneConnectionPool(Domain())
    async with pool.scope() as conn:
        async with released(conn):
            assert pool.held == 1
        assert pool.opened == 1


async def test_the_route_hands_the_orchestrator_a_lease(monkeypatch):
    from api.routers import irrigation_mpc as route

    pool = OneConnectionPool(Domain())
    received = {}

    @asynccontextmanager
    async def tenant_connection(user):
        async with pool.scope() as conn:
            yield conn

    async def fake_orchestrator(conn, **kwargs):
        received["conn"] = conn
        return {"status": "blocked", "reason": "x"}

    monkeypatch.setattr(route, "tenant_connection", tenant_connection)
    monkeypatch.setattr(route, "_field_belongs_to_tenant", AsyncMock(return_value=True))
    monkeypatch.setattr(route, "orchestrate_irrigation_recommendation", fake_orchestrator)
    out = await route.irrigation_mpc_hourly_recommendation(
        "f1",
        route.HourlyRecommendationRequest(),
        SimpleNamespace(tenant_id="t1"),
    )
    assert isinstance(received["conn"], TenantConnectionLease)
    assert out["execution_allowed"] is False and out["recommendation_only"] is True
    assert pool.held == 0


async def test_composing_the_canonical_field_state_holds_no_connection_across_its_owners(
    monkeypatch,
):
    """soil-service, raster-service and weather-service answer with the connection returned."""
    import api.canonical_soil_state as soil
    import api.canonical_spectral_state as spectral
    import api.weather_service_client as weather_client
    from api.routers import internal_service

    domain = Domain()
    pool = OneConnectionPool(domain)
    seen: dict[str, tuple[int, bool]] = {}

    class FieldConn(Conn):
        async def fetchrow(self, sql, *args):
            if "SELECT lat, lon FROM fields" in sql:
                return {"lat": 15.3, "lon": 44.2}
            return await super().fetchrow(sql, *args)

    @asynccontextmanager
    async def scope():
        async with pool.scope():
            yield FieldConn(domain)

    def owner(name):
        async def call(*args, **kwargs):
            seen[name] = (pool.held, await pool.peer_can_borrow())
            return None

        return call

    async def water_state(conn, **kwargs):
        return {"schema_version": ""}

    monkeypatch.setattr(water, "resolve_canonical_water_state", water_state)
    monkeypatch.setattr(soil, "resolve_canonical_soil_state", owner("soil"))
    monkeypatch.setattr(spectral, "resolve_canonical_spectral_state", owner("spectral"))
    monkeypatch.setattr(weather_client, "get_canonical_field_weather", owner("weather"))
    async with TenantConnectionLease(scope) as conn:
        state = await internal_service._compose_canonical(conn, tenant_id="t1", field_id="f1")
        assert conn.releases == 2  # soil+spectral together, then weather
    assert seen == {"soil": (0, True), "spectral": (0, True), "weather": (0, True)}
    assert state["operational_eligible"] is False and pool.held == 0

    # The same composition on a plain connection keeps it for the whole call (the old shape).
    seen.clear()
    async with scope() as plain:
        await internal_service._compose_canonical(plain, tenant_id="t1", field_id="f1")
    assert seen == {"soil": (1, False), "spectral": (1, False), "weather": (1, False)}
