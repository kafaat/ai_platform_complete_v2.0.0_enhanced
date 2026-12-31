"""Commissioning and field location must survive the released weather-call boundary."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from api import irrigation_runtime_orchestrator as runtime
from api.canonical_energy_microgrid_capability import PRODUCT_VERSION as ENERGY_VERSION
from api.canonical_hydraulic_capability import PRODUCT_VERSION as HYDRAULIC_VERSION
from api.canonical_irrigation_capability_graph import PRODUCT_VERSION as GRAPH_VERSION


@pytest.mark.parametrize(
    (
        "initial_allowed",
        "final_allowed",
        "elapsed",
        "final_digest",
        "final_coords",
        "final_graph",
        "expected",
    ),
    [
        (True, True, 60, "gate", (20, 45), ("verified", True), ["executability_gate"]),
        (True, False, 0, "gate", (20, 45), ("verified", True), ["executability_gate"]),
        (False, True, 0, "gate", (20, 45), ("verified", True), ["executability_gate"]),
        (True, True, 0, "gate", (20, 45), ("verified", True), []),
        (False, False, 0, "gate", (20, 45), ("verified", True), []),
        (True, True, 0, "different", (20, 45), ("verified", True), ["executability_gate"]),
        (True, True, 0, "gate", (21, 45), ("verified", True), ["field_location"]),
        (True, True, 0, "gate", (20, 46), ("verified", True), ["field_location"]),
        (True, True, 0, "gate", (None, 45), ("verified", True), ["field_location"]),
        (True, True, 0, "gate", (20, None), ("verified", True), ["field_location"]),
        (
            True,
            True,
            60,
            "gate",
            (21, 46),
            ("verified", True),
            ["field_location", "executability_gate"],
        ),
        (True, True, 0, "gate", (20, 45), ("blocked", False), ["irrigation_capability"]),
        (True, True, 0, "gate", (20, 45), ("degraded", False), ["irrigation_capability"]),
        (True, True, 0, "gate", (20, 45), ("verified", False), ["irrigation_capability"]),
    ],
)
def test_reopened_transaction_rechecks_effective_commissioning_gate(
    monkeypatch,
    initial_allowed,
    final_allowed,
    elapsed,
    final_digest,
    final_coords,
    final_graph,
    expected,
):
    base = datetime(2026, 12, 12, 12, tzinfo=UTC)

    class Clock(datetime):
        instant = base

        @classmethod
        def now(cls, tz=None):
            return cls.instant

    class Connection:
        async def fetchval(self, sql, *args):
            if "FROM calibration_audit" in sql:
                return None  # no expert activation for this field
            assert "seasons" in sql
            return "season"

        async def fetchrow(self, sql, *args):
            if "irrigation_executability_gates" in sql:
                return self.gate
            if "water_ledger" in sql:
                return {"ledger_date": "synthetic"}
            if "fields" in sql:
                return {
                    "elevation_m": 100,
                    "area_ha": 50,
                    "lat": final_coords[0],
                    "lon": final_coords[1],
                }
            raise AssertionError(sql)

    async def capability(*args, **kwargs):
        return {
            "product_version": GRAPH_VERSION,
            "capability_digest": "cap",
            "status": final_graph[0],
            "operational_eligible": final_graph[1],
            "evidence": {
                "energy_capability_digest": "a" * 64,
                "energy_product_version": ENERGY_VERSION,
                "battery_energy_evidence": {"battery_horizon_ac_budget_kwh": 0},
                "hydraulic_capability_digest": "a" * 64,
                "hydraulic_product_version": HYDRAULIC_VERSION,
            },
        }

    monkeypatch.setattr(runtime, "datetime", Clock)
    monkeypatch.setattr(runtime, "_latest_capability_graph", capability)

    async def scenario():
        conn = Connection()
        conn.gate = {
            "snapshot": {},
            "execution_allowed": initial_allowed,
            "valid_until": base + timedelta(seconds=30),
            "blocking_reasons": [],
            "executability_digest": "gate",
            "commissioning_certification_digest": "cert",
        }
        gate = await runtime._latest_executability_gate(
            conn, field_id="field", season_id="season", capability_digest="cap"
        )
        assert gate["execution_allowed"] is initial_allowed
        Clock.instant = base + timedelta(seconds=elapsed)
        conn.gate.update(execution_allowed=final_allowed, executability_digest=final_digest)
        changed = await runtime._domain_changed_since_snapshot(
            conn,
            tenant_id="t",
            field_id="field",
            season_id="season",
            water={
                "evidence": {
                    "ledger": {"ledger_date": "synthetic"},
                    "location": {"elevation_m": 100, "lat": 20.0, "lon": 45.0},
                }
            },
            area=50,
            capability_digest="cap",
            executability_digest=gate["executability_digest"],
            execution_allowed=gate["execution_allowed"],
        )
        assert changed == expected

    asyncio.run(scenario())
