"""The platform's builder and decision-service's check agree on the same input (ADR-0060).

They share names and limits but not arithmetic. What one seals the other accepts after a JSON round
trip; what one cannot fit the other refuses; and neither gives the policy bridge an automatic run.
"""

from __future__ import annotations

import importlib.util
import json
import random
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from api.irrigation_engineering_workspace import (  # noqa: E402
    AutomaticIrrigationIntent,
    automatic_run_numbers,
    build_automatic_source,
)
from api.water_decision_bridge import build_candidate  # noqa: E402

from shared.automatic_irrigation_run import FLAG, SOURCE_KEY  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "decision_service_persistence_for_parity",
    ROOT / "services" / "decision-service" / "persistence.py",
)
owner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(owner)

pytestmark = pytest.mark.unit
TENANT = "11111111-1111-1111-1111-111111111111"
DAY = 24 * 3600


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setenv(FLAG, "1")


def sealed(net, efficiency, area, volume, minutes, soak, tested=False):
    now = datetime.now(UTC)
    evidence = {
        "field_id": "f",
        "actuator_device_id": "act",
        "volume_m3": volume,
        "measured_at": (now - timedelta(days=1)).isoformat(),
    }
    if tested:
        evidence |= {
            "kind": "commissioning_test",
            "test_id": "t",
            "valve_id": "v",
            "instrument": "meter",
            "duration_sec": int(minutes * 60),
            "recorded_by": "technician",
            "approved_by": "agronomist",
            "test_digest": "d" * 64,
        }
    else:
        evidence |= {
            "kind": "metered_run",
            "run_id": "r",
            "volume_quality": "measured_meter",
            "runtime_minutes": minutes,
            "as_applied_digest": "e" * 64,
        }
    canonical = {
        "tenant_id": TENANT,
        "field_id": "f",
        "season_id": "s",
        "operational_eligible": True,
        "valid_until": (now + timedelta(days=2)).isoformat(),
    }
    recommendation = {
        "should_irrigate": True,
        "target_refill_mm": net,
        "application": {"application_efficiency": efficiency},
    }
    source = build_automatic_source(
        intent=AutomaticIrrigationIntent(
            season_id="s", valid_from=now, valid_until=now + timedelta(hours=24)
        ),
        tenant_id=TENANT,
        field_id="f",
        season_id="s",
        canonical=canonical,
        applied_status="recorded",
        recommendation=recommendation,
        weather={"rain_recent_mm": 0.0},
        et0={"et0_mm": 5.1},
        equipment={
            "application_efficiency": efficiency,
            "irrigated_area_ha": area,
            "valves": [{"valve_id": "v", "device_id": "act", "valves_on_device": 1}],
            "flow_evidence": evidence,
            "soak_evidence": {
                "record_id": "soak-1",
                "field_id": "f",
                "soak_sec": soak,
                "set_by": "agronomist",
                "set_at": (now - timedelta(days=3)).isoformat(),
            },
        },
    )
    value = {"season_id": "s", "recommendation": recommendation, SOURCE_KEY: source}
    return json.loads(json.dumps(value, default=str))


def refusal(value, **changes):
    candidate = {
        "stage": "candidate",
        "decision_type": "irrigation",
        "field_id": "f",
        "decision_value": value,
        **changes,
    }
    return owner.automatic_candidate_refusal(SimpleNamespace(**candidate), TENANT)


def test_whatever_the_platform_seals_the_owner_accepts():
    rng = random.Random(62)
    accepted = by_test = 0
    for _ in range(3000):
        soak = rng.choice([0, 300, 1800])
        inputs = (
            round(rng.uniform(0.1, 90), 3),
            rng.choice([1.0, 0.2, rng.randint(2000, 10000) / 10000]),
            round(10 ** rng.uniform(-2, 3), 2) or 0.01,
            round(rng.uniform(0.5, 500), 3),
            rng.uniform(0.5, 60),
        )
        tested = rng.random() < 0.5
        try:
            value = sealed(*inputs, soak, tested)
        except ValueError as exc:
            named = {"RUN_DOES_NOT_FIT_WINDOW", "automatic_run_too_short"}
            assert str(exc) in named | ({"automatic_valve_flow_unproven"} if tested else set())
            continue
        accepted += 1
        by_test += tested
        assert refusal(value) is None, inputs
        # The same source with any one number nudged is not the same run.
        key = rng.choice(["opening_count", "opening_duration_sec", "target_volume_m3"])
        value[SOURCE_KEY][key] += 1
        # (one opening made two is first a run without the soak it now needs)
        assert refusal(value) in {
            "automatic_irrigation_source_amount_mismatch",
            "automatic_irrigation_source_soak_unproven",
        }
    assert accepted > 500 and by_test > 150


def test_both_arithmetics_give_identical_numbers():
    rng = random.Random(63)
    for _ in range(20_000):
        net = 10 ** rng.uniform(-4, 4)
        efficiency = rng.choice([1.0, 1e-6, rng.random() or 1.0])
        area, flow = 10 ** rng.uniform(-6, 8), 10 ** rng.uniform(-6, 8)
        soak = rng.choice([0, 7, 300])
        there = owner._automatic_run_expected(net, efficiency, area, flow, soak)
        try:
            here = automatic_run_numbers(
                net_depth_mm=net,
                application_efficiency=efficiency,
                irrigated_area_ha=area,
                flow_m3_h=flow,
                soak_sec=soak,
                window_sec=10**40,  # the window is not the question here
            )
        except ValueError as exc:
            assert str(exc) == "automatic_run_too_short" and there is None
            continue
        here.pop("soak_sec")
        assert here == there


def test_the_policy_bridge_cannot_create_an_automatic_run(monkeypatch):
    monkeypatch.setenv("WATER_DEFICIT_AUTO_EXECUTION_ENABLED", "true")
    _, _, candidate = build_candidate(
        tenant_id=TENANT,
        field_id="f",
        season_id="s",
        ledger_date=date(2026, 12, 24),
        entry={"deficit_mm": 51.2, "applied_water_status": "recorded"},
        policy_version="v1",
    )
    assert SOURCE_KEY not in candidate["decision_value"]
    # Were a source added to its candidate, the owner would not store it: it states a net deficit.
    value = sealed(51.2, 0.8, 4.0, 120.0, 30.0, 300)
    bridged = {**candidate["decision_value"], **value}
    assert (
        refusal(bridged, decision_type=candidate["decision_type"])
        == "automatic_run_requires_irrigation_decision"
    )
    # Nor could its policy actor approve one, nor its net-depth plan be made from one.
    assert (
        owner.automatic_approval_refusal(
            value, creator="planner", reviewer="water-deficit-policy", signed=False
        )
        == "automatic_run_needs_a_signed_person"
    )
    plan = SimpleNamespace(
        operation_type="irrigation",
        constraints={"max_irrigation_mm": 51.2},
        required_resources=[{"target_id": "act"}],
        target_zone_ids=[],
        planned_start=None,
        planned_end=None,
    )
    decision = {
        "decision_type": "irrigation",
        "decision_value": value,
        "field_id": "f",
        "tenant_id": TENANT,
    }
    assert (
        owner._plan_operation_violation(decision, plan.operation_type, plan)
        == "automatic_run_needs_automatic_irrigation_plan"
    )
