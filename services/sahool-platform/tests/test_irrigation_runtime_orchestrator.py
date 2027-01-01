from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api import irrigation_runtime_orchestrator as mod
from api.canonical_energy_microgrid_capability import PRODUCT_VERSION as ENERGY_VERSION
from api.canonical_hydraulic_capability import PRODUCT_VERSION as HYDRAULIC_VERSION
from api.canonical_irrigation_capability_graph import PRODUCT_VERSION as GRAPH_VERSION
from httpx import ASGITransport, AsyncClient

D = hashlib.sha256(b"x").hexdigest()


class FakeConn:
    def __init__(self, *, jsonb_text=False):
        self.executed = []
        self.jsonb_text = jsonb_text

    def jsonb(self, value):
        return json.dumps(value) if self.jsonb_text else value

    async def fetchrow(self, sql, *args):
        if "canonical_irrigation_capability_graphs" in sql:
            now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
            return {
                "payload": self.jsonb(
                    {
                        "product_version": GRAPH_VERSION,
                        "status": "verified",
                        "operational_eligible": True,
                        "evidence": {
                            "energy_capability_digest": D,
                            "energy_product_version": ENERGY_VERSION,
                            "battery_energy_evidence": {"battery_horizon_ac_budget_kwh": 0},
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
                    }
                ),
                "well_id": None,
                "capability_digest": D,
                "status": "verified",
                "operational_eligible": True,
            }
        if "irrigation_executability_gates" in sql:
            return {
                "snapshot": self.jsonb({}),
                "execution_allowed": True,
                "valid_until": datetime.now(UTC) + timedelta(days=1),
                "blocking_reasons": self.jsonb([]),
                "executability_digest": D,
                "commissioning_certification_digest": D,
            }
        if "INSERT INTO hourly_irrigation_mpc_schedules" in sql:
            return {"schedule_id": "00000000-0000-0000-0000-000000000001"}
        return None

    async def fetch(self, sql, *args):
        if "field_irrigation_source_assignments" in sql:
            return []
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if "field_irrigation_source_assignments" in sql:
            return False
        if "FROM seasons" in sql:
            return "s1"
        return 50.0

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "INSERT 0 1"


@pytest.fixture
def server_weather(monkeypatch):
    now = datetime.now(UTC).date().isoformat()

    async def fake_water(*args, **kwargs):
        return {
            "tenant_id": "t1",
            "field_id": "f1",
            "season_id": "s1",
            "depletion_mm": 80.0,
            "taw_mm": 120.0,
            "raw_mm": 60.0,
            "operational_eligible": True,
            "water_state_digest": D,
            "weather_snapshot_digest": D,
            "soil_profile_digest": D,
            "season_state_digest": D,
            "evidence": {"location": {"lat": 15.0, "lon": 44.0}},
            "forecast": [{"date": now, "et0_mm": 6.0, "kc": 1.0, "rain_mm": 0.0}],
        }

    async def fake_hourly(**kwargs):
        start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        hours = []
        for i in range(24):
            hour = (start + timedelta(hours=i)).isoformat().replace("+00:00", "Z")
            hours.append(
                {
                    "hour": hour,
                    "et0_mm": 0.25,
                    "kc": 1.0,
                    "etc_mm": 0.25,
                    "effective_rain_mm": 0.0,
                    "net_crop_demand_mm": 0.25,
                    "content_digest": D,
                }
            )
        return {
            "status": "verified",
            "quality_status": "provider_native",
            "content_digest": D,
            "hours": hours,
        }

    monkeypatch.setattr(mod, "resolve_canonical_water_state", fake_water)
    monkeypatch.setattr(mod, "get_hourly_etc_product", fake_hourly)


@pytest.mark.asyncio
@pytest.mark.parametrize("jsonb_text", [False, True], ids=["codec", "asyncpg-default"])
async def test_server_owned_orchestrator_builds_and_persists(server_weather, jsonb_text):
    out = await mod.orchestrate_irrigation_recommendation(
        FakeConn(jsonb_text=jsonb_text),
        tenant_id="t1",
        field_id="f1",
        horizon_hours=24,
        expected_season_id="s1",
    )
    assert out["mode"] == "operational"
    assert out["facts_source"] == "server_owned_canonical_truth"
    assert out["execution_allowed"] is False
    assert out["persistence_status"] == "persisted"
    assert len(out["orchestration_digest"]) == 64


@pytest.mark.parametrize(
    "column,bad",
    [
        ("payload", "[]"),
        ("payload", "null"),
        ("payload", "{"),
        ("payload", '{"irrigation_capability_digest": "stale"}'),
        ("payload", '{"capability_digest": null}'),
        ("payload", '{"status": "blocked"}'),
        ("payload", '{"operational_eligible": false}'),
        ("payload", '{"operational_eligible": 1}'),
        ("snapshot", "[]"),
        ("snapshot", "null"),
        ("snapshot", "{"),
        ("blocking_reasons", '"EXPIRED"'),
        ("blocking_reasons", "{}"),
        ("blocking_reasons", "[1]"),
        ("blocking_reasons", "{"),
    ],
)
def test_invalid_persisted_jsonb_blocks_at_http_boundary(monkeypatch, column, bad):
    from api.routers import irrigation_mpc as route
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    class InvalidConn(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            if row is not None and column in row:
                row[column] = bad
            return row

    conn = InvalidConn(jsonb_text=True)

    @asynccontextmanager
    async def tenant_connection(user):
        yield conn

    monkeypatch.setattr(route, "tenant_connection", tenant_connection)
    monkeypatch.setattr(route, "_field_belongs_to_tenant", AsyncMock(return_value=True))
    monkeypatch.setattr(
        mod,
        "resolve_canonical_water_state",
        AsyncMock(return_value={"season_id": "s1"}),
    )
    hourly = AsyncMock(side_effect=AssertionError("invalid evidence must stop before weather"))
    monkeypatch.setattr(mod, "get_hourly_etc_product", hourly)
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[route.get_current_user] = lambda: type(
        "User", (), {"tenant_id": "t1"}
    )()
    response = TestClient(app, raise_server_exceptions=False).post(
        "/api/v1/fields/f1/irrigation/mpc/hourly-recommendation",
        json={"persist": False},
    )
    assert response.status_code == 200
    out = response.json()
    assert out["status"] == "blocked"
    # حجبٌ واحد يُسمّي **العمود** لا المصدر وحدَه: من يقرأ الحمولة يعرف أيّ عمودٍ يُصلح.
    assert out["reason"] == "canonical_runtime_row_malformed"
    assert out["missing"] == [
        {
            "payload": "canonical_irrigation_capability_graphs.payload",
            "snapshot": "irrigation_executability_gates.snapshot",
            "blocking_reasons": "irrigation_executability_gates.blocking_reasons",
        }[column]
    ]
    assert out["execution_allowed"] is False
    hourly.assert_not_awaited()
    assert conn.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("jsonb_text", [False, True])
@pytest.mark.parametrize(
    "extra,blocked",
    [
        ({}, False),
        ({"capability_digest": D}, False),
        ({"irrigation_capability_digest": D}, False),
        ({"capability_digest": D, "irrigation_capability_digest": D}, False),
        ({"capability_digest": "0" * 64}, True),
        ({"irrigation_capability_digest": "0" * 64}, True),
        ({"capability_digest": D, "irrigation_capability_digest": "0" * 64}, True),
        ({"capability_digest": None}, True),
        ({"irrigation_capability_digest": False}, True),
    ],
)
async def test_capability_digest_matches_persisted_owner(jsonb_text, extra, blocked):
    class GraphConn(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            payload = json.loads(row["payload"]) if jsonb_text else row["payload"]
            row["payload"] = self.jsonb({**payload, **extra})
            return row

    conn = GraphConn(jsonb_text=jsonb_text)
    if blocked:
        with pytest.raises(mod._MalformedCanonicalRow) as exc:
            await mod._latest_capability_graph(conn, field_id="f1", season_id="s1")
        assert exc.value.column == "canonical_irrigation_capability_graphs.payload"
    else:
        graph = await mod._latest_capability_graph(conn, field_id="f1", season_id="s1")
        assert graph["capability_digest"] == graph["irrigation_capability_digest"] == D


@pytest.mark.asyncio
@pytest.mark.parametrize("jsonb_text", [False, True])
@pytest.mark.parametrize(
    "status,eligible,extra,blocked",
    [
        ("verified", True, {}, False),
        ("verified", True, {"status": "verified", "operational_eligible": True}, False),
        ("blocked", False, {"status": "blocked", "operational_eligible": False}, False),
        ("degraded", False, {}, False),
        ("blocked", False, {"status": "verified", "operational_eligible": True}, True),
        ("verified", False, {"operational_eligible": True}, True),
        ("verified", True, {"operational_eligible": 1}, True),
        ("blocked", False, {"operational_eligible": 0}, True),
        ("verified", True, {"status": "available"}, True),
        ("verified", True, {"operational_eligible": None}, True),
        ("verified", True, {"status": None}, True),
    ],
)
async def test_capability_eligibility_matches_persisted_owner(
    jsonb_text, status, eligible, extra, blocked
):
    class GraphConn(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            row.update(status=status, operational_eligible=eligible, payload=self.jsonb(extra))
            return row

    conn = GraphConn(jsonb_text=jsonb_text)
    if blocked:
        with pytest.raises(mod._MalformedCanonicalRow) as exc:
            await mod._latest_capability_graph(conn, field_id="f1", season_id="s1")
        assert exc.value.column == "canonical_irrigation_capability_graphs.payload"
    else:
        graph = await mod._latest_capability_graph(conn, field_id="f1", season_id="s1")
        assert graph["status"] == status
        assert graph["operational_eligible"] is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,eligible", [("blocked", False), ("degraded", False), ("verified", False)]
)
async def test_nonoperational_owner_graph_stops_before_gate_or_weather(
    monkeypatch, status, eligible
):
    class GraphConn(FakeConn):
        async def fetchrow(self, sql, *args):
            if "irrigation_executability_gates" in sql:
                raise AssertionError("an ineligible graph must not select a commissioning gate")
            row = await super().fetchrow(sql, *args)
            if "canonical_irrigation_capability_graphs" in sql:
                row.update(
                    status=status,
                    operational_eligible=eligible,
                    payload={"status": status, "operational_eligible": eligible},
                )
            return row

    conn = GraphConn()
    daily = AsyncMock(side_effect=AssertionError("ineligible graph must stop before water state"))
    monkeypatch.setattr(mod, "resolve_canonical_water_state", daily)
    hourly = AsyncMock(side_effect=AssertionError("ineligible graph must stop before weather"))
    monkeypatch.setattr(mod, "get_hourly_etc_product", hourly)
    out = await mod.orchestrate_irrigation_recommendation(conn, tenant_id="t1", field_id="f1")
    assert out["status"] == "blocked"
    assert out["reason"] == "canonical_irrigation_capability_graph_not_operational"
    assert out["execution_allowed"] is False
    daily.assert_not_awaited()
    hourly.assert_not_awaited()
    assert conn.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["season", "irrigation_capability_graph"])
async def test_scope_change_while_resolving_daily_weather_stops_hourly_weather(
    monkeypatch, changed
):
    class Connection(FakeConn):
        scope_changed = False

        async def fetchval(self, sql, *args):
            if "FROM seasons" in sql and self.scope_changed and changed == "season":
                return "s2"
            return await super().fetchval(sql, *args)

        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            if (
                "canonical_irrigation_capability_graphs" in sql
                and self.scope_changed
                and changed == "irrigation_capability_graph"
            ):
                row["capability_digest"] = "f" * 64
            return row

    conn = Connection()

    async def water_state(db, **kwargs):
        assert await kwargs["check_weather_scope"]() is None
        db.scope_changed = True
        return {"season_id": "s1"}

    hourly = AsyncMock()
    monkeypatch.setattr(mod, "resolve_canonical_water_state", water_state)
    monkeypatch.setattr(mod, "get_hourly_etc_product", hourly)
    result = await mod.orchestrate_irrigation_recommendation(conn, tenant_id="t1", field_id="f1")
    assert result["reason"] == "domain_state_changed_during_evaluation"
    assert result["missing"] == [changed]
    hourly.assert_not_awaited()
    assert conn.executed == []


@pytest.mark.asyncio
async def test_persisted_shared_gate_cannot_replace_a_current_issuer():
    class GateConn(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            row.update(
                snapshot={"shared_battery_recommendation_eligible": True},
                execution_allowed=False,
            )
            return row

    gate = await mod._latest_executability_gate(
        GateConn(), field_id="f1", season_id="s1", capability_digest=D
    )
    assert gate is None


@pytest.mark.asyncio
async def test_gate_decodes_blocking_reasons_without_splitting_characters():
    class BlockedConn(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            row.update(execution_allowed=False, blocking_reasons='["NOT_CERTIFIED"]')
            return row

    gate = await mod._latest_executability_gate(
        BlockedConn(jsonb_text=True), field_id="f1", season_id="s1", capability_digest=D
    )
    assert gate["blocking_reasons"] == ["NOT_CERTIFIED"]
    assert gate["execution_allowed"] is False


@pytest.mark.asyncio
async def test_orchestrator_fails_closed_without_capability(monkeypatch):
    async def fake_water(*args, **kwargs):
        return {
            "tenant_id": "t1",
            "field_id": "f1",
            "season_id": "s1",
            "depletion_mm": 10.0,
            "taw_mm": 100.0,
            "raw_mm": 50.0,
            "operational_eligible": True,
            "water_state_digest": D,
            "weather_snapshot_digest": D,
            "soil_profile_digest": D,
            "season_state_digest": D,
            "forecast": [],
        }

    class NoCap(FakeConn):
        async def fetchrow(self, sql, *args):
            if "canonical_irrigation_capability_graphs" in sql:
                return None
            return await super().fetchrow(sql, *args)

    monkeypatch.setattr(mod, "resolve_canonical_water_state", fake_water)
    out = await mod.orchestrate_irrigation_recommendation(
        NoCap(), tenant_id="t1", field_id="f1", persist=False
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "canonical_irrigation_capability_graph_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("jsonb_text", [False, True])
@pytest.mark.parametrize(
    ("unqualified_fact", "reason"),
    [
        ("graph_version", "canonical_hydraulic_capability_requalification_required"),
        (
            "hydraulic_version",
            "canonical_hydraulic_capability_requalification_required",
        ),
        ("battery_scope", "battery_energy_observation_requalification_required"),
    ],
)
async def test_unqualified_saved_graph_stops_before_mpc(
    monkeypatch, jsonb_text, unqualified_fact, reason
):
    solve = AsyncMock()
    persist = AsyncMock()
    water = AsyncMock(return_value={"status": "blocked", "reason": "fixture_water_unavailable"})
    monkeypatch.setattr(mod, "solve_hourly_energy_aware_mpc", solve)
    monkeypatch.setattr(mod, "_persist_schedule", persist)
    monkeypatch.setattr(mod, "resolve_canonical_water_state", water)

    class UnqualifiedGraph(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            if "canonical_irrigation_capability_graphs" in sql:
                payload = json.loads(row["payload"]) if self.jsonb_text else row["payload"]
                if unqualified_fact == "graph_version":
                    payload["product_version"] = "irrigation-capability-graph/1.0.0"
                    del payload["evidence"]
                elif unqualified_fact == "hydraulic_version":
                    payload["evidence"]["hydraulic_product_version"] = "hydraulic-capability/1.0.0"
                else:
                    del payload["evidence"]["battery_energy_evidence"]
                row["payload"] = self.jsonb(payload)
            return row

    result = await mod.orchestrate_irrigation_recommendation(
        UnqualifiedGraph(jsonb_text=jsonb_text), tenant_id="t1", field_id="f1"
    )
    assert result["status"] == "blocked"
    assert result["reason"] == reason
    water.assert_not_awaited()
    solve.assert_not_called()
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_well_fk_on_old_graph_blocks_even_when_payload_omits_the_well(
    monkeypatch,
):
    class WellGraph(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            if "canonical_irrigation_capability_graphs" in sql:
                row["well_id"] = "old-well"
            return row

    conn = WellGraph()
    monkeypatch.setattr(
        mod,
        "resolve_canonical_water_state",
        AsyncMock(return_value={"season_id": "s1"}),
    )
    result = await mod.orchestrate_irrigation_recommendation(
        conn, tenant_id="t1", field_id="f1", persist=True
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "AQUIFER_ALLOCATION_UNVERIFIED"
    assert result["execution_allowed"] is False
    assert conn.executed == []


# ASGI policy regression for the daily consumer of a persisted well graph.
# Router, canonical-water resolver, daily solver, and governed bridge are real.
# Database transport, authentication, weather/root-profile providers, and decision
# transport are synthetic; these cases do not certify PostgreSQL/RLS or JWT.
_AQUIFER_TEST_TENANT = "11111111-1111-4111-8111-111111111111"
_AQUIFER_TEST_FIELD = "synthetic-pivot"
_AQUIFER_TEST_SEASON = "synthetic-current-season"


class _AquiferSnapshotConnection:
    """Transport double with a persisted well graph and absent/expired bindings."""

    def __init__(self, binding_state: str, graph_season: str | None):
        self.binding_state = binding_state
        self.graph_season = graph_season
        self.queries: list[str] = []
        self.writes: list[str] = []
        now = datetime.now(UTC)
        self.bindings = (
            []
            if binding_state == "absent"
            else [
                {
                    "tenant_id": _AQUIFER_TEST_TENANT,
                    "field_id": _AQUIFER_TEST_FIELD,
                    "source_type": "well",
                    "status": "active",
                    "valid_from": now - timedelta(days=7),
                    "valid_to": now - timedelta(days=1),
                }
            ]
        )

    async def fetch(self, sql, *args):
        self.queries.append(sql)
        if "rain_source" in sql and "FROM water_ledger" in sql:
            return []  # the ledger chain: no forecast rain under the latest balance
        if "field_irrigation_source_assignments" in sql:
            field, now, decision_grade_qualities = args
            assert field == _AQUIFER_TEST_FIELD
            assert decision_grade_qualities == [
                "certified",
                "field_validated",
                "laboratory_verified",
            ]
            return [
                row
                for row in self.bindings
                if row["field_id"] == field
                and row["status"] == "active"
                and row["valid_from"] <= now < row["valid_to"]
            ]
        raise AssertionError(f"Unexpected fetch: {sql}")

    async def fetchval(self, sql, *args):
        if "FROM seasons" in sql:
            return _AQUIFER_TEST_SEASON
        self.queries.append(sql)
        if "field_irrigation_source_assignments" in sql:
            field, start, end, tenant = args
            assert tenant == _AQUIFER_TEST_TENANT
            return any(
                row["tenant_id"] == tenant
                and row["field_id"] == field
                and row["status"] == "active"
                and row["source_type"] == "well"
                and row["valid_from"] < end
                and row["valid_to"] > start
                for row in self.bindings
            )
        if "canonical_irrigation_capability_graphs" in sql:
            # The proposed query scopes the current persisted graph to tenant,
            # field, and season. A real PG fixture is a separate acceptance gate.
            return self.graph_season is not None and tuple(args) == (
                _AQUIFER_TEST_TENANT,
                _AQUIFER_TEST_FIELD,
                self.graph_season,
            )
        if "elevation_m" in sql:
            return 400.0
        if "area_ha" in sql:
            return 50.0
        if "cultivar" in sql:
            return "synthetic-wheat-variety"
        if "FROM calibration_audit" in sql:
            return None  # no expert activation for this field
        raise AssertionError(f"Unexpected fetchval: {sql}")

    async def fetchrow(self, sql, *args):
        self.queries.append(sql)
        if "SELECT 1 FROM fields" in sql:
            return {"exists": 1}
        if "FROM seasons" in sql:
            return {
                "season_id": _AQUIFER_TEST_SEASON,
                "sowing_date": datetime.now(UTC).date() - timedelta(days=60),
                "crops": ["wheat"],
                "cultivar": "synthetic-wheat-variety",
            }
        if "FROM water_ledger" in sql:
            return {
                "ledger_date": datetime.now(UTC).date(),
                "depletion_mm": 80.0,
                "confidence": 0.95,
                "et0_mm": 5.0,
                "kc": 1.0,
                "etc_mm": 5.0,
                "rain_mm": 0.0,
            }
        if "canonical_irrigation_capability_graphs" in sql:
            if self.graph_season != _AQUIFER_TEST_SEASON:
                return None
            return {
                "well_id": "22222222-2222-4222-8222-222222222222",
                "payload": {
                    "product_version": GRAPH_VERSION,
                    "status": "verified",
                    "operational_eligible": True,
                    "evidence": {
                        "energy_capability_digest": "a" * 64,
                        "energy_product_version": ENERGY_VERSION,
                        "battery_energy_evidence": {"battery_horizon_ac_budget_kwh": 0},
                        "hydraulic_capability_digest": "a" * 64,
                        "hydraulic_product_version": HYDRAULIC_VERSION,
                    },
                },
                "capability_digest": "a" * 64,
                "status": "verified",
                "operational_eligible": True,
            }
        if "irrigation_executability_gates" in sql:
            return {
                "snapshot": {},
                "valid_until": datetime.now(UTC) + timedelta(days=1),
                "execution_allowed": True,
                "blocking_reasons": [],
                "executability_digest": "b" * 64,
                "commissioning_certification_digest": "c" * 64,
            }
        raise AssertionError(f"Unexpected fetchrow: {sql}")

    async def execute(self, sql, *args):
        self.writes.append(sql)
        raise AssertionError("An unverified well must not persist an hourly schedule")


@pytest.fixture
def aquifer_snapshot_harness(monkeypatch):
    from api import canonical_water_state as water
    from api import decision_service_client as decisions
    from api.routers import irrigation_mpc as route
    from fastapi import FastAPI

    async def make(binding_state, graph_season=_AQUIFER_TEST_SEASON):
        conn = _AquiferSnapshotConnection(binding_state, graph_season)

        @asynccontextmanager
        async def tenant_connection(user):
            assert user.tenant_id == _AQUIFER_TEST_TENANT
            yield conn

        async def forecast(lat, lon, *, days):
            return {
                "timezone": "UTC",
                "source": "synthetic-weather-provider",
                "days": [
                    {
                        "date": (datetime.now(UTC).date() + timedelta(days=i)).isoformat(),
                        "temp_min_c": 15.0,
                        "temp_max_c": 28.0,
                        "precipitation_mm": 0.0,
                    }
                    for i in range(days)
                ],
            }

        async def et0(**kwargs):
            n = len(kwargs["daily_dates"])
            return {"daily_et0_mm": [5.0] * n, "methods": ["fao56_pm"] * n}

        monkeypatch.setattr(route, "tenant_connection", tenant_connection)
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
                    profile_digest="d" * 64,
                    root_policy_version="synthetic-policy",
                    quality_status="verified",
                    evidence={},
                )
            ),
        )
        monkeypatch.setattr(water, "get_weather_forecast", forecast)
        monkeypatch.setattr(water, "get_et0_series", et0)
        monkeypatch.setenv("LEXICOGRAPHIC_MPC_BRIDGE_ENABLED", "1")
        lineage = AsyncMock(return_value={"status": "synthetic_lineage_boundary"})
        submission = AsyncMock(return_value={"status": "observed_stub_transport"})
        monkeypatch.setattr(decisions, "governed_candidate_lineage", lineage)
        monkeypatch.setattr(decisions, "submit_governed_candidate", submission)
        app = FastAPI()
        app.include_router(route.router)
        app.dependency_overrides[route.get_current_user] = lambda: SimpleNamespace(
            tenant_id=_AQUIFER_TEST_TENANT
        )
        return conn, app, submission

    return make


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_state", ["absent", "expired"])
@pytest.mark.parametrize("submit", [False, True])
async def test_daily_known_well_blocks_even_without_active_assignment(
    aquifer_snapshot_harness, binding_state, submit
):
    conn, app, submission = await aquifer_snapshot_harness(binding_state)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.post(
            f"/api/v1/fields/{_AQUIFER_TEST_FIELD}/irrigation/mpc/recommendation",
            json={"horizon_days": 1, "submit": submit},
        )
    result = response.json()
    assert response.status_code == 200
    assert result.get("status") == "blocked", result
    assert result["reason"] == "AQUIFER_ALLOCATION_UNVERIFIED"
    assert "decision" not in result
    submission.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_state", ["absent", "expired"])
async def test_hourly_existing_guard_is_a_blocking_control(aquifer_snapshot_harness, binding_state):
    conn, app, submission = await aquifer_snapshot_harness(binding_state)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.post(
            f"/api/v1/fields/{_AQUIFER_TEST_FIELD}/irrigation/mpc/hourly-recommendation",
            json={"horizon_hours": 1, "persist": True},
        )
    assert response.status_code == 200
    assert response.json()["reason"] == "AQUIFER_ALLOCATION_UNVERIFIED"
    assert response.json()["execution_allowed"] is False
    assert conn.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_season", [None, "a-different-season"])
async def test_daily_without_a_current_well_graph_retains_legacy_behavior(
    aquifer_snapshot_harness, graph_season
):
    conn, app, submission = await aquifer_snapshot_harness("absent", graph_season=graph_season)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.post(
            f"/api/v1/fields/{_AQUIFER_TEST_FIELD}/irrigation/mpc/recommendation",
            json={"horizon_days": 1, "submit": False},
        )
    assert response.status_code == 200
    assert response.json()["mode"] == "operational"
    assert "decision" in response.json()
    submission.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("window_kind", ["current", "legacy", "empty", "malformed"])
async def test_hourly_energy_denial_survives_weather_join(monkeypatch, window_kind):
    from api.canonical_irrigation_capability_graph import _hourly_windows

    hours = ["2026-11-28T10:00:00Z", "2026-11-28T11:00:00Z"]
    windows = _hourly_windows(
        energy={
            "evidence": {
                "load_profiles": {"pump": {"load_type": "main_pump", "continuous_kw": 40.0}}
            },
            "hourly_envelopes": [
                {
                    "hour": hour,
                    "maximum_continuous_load_kw": 80.0,
                    "maximum_starting_kva": 100.0,
                    "permitted_load_ids": permitted,
                }
                for hour, permitted in zip(hours, [["pump"], []], strict=True)
            ],
        },
        hydraulic_power_kw=40.0,
        solver_power_kw=40.0,
        required_load_ids={"pump"},
    )
    assert windows[0]["operational"] is True
    assert windows[1]["operational"] is False
    windows[0]["permitted_load_ids"] = ["pump"]
    if window_kind == "legacy":
        windows[1].pop("permitted_load_ids", None)
    elif window_kind == "empty":
        windows[1].pop("operational")
        windows[1]["permitted_load_ids"] = []
    elif window_kind == "malformed":
        windows[1].pop("operational")
        windows[1]["permitted_load_ids"] = "pump"

    weather = {
        "status": "verified",
        "quality_status": "provider_native",
        "hours": [
            {
                "hour": hour,
                "et0_mm": 0.25,
                "kc": 1.0,
                "etc_mm": 0.25,
                "effective_rain_mm": 0.0,
                "net_crop_demand_mm": 0.25,
                "content_digest": D,
            }
            for hour in hours
        ],
    }
    monkeypatch.setattr(mod, "get_hourly_etc_product", AsyncMock(return_value=weather))
    joined, _ = await mod._hourly_forecast(
        tenant_id="synthetic",
        field_id="pivot-a",
        water_state={
            "forecast": [{"date": "2026-11-28", "kc": 1.0}],
            "evidence": {"location": {"lat": 15.0, "lon": 44.0}},
        },
        capability={
            "required_energy_load_ids": ["pump"],
            "hourly_operating_windows": windows,
        },
        horizon_hours=2,
        conn=None,
    )
    assert len(joined) == 2
    assert joined[0]["maximum_available_power_kw"] == 80.0
    assert joined[0]["permitted_load_ids"] == ["pump"]
    assert joined[1]["etc_mm"] == 0.25
    assert joined[1]["permitted_load_ids"] == []
    if window_kind != "empty":
        assert joined[1]["maximum_available_power_kw"] == 0.0
        assert joined[1]["maximum_starting_kva"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("graph_declares_required_loads", "expected_decision"),
    [
        # A graph persisted before the load sets were carried has neither the
        # top-level required loads nor a per-hour permission list: the solver
        # has no load constraint to apply, exactly as before the change.
        (False, "irrigate"),
        # A graph that declares required loads but carries no per-hour permission
        # list no longer borrows the required loads as permission: it is denied.
        (True, "blocked"),
    ],
)
async def test_operational_window_without_permission_list_through_the_solver(
    monkeypatch, graph_declares_required_loads, expected_decision
):
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    start = datetime(2026, 7, 13, 6, tzinfo=UTC)
    hours = [(start + timedelta(hours=i)).isoformat().replace("+00:00", "Z") for i in range(24)]
    windows = [
        {
            "hour": hour,
            "operational": True,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "energy_cost_per_kwh": 0.2,
            "renewable_fraction": 0.5,
        }
        for hour in hours
    ]
    capability = {
        "status": "verified",
        "maximum_flow_lps": 50.0,
        "maximum_daily_depth_mm": 15.0,
        "maximum_safe_depth_mm_event": 10.0,
        "specific_energy_kwh_m3": 0.3,
        "pump_starting_kva": 25.0,
        "irrigation_capability_digest": "e" * 64,
        "hourly_operating_windows": windows,
    }
    if graph_declares_required_loads:
        capability["required_energy_load_ids"] = ["pump-1"]
    weather = {
        "status": "verified",
        "quality_status": "provider_native",
        "hours": [
            {
                "hour": hour,
                "et0_mm": 0.2,
                "kc": 1.0,
                "etc_mm": 0.2,
                "effective_rain_mm": 0.0,
                "net_crop_demand_mm": 0.2,
                "content_digest": D,
            }
            for hour in hours
        ],
    }
    monkeypatch.setattr(mod, "get_hourly_etc_product", AsyncMock(return_value=weather))
    joined, _ = await mod._hourly_forecast(
        tenant_id="synthetic",
        field_id="pivot-a",
        water_state={
            "forecast": [
                {"date": "2026-07-13", "kc": 1.0},
                {"date": "2026-07-14", "kc": 1.0},
            ],
            "evidence": {"location": {"lat": 15.0, "lon": 44.0}},
        },
        capability=capability,
        horizon_hours=24,
        conn=None,
    )
    assert len(joined) == 24
    assert all(hour["permitted_load_ids"] == [] for hour in joined)
    assert all(hour["maximum_available_power_kw"] == 100.0 for hour in joined)

    schedule = solve_hourly_energy_aware_mpc(
        tenant_id="tenant-1",
        field_id="field-1",
        season_id="season-1",
        canonical_water_state={
            "operational_eligible": True,
            "taw_mm": 120.0,
            "raw_mm": 60.0,
            "depletion_mm": 70.0,
            "water_state_digest": "a" * 64,
            "weather_snapshot_digest": "b" * 64,
            "soil_profile_digest": "c" * 64,
            "season_state_digest": "d" * 64,
        },
        irrigation_capability=capability,
        commissioning_gate={
            "status": "executable",
            "execution_allowed": True,
            "executability_digest": "f" * 64,
        },
        hourly_forecast=joined,
        area_ha=50.0,
    )
    if expected_decision == "blocked":
        assert schedule.status == "blocked"
        assert "NO_FEASIBLE_HOURLY_ENERGY_WINDOW" in schedule.blocking_reasons
    else:
        assert schedule.decision == "irrigate"
        assert schedule.actions


# IRRIGATION-AQUIFER-ALLOCATION-UNVERIFIED-01: the hourly schedule of a well field reads the
# approved shared-aquifer share as a volume ceiling instead of being blocked outright.
def _hourly_aquifer_plan(remaining: str):
    from decimal import Decimal

    from api import irrigation_source_binding as ab

    now = datetime.now(UTC)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    view = ab.AquiferAllocationView(
        schema_version=ab.SCHEMA_VERSION,
        budget_id="budget-1",
        budget_version="v3",
        budget_kind="approved",
        operational_authority=True,
        shared_resource_id="cert-fixture:aquifer",
        water_source_id="src-1",
        season_id="authority-season",
        field_id="f1",
        window_start=now,
        window_end=now + timedelta(hours=24),
        period_start=start,
        period_end=start + timedelta(days=2),
        valid_from=start,
        valid_to=start + timedelta(days=30),
        share_m3=Decimal("5000"),
        used_m3=Decimal("5000") - Decimal(remaining),
        unsettled_reserved_m3=Decimal(0),
        remaining_m3=Decimal(remaining),
        deficit_m3=Decimal(0),
        authority_ref="cert-fixture:water-authority-order",
        approved_by="cert-fixture-approver",
        approved_at=start,
        budget_digest="b" * 64,
        digest="d" * 64,
    )
    return ab.AquiferPlanBudget(
        schema_version=ab.PLAN_SCHEMA_VERSION,
        field_id="f1",
        window_start=now,
        window_end=now + timedelta(hours=24),
        periods=(view,),
        remaining_m3=Decimal(remaining),
        operational_authority=True,
        digest="e" * 64,
    )


async def _hourly_with_well(
    monkeypatch,
    plan,
    *,
    well=True,
    well_graph=False,
    source_checks=(True, True),
    binding_reads=None,
    transition_reads=(False, False),
):
    """Real solver; source authority is a controlled unit-test seam, not a DB proof."""

    async def fake_water(*args, **kwargs):
        return {
            "tenant_id": "t1",
            "field_id": "f1",
            "season_id": "s1",
            "depletion_mm": 80.0,
            "taw_mm": 120.0,
            "raw_mm": 60.0,
            "operational_eligible": True,
            "water_state_digest": D,
            "weather_snapshot_digest": D,
            "soil_profile_digest": D,
            "season_state_digest": D,
            "evidence": {"location": {"lat": 15.0, "lon": 44.0}},
            "forecast": [{"date": datetime.now(UTC).date().isoformat(), "et0_mm": 6.0, "kc": 1.0}],
        }

    async def fake_hourly(**kwargs):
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

    binding_results = iter(binding_reads) if binding_reads is not None else None
    transitions = iter(transition_reads)

    class WellConn(FakeConn):
        async def fetch(self, sql, *args):
            if "field_irrigation_source_assignments" in sql and binding_results is not None:
                rows = next(binding_results)
                if isinstance(rows, Exception):
                    raise rows
                return rows
            return await super().fetch(sql, *args)

        async def fetchval(self, sql, *args):
            if "a.valid_from > $2" in sql:
                value = next(transitions)
                if isinstance(value, Exception):
                    raise value
                return value
            if "field_irrigation_source_assignments" in sql:
                return well
            return await super().fetchval(sql, *args)

        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            if well_graph and "canonical_irrigation_capability_graphs" in sql:
                row["well_id"] = "persisted-well"
            return row

    reads = []

    async def budget(conn, *, tenant_id, field_id, start, end):
        assert (tenant_id, field_id) == ("t1", "f1") and start < end
        reads.append((start, end))
        return plan

    monkeypatch.setattr(mod, "resolve_canonical_water_state", fake_water)
    monkeypatch.setattr(mod, "get_hourly_etc_product", fake_hourly)
    # raising=False: before the wiring the seam does not exist and the well blocks outright.
    monkeypatch.setattr(mod, "approved_aquifer_plan_budget", budget, raising=False)
    revalidation = AsyncMock(side_effect=source_checks)
    monkeypatch.setattr(mod, "revalidate_persisted_irrigation_graph", revalidation)
    conn = WellConn()
    out = await mod.orchestrate_irrigation_recommendation(
        conn, tenant_id="t1", field_id="f1", horizon_hours=24
    )
    return out, reads, conn


@pytest.mark.asyncio
async def test_hourly_schedule_without_a_cap_would_exceed_the_share(monkeypatch):
    """Control: the same field off a well schedules more than the 300 m³ share below."""
    out, reads, _ = await _hourly_with_well(monkeypatch, None, well=False)
    assert out["status"] in {"verified", "degraded"} and reads == []
    assert out["scheduled_volume_m3"] > 300


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("efficiency", "status"),
    [(None, "degraded"), (0.01, "degraded"), (0.8, "verified")],
)
async def test_a_schedule_with_net_volumes_is_never_verified(monkeypatch, efficiency, status):
    """The solver finds nothing wrong; only the missing efficiency makes the volumes net."""
    solve = mod.solve_hourly_energy_aware_mpc

    def flawless(**kwargs):
        return replace(solve(**kwargs), status="verified", limitations=[])

    monkeypatch.setattr(mod, "solve_hourly_energy_aware_mpc", flawless)
    monkeypatch.setattr(mod, "field_application_efficiency", AsyncMock(return_value=efficiency))
    out, _, _ = await _hourly_with_well(monkeypatch, None, well=False)
    assert out["status"] == status, out
    assert bool(out["limitations"]) == (status == "degraded")
    net, application = out["scheduled_irrigation_mm"], out["application"]
    if status == "degraded":
        assert application["volume_basis"] == "net" and application["gross_irrigation_mm"] is None
    else:
        assert application["volume_basis"] == "pumped"
        assert application["gross_irrigation_mm"] == pytest.approx(net / efficiency, abs=1e-6)


@pytest.mark.asyncio
@pytest.mark.parametrize("well_graph", [False, True], ids=["assignment", "persisted-graph"])
async def test_approved_aquifer_share_caps_the_hourly_schedule(monkeypatch, well_graph):
    plan = _hourly_aquifer_plan("300")
    out, reads, conn = await _hourly_with_well(monkeypatch, plan, well_graph=well_graph)
    assert out.get("status") in {"verified", "degraded"}, out
    assert mod.revalidate_persisted_irrigation_graph.await_count == (2 if well_graph else 0)
    # Read twice (horizon gate, then the solver's own hour window) — never reserved.
    assert len(reads) == 2
    assert out["actions"]
    assert out["scheduled_volume_m3"] <= 300
    assert sum(a["irrigation_volume_m3"] for a in out["actions"]) <= 300 + 1e-6
    assert out["source_digests"]["aquifer_allocation_digest"] == plan.digest
    assert out["aquifer_allocation"]["digest"] == plan.digest
    period = out["aquifer_allocation"]["periods"][0]
    assert period["budget_digest"] == "b" * 64
    assert period["authority_ref"] == "cert-fixture:water-authority-order"
    assert out["persistence_status"] == "persisted"
    # Only the recommendation-only schedule tables are written; no reservation, no ledger.
    written = " ".join(sql for sql, _ in conn.executed)
    assert "irrigation_resource_reservations" not in written
    assert "irrigation_water_allocations" not in written


@pytest.mark.asyncio
@pytest.mark.parametrize("source_checks", [(False,), (True, False)])
async def test_source_revocation_blocks_hourly_schedule_without_writes(monkeypatch, source_checks):
    out, _, conn = await _hourly_with_well(
        monkeypatch,
        _hourly_aquifer_plan("300"),
        well_graph=True,
        source_checks=source_checks,
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "canonical_irrigation_sources_changed"
    assert out["execution_allowed"] is False
    assert conn.executed == []
    assert mod.revalidate_persisted_irrigation_graph.await_count == len(source_checks)


@pytest.mark.asyncio
async def test_an_exhausted_aquifer_share_blocks_the_hourly_schedule(monkeypatch):
    out, _, _ = await _hourly_with_well(monkeypatch, _hourly_aquifer_plan("0"))
    assert out["status"] == "blocked"
    assert out["blocking_reasons"] == ["AQUIFER_ALLOCATION_EXHAUSTED"]
    assert out["actions"] == [] and out["scheduled_volume_m3"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("well_graph", [False, True], ids=["assignment", "persisted-graph"])
async def test_a_well_without_an_approved_share_keeps_the_hourly_block(monkeypatch, well_graph):
    out, _, conn = await _hourly_with_well(monkeypatch, None, well_graph=well_graph)
    assert out["status"] == "blocked"
    assert out["reason"] == "AQUIFER_ALLOCATION_UNVERIFIED"
    assert out["execution_allowed"] is False
    assert conn.executed == []


# The budget approves the solver's own hour-aligned window, not the wall-clock request.
# At HH:15 a one-hour plan runs HH:00–HH+1:00: a quota ending on that boundary covers it,
# while the old horizon gate asked for coverage through HH+1:15 and refused it.
async def _hourly_at_quarter_past(monkeypatch, *, horizon_hours):
    clock = datetime.now(UTC).replace(hour=23, minute=15, second=0, microsecond=0)
    clock -= timedelta(days=1)
    hour0 = clock.replace(minute=0)
    quota_start, quota_end = hour0.replace(hour=0), hour0 + timedelta(hours=1)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock if tz is None else clock.astimezone(tz)

    async def fake_water(*args, **kwargs):
        return {
            "tenant_id": "t1",
            "field_id": "f1",
            "season_id": "s1",
            "depletion_mm": 80.0,
            "taw_mm": 120.0,
            "raw_mm": 60.0,
            "operational_eligible": True,
            "water_state_digest": D,
            "weather_snapshot_digest": D,
            "soil_profile_digest": D,
            "season_state_digest": D,
            "evidence": {"location": {"lat": 15.0, "lon": 44.0}},
            "forecast": [{"date": clock.date().isoformat(), "et0_mm": 6.0, "kc": 1.0}],
        }

    async def fake_hourly(**kwargs):
        return {
            "status": "verified",
            "quality_status": "provider_native",
            "content_digest": D,
            "hours": [
                {
                    "hour": (hour0 + timedelta(hours=i)).isoformat().replace("+00:00", "Z"),
                    "et0_mm": 0.25,
                    "kc": 1.0,
                    "etc_mm": 0.25,
                    "effective_rain_mm": 0.0,
                    "net_crop_demand_mm": 0.25,
                    "content_digest": D,
                }
                for i in range(4)
            ],
        }

    class QuarterPastConn(FakeConn):
        async def fetchval(self, sql, *args):
            # This fixture has a stable source assignment but a finite aquifer quota.
            # Do not conflate an interior assignment transition with well presence.
            if "a.valid_from > $2" in sql:
                assert args[0] == "f1" and args[3] == "t1"
                assert args[1] == hour0 and args[2] == hour0 + timedelta(hours=horizon_hours)
                return False
            if "field_irrigation_source_assignments" in sql:
                return True
            return await super().fetchval(sql, *args)

        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            if "canonical_irrigation_capability_graphs" in sql:
                payload = dict(row["payload"])
                payload["hourly_operating_windows"] = [
                    {
                        "hour": (hour0 + timedelta(hours=i)).isoformat(),
                        "maximum_available_power_kw": 80.0,
                        "maximum_starting_kva": 100.0,
                        "energy_cost_per_kwh": 0.1,
                        "renewable_fraction": 0.8,
                        "permitted_load_ids": ["pump"],
                    }
                    for i in range(4)
                ]
                row["payload"] = payload
            return row

    plan = _hourly_aquifer_plan("300")
    reads = []

    async def budget(conn, *, tenant_id, field_id, start, end):
        # The real coverage rule: every instant of [start, end) must lie in the quota.
        assert start < end
        reads.append((start, end))
        return plan if quota_start <= start and end <= quota_end else None

    monkeypatch.setattr(mod, "datetime", Frozen)
    monkeypatch.setattr(mod, "resolve_canonical_water_state", fake_water)
    monkeypatch.setattr(mod, "get_hourly_etc_product", fake_hourly)
    monkeypatch.setattr(mod, "approved_aquifer_plan_budget", budget, raising=False)
    conn = QuarterPastConn()
    out = await mod.orchestrate_irrigation_recommendation(
        conn, tenant_id="t1", field_id="f1", horizon_hours=horizon_hours
    )
    return out, reads, conn, hour0


@pytest.mark.asyncio
async def test_a_quota_ending_on_the_solver_hour_boundary_approves_the_plan(
    monkeypatch,
):
    out, reads, _, hour0 = await _hourly_at_quarter_past(monkeypatch, horizon_hours=1)
    assert out.get("status") in {"verified", "degraded"}, out
    # Approval is decided on the solver's own window, 23:00–00:00, never on 23:15–00:15.
    assert reads[-1] == (hour0, hour0 + timedelta(hours=1))
    assert all(end <= hour0 + timedelta(hours=1) for _, end in reads)
    assert out["aquifer_allocation"]["digest"] == "e" * 64
    assert out["persistence_status"] == "persisted"


@pytest.mark.asyncio
async def test_a_quota_ending_before_the_last_solver_hour_still_blocks(monkeypatch):
    """Negative control: a two-hour plan reaches 01:00, past the quota's midnight end."""
    out, _, conn, _ = await _hourly_at_quarter_past(monkeypatch, horizon_hours=2)
    assert out["status"] == "blocked"
    assert out["reason"] == "AQUIFER_ALLOCATION_UNVERIFIED"
    assert out["execution_allowed"] is False
    assert conn.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", ["wheat-b", "last-season", "", " wheat-a"])
async def test_expected_season_mismatch_stops_before_persist(monkeypatch, expected):
    monkeypatch.setattr(mod, "_aquifer_gate", AsyncMock(return_value=(None, None)))
    water = AsyncMock(side_effect=AssertionError("wrong season must stop before weather"))
    monkeypatch.setattr(mod, "resolve_canonical_water_state", water)
    persist = AsyncMock(side_effect=AssertionError("wrong season must never be persisted"))
    monkeypatch.setattr(mod, "_persist_schedule", persist)
    conn = FakeConn()
    result = await mod.orchestrate_irrigation_recommendation(
        conn,
        tenant_id="t1",
        field_id="pivot-a",
        persist=True,
        expected_season_id=expected,
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "season_mismatch"
    assert result["execution_allowed"] is False
    water.assert_not_awaited()
    persist.assert_not_awaited()
    assert conn.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("offsets", "blocked"),
    [([0, 2, 3], True), ([0, 0, 1], True), ([1, 0, 2], True), ([0, 1, 2], False)],
    ids=["missing-hour", "duplicate-hour", "reordered-hour", "complete-midnight"],
)
async def test_weather_energy_join_requires_contiguous_horizon(monkeypatch, offsets, blocked):
    start = datetime(2026, 12, 12, 23, tzinfo=UTC)
    hours = [(start + timedelta(hours=i)).isoformat().replace("+00:00", "Z") for i in offsets]
    weather = {
        "status": "verified",
        "quality_status": "provider_native",
        "content_digest": D,
        "hours": [
            {
                "hour": hour,
                "et0_mm": 0.25,
                "kc": 1.0,
                "etc_mm": 0.25,
                "effective_rain_mm": 0.0,
                "net_crop_demand_mm": 0.25,
                "content_digest": D,
            }
            # Keep the weather product unique: this test isolates the energy sequence.
            for hour in dict.fromkeys(hours)
        ],
    }
    windows = [
        {
            "hour": hour,
            "operational": i != 1,
            "maximum_available_power_kw": 80.0,
            "maximum_starting_kva": 100.0,
            "permitted_load_ids": ["pump"] if i != 1 else [],
        }
        for i, hour in enumerate(hours)
    ]
    monkeypatch.setattr(mod, "get_hourly_etc_product", AsyncMock(return_value=weather))
    joined, product = await mod._hourly_forecast(
        tenant_id="synthetic",
        field_id="pivot-a",
        water_state={
            "forecast": [
                {"date": "2026-12-12", "kc": 1.0},
                {"date": "2026-12-13", "kc": 1.0},
            ],
            "evidence": {"location": {"lat": 15.0, "lon": 44.0}},
        },
        capability={"hourly_operating_windows": windows},
        horizon_hours=3,
        conn=None,
    )
    if blocked:
        assert joined == []
        assert product["status"] == "blocked"
        assert product["reason"] == "hourly_weather_energy_horizon_not_contiguous"
        assert product["content_digest"] == D
    else:
        assert [row["hour"] for row in joined] == hours
        assert joined[1]["etc_mm"] == 0.25
        assert joined[1]["maximum_available_power_kw"] == 0.0
        assert product == weather


def _salinity_row(*, ec=0.8, quality="certified", sample_id="sample-a", days_old=1):
    return {
        "water_source_id": "source-a",
        "priority": 1,
        "mixing_ratio": 1.0,
        "maximum_allowed_ec_ds_m": 1.5,
        "ec_ds_m": ec,
        "quality": quality,
        "sample_id": sample_id if quality is not None else None,
        "sampled_at": datetime.now(UTC) - timedelta(days=days_old),
        "non_decision_grade_sample_present": False,
        "pending_hazard_present": False,
        "unvalidated_hazard_present": False,
        "late_hazard_present": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["excess", "missing", "unvalidated", "stale", "mixed"])
async def test_hourly_uses_owner_salinity_gate_before_scheduling(monkeypatch, kind):
    row = _salinity_row()
    if kind == "excess":
        row["ec_ds_m"] = 3.0
    elif kind in {"missing", "unvalidated"}:
        row.update(quality=None, ec_ds_m=None, sample_id=None)
        row["non_decision_grade_sample_present"] = kind == "unvalidated"
    elif kind == "stale":
        row["sampled_at"] -= timedelta(days=3650)
    rows = [row]
    if kind == "mixed":
        rows = [
            row,
            dict(row, water_source_id="source-b", sample_id="sample-b", ec_ds_m=3.0),
        ]
    out, _, conn = await _hourly_with_well(
        monkeypatch, None, well=False, binding_reads=(rows, rows)
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "water_salinity_gate_blocked"
    assert out["execution_allowed"] is False
    assert conn.executed == []


@pytest.mark.asyncio
async def test_hourly_salinity_read_failure_is_not_an_unbound_field(monkeypatch):
    out, _, conn = await _hourly_with_well(
        monkeypatch, None, well=False, binding_reads=(OSError("database unavailable"),)
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "water_source_binding_unresolved"
    assert conn.executed == []


@pytest.mark.asyncio
async def test_hourly_salinity_sample_replacement_invalidates_schedule(monkeypatch):
    row = _salinity_row()
    out, _, conn = await _hourly_with_well(
        monkeypatch,
        None,
        well=False,
        binding_reads=([row], [dict(row, sample_id="sample-b")]),
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "water_salinity_evidence_changed"
    assert conn.executed == []


@pytest.mark.asyncio
async def test_hourly_schedule_digest_carries_selected_salinity_evidence(monkeypatch):
    row = _salinity_row()
    out, _, _ = await _hourly_with_well(monkeypatch, None, well=False, binding_reads=([row], [row]))
    assert out["status"] in {"verified", "degraded"}, out
    assert out["water_salinity"]["source_verdicts"][0]["water_quality_sample_id"] == "sample-a"
    assert out["source_digests"]["water_salinity_digest"] == mod._digest(out["water_salinity"])
    assert out["execution_allowed"] is False
    assert out["persistence_status"] == "persisted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transitions,reason",
    [
        ((True,), "water_source_assignment_changes_in_horizon"),
        ((False, True), "water_source_assignment_changes_in_horizon"),
        ((None,), "water_source_binding_unresolved"),
        ((False, OSError("database unavailable")), "water_source_binding_unresolved"),
    ],
)
async def test_hourly_blocks_assignment_transitions_in_planning_window(
    monkeypatch, transitions, reason
):
    row = _salinity_row()
    out, _, conn = await _hourly_with_well(
        monkeypatch,
        None,
        well=False,
        binding_reads=([row], [row]),
        transition_reads=transitions,
    )
    assert out["status"] == "blocked"
    assert out["reason"] == reason
    assert out["execution_allowed"] is False
    assert conn.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,reason",
    [
        ("missing", "shared_battery_reservation_required"),
        ("uncommissioned", "shared_battery_commissioning_gate_required"),
        ("too_long", "shared_battery_horizon_exceeds_24_hours"),
        ("no_issuer", "shared_battery_commissioning_issuer_unavailable"),
        ("net_only", "shared_battery_application_efficiency_required"),
        ("expired", "shared_battery_reservation_changed"),
        ("replaced", "shared_battery_reservation_changed"),
        ("gate_changed", "shared_battery_commissioning_gate_changed"),
        ("malformed_second_gate", "shared_battery_commissioning_gate_changed"),
        ("held", None),
    ],
)
async def test_runtime_rechecks_shared_hold_after_weather_before_persist(
    monkeypatch, server_weather, case, reason
):
    # The graph/receipt adapter and MPC have separate numeric tests. Here isolate
    # the owner's two reads either side of weather I/O and the final write.
    conn = FakeConn()
    graph = await mod._latest_capability_graph(conn, field_id="f1", season_id="s1")
    view = {**graph, "shared_battery_allocation": {"reservation_digest": D}}
    fresh = view
    if case == "expired":
        fresh = None
    elif case == "replaced":
        fresh = {**view, "shared_battery_allocation": {"reservation_digest": "1" * 64}}
    reader = AsyncMock(side_effect=[None if case == "missing" else view, fresh])
    saved = AsyncMock()
    monkeypatch.setattr(mod, "shared_battery_graph_candidate", lambda candidate: candidate == graph)
    monkeypatch.setattr(mod, "_read_shared_battery_mpc_constraints", reader)
    monkeypatch.setattr(mod, "revalidate_persisted_irrigation_graph", AsyncMock(return_value=True))
    monkeypatch.setattr(mod, "_persist_schedule", saved)
    monkeypatch.setattr(
        mod,
        "field_application_efficiency",
        AsyncMock(return_value=None if case == "net_only" else 0.8),
    )
    # Numeric tests use the actual commissioning producer; here isolate the
    # non-persistence invariant and the re-read race.
    proof = {"recommendation_only": True, "execution_allowed": False}
    gate = {"execution_allowed": False, "status": "blocked", "executability_digest": D}
    second_gate = {**gate, "executability_digest": "1" * 64} if case == "gate_changed" else gate
    if case == "malformed_second_gate":
        second_gate = mod._MalformedCanonicalRow("unreadable commissioning record")
    monkeypatch.setattr(
        mod,
        "_latest_executability_gate",
        AsyncMock(side_effect=[None if case == "no_issuer" else gate, second_gate]),
    )
    monkeypatch.setattr(
        mod,
        "shared_battery_recommendation_gate",
        lambda *, capability, commissioning_gate: (
            proof if case != "uncommissioned" and commissioning_gate == gate else None
        ),
    )
    out = await mod.orchestrate_irrigation_recommendation(
        conn, tenant_id="t1", field_id="f1", horizon_hours=48 if case == "too_long" else 24
    )
    assert out["execution_allowed"] is False
    if reason:
        assert out["reason"] == reason
        saved.assert_not_awaited()
    else:
        assert out["mode"] == "recommendation_only"
        assert out["recommendation_only"] is True
        assert out["shared_battery_allocation"] == view["shared_battery_allocation"]
        assert out["persistence_status"] == "recommendation_only_not_persisted"
        assert out["shared_battery_recommendation_gate"] == proof
        saved.assert_not_awaited()
    if case == "too_long":
        reader.assert_not_awaited()
        return
    assert reader.await_count == (
        2 if case in {"expired", "replaced", "gate_changed", "malformed_second_gate", "held"} else 1
    )
