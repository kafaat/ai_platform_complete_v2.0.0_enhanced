"""AgriAI engine hardening (AI-N01, ADR-0056): bounds, isolation, typed 422, one truth.

Each test names the finding it closes (AGR-01..05). Runs the real FastAPI app with the
deterministic fallback (no pcse); the PCSE path is reached through stubs only where the
readiness/execution agreement needs every combination.
"""

from __future__ import annotations

import asyncio
import importlib.util
import itertools
import json
import logging
import os
import sys
import threading
import time
import types
from datetime import date, timedelta

import pytest

pytestmark = pytest.mark.unit

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
SVC = os.path.join(ROOT, "services", "agriai-engine")
TOKEN = "hardening-token"
HDR = {"x-agent-token": TOKEN}
PARAMS = {
    "base_temp_c": 5.0,
    "max_yield_kg_ha": 8000.0,
    "gdd_to_maturity": 1500.0,
    "water_use_efficiency": 18.0,
    "harvest_index": 0.45,
}
SIM_INPUTS = {
    "weather": {"gdd": 1500.0, "total_rain_mm": 300.0},
    "soil": {"available_water_mm": 100.0},
    "agromanagement": {"irrigation_mm": 100.0},
}
_ENV = (
    "AGRIAI_PRODUCTION_MODE",
    "SIM_PCSE_ENABLED",
    "SIM_PCSE_INTEGRATION_VERIFIED",
    "AGRIAI_STRICT_CONTEXT",
    "AGRIAI_SIMULATION_TIMEOUT_S",
    "AGRIAI_REQUEST_DEADLINE_S",
    "AGRIAI_MAX_CONCURRENT_SIMULATIONS",
)


def _load_main(monkeypatch, **env):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location(
        "agriai_main_hardening", os.path.join(SVC, "main.py")
    )
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)
    return main


@pytest.fixture
def main(monkeypatch):
    return _load_main(monkeypatch)


@pytest.fixture
def client(main):
    return TestClient(main.app)


def _crop(name="wheat"):
    return {"name": name, **PARAMS}


def _candidate(name="wheat", **extra):
    return {"name": name, "crop": _crop(), "price_per_kg": 0.5, "costs": {"seed": 300}, **extra}


def _detail_messages(response):
    return " ".join(str(item.get("msg")) for item in response.json()["detail"])


# ── AGR-01: request bounds ──


@pytest.mark.parametrize("path", ["/v1/plan", "/v1/recommend"])
def test_candidate_cap_rejects_one_over_and_accepts_the_cap(main, client, path):
    at_cap = [_candidate(f"c{i}") for i in range(main.MAX_CANDIDATES)]
    over = at_cap + [_candidate("one_too_many")]
    assert main.MAX_CANDIDATES == 20
    assert (
        client.post(path, json={**SIM_INPUTS, "candidates": at_cap}, headers=HDR).status_code == 200
    )
    r = client.post(path, json={**SIM_INPUTS, "candidates": over}, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"][-1] == "candidates"
    assert "at most 20" in _detail_messages(r)


def _nest(depth):
    node: dict = {"leaf": 1}
    for _ in range(depth - 1):
        node = {"n": node}
    return node


def test_json_bounds_depth_boundary_is_exact(main):
    main._check_json_bounds(_nest(main.MAX_PAYLOAD_DEPTH))
    with pytest.raises(ValueError, match="payload_too_deep"):
        main._check_json_bounds(_nest(main.MAX_PAYLOAD_DEPTH + 1))


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("weather", _nest(13), "payload_too_deep"),
        ("soil", {"x": list(range(1001))}, "container_too_large"),
        ("agromanagement", {"note": "x" * 4097}, "string_too_long"),
        ("agronomic_context", {"k" * 4097: 1}, "key_too_long"),
        ("weather", {f"k{i}": list(range(999)) for i in range(21)}, "payload_too_large"),
        ("weather", {"total_rain_mm": float("nan")}, "non_finite_number"),
    ],
)
def test_free_form_dicts_are_capped_with_a_named_reason(client, field, value, reason):
    body = {"crop": _crop(), **SIM_INPUTS, field: value}
    # Python's json writes NaN literals and Starlette's parser accepts them: send the raw text.
    raw = json.dumps(body, allow_nan=True)
    r = client.post(
        "/v1/simulate", content=raw, headers={**HDR, "content-type": "application/json"}
    )
    assert r.status_code == 422, r.text
    assert reason in _detail_messages(r)
    # The 422 names the bound; it does not echo the oversized (or non-finite) input back.
    assert all(set(e) == {"type", "loc", "msg"} for e in r.json()["detail"])


def test_validation_errors_are_reported_without_input_and_truncated(client):
    body = {"evidence": [{"value": 1}] * 25}  # three missing fields each ⇒ 75 errors
    r = client.post("/v1/recommend", json=body, headers=HDR)
    assert r.status_code == 422, r.text
    data = r.json()
    assert len(data["detail"]) == 20 and data["truncated_errors"] == 55
    assert "input" not in r.text


def test_candidate_crop_costs_and_evidence_values_are_capped(client):
    deep = _nest(13)
    body = {**SIM_INPUTS, "candidates": [_candidate(costs={"seed": deep})]}
    r = client.post("/v1/plan", json=body, headers=HDR)
    assert r.status_code == 422 and "payload_too_deep" in _detail_messages(r)
    ev = {"source": "lab", "kind": "ph", "strength": "lab", "value": deep}
    r = client.post("/v1/recommend", json={"evidence": [ev]}, headers=HDR)
    assert r.status_code == 422 and "payload_too_deep" in _detail_messages(r)
    r = client.post("/v1/recommend", json={"evidence": [{**ev, "value": 1}] * 201}, headers=HDR)
    assert r.status_code == 422 and "at most 200" in _detail_messages(r)


def _daily(n):
    return [{"tmax": 25.0, "tmin": 10.0} for _ in range(n)]


@pytest.mark.parametrize(
    "weather_extra,management_extra,reason",
    [
        ({"daily": _daily(732)}, {}, "weather.daily"),
        ({}, {"max_duration_days": 732}, "agromanagement.max_duration_days"),
        (
            {},
            {"planting_date": "2026-01-01", "harvest_date": "2028-01-03"},
            "agromanagement.planting_date..harvest_date",
        ),
    ],
)
def test_simulation_horizon_is_capped(client, weather_extra, management_extra, reason):
    body = {
        "crop": _crop(),
        "weather": {**SIM_INPUTS["weather"], **weather_extra},
        "soil": SIM_INPUTS["soil"],
        "agromanagement": {**SIM_INPUTS["agromanagement"], **management_extra},
    }
    r = client.post("/v1/simulate", json=body, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {
        "error": "simulation_horizon_exceeded",
        "reason": reason,
        "max_days": 731,
    }


def test_horizon_at_the_cap_still_simulates(client):
    body = {"crop": _crop(), **SIM_INPUTS, "weather": {"daily": _daily(731), "total_rain_mm": 1}}
    assert client.post("/v1/simulate", json=body, headers=HDR).status_code == 200


def test_horizon_applies_after_agronomic_context_normalisation(client):
    day = {"tmin": 10, "tmax": 25, "rain_mm": 0, "solar_radiation_mj_m2": 20, "wind_m_s": 2}
    daily = [{"date": f"d{i}", **day} for i in range(732)]
    body = {"crop": _crop(), "agronomic_context": {"weather_snapshot": {"daily": daily}}}
    r = client.post("/v1/simulate", json=body, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "simulation_horizon_exceeded"


# ── AGR-01: every ValueError path is a typed 422, never a bare 500 ──


@pytest.mark.parametrize(
    "context,reason_prefix",
    [
        ({"crop_card": {"version": "1"}}, "crop_card_missing:"),
        (
            {
                "soil_profile": {
                    "soil_profile_id": "s",
                    "field_capacity": 0.1,
                    "wilting_point": 0.3,
                    "rootable_depth_cm": 50,
                    "bulk_density": 1.3,
                }
            },
            "soil_hydraulics_invalid",
        ),
        ({"weather_snapshot": {"daily": [{"date": "2026-01-01"}]}}, "weather_day_missing:0:"),
        ({"weather_snapshot": {"daily": ["x"]}}, "weather_day_invalid:0"),
        ({"irrigation_profile": {"application_efficiency": 2}}, "irrigation_efficiency_invalid"),
        (
            {
                "soil_profile": {
                    "soil_profile_id": "s",
                    "field_capacity": "abc",
                    "wilting_point": 0.1,
                    "rootable_depth_cm": 50,
                    "bulk_density": 1.3,
                }
            },
            "soil_profile_invalid:field_capacity",
        ),
    ],
)
@pytest.mark.parametrize("path", ["/v1/simulate", "/v1/plan", "/v1/recommend"])
def test_context_value_errors_are_typed_422(client, path, context, reason_prefix):
    body = {"crop": _crop(), **SIM_INPUTS, "agronomic_context": context}
    if path != "/v1/simulate":
        body = {**SIM_INPUTS, "agronomic_context": context, "candidates": [_candidate()]}
    r = client.post(path, json=body, headers=HDR)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "inputs_invalid" and detail["stage"] == "agronomic_context"
    assert detail["reason"].startswith(reason_prefix), detail


def test_context_shape_errors_are_typed_422_without_internal_text(client):
    body = {"crop": _crop(), **SIM_INPUTS, "agronomic_context": {"vegetation_snapshot": "x"}}
    r = client.post("/v1/simulate", json=body, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {
        "error": "inputs_invalid",
        "stage": "agronomic_context",
        "reason": "malformed_agronomic_context",
    }


@pytest.mark.parametrize("path", ["/v1/plan", "/v1/recommend"])
def test_unknown_evidence_strength_is_typed_422(client, path):
    ev = {"source": "x", "kind": "ph", "strength": "rumour", "value": 7}
    body = {**SIM_INPUTS, "evidence": [ev], "candidates": [_candidate()]}
    r = client.post(path, json=body, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["stage"] == "evidence"


def test_input_stage_keeps_simulation_mappings_separate(main, client, monkeypatch):
    """SimulationInputError stays 422 by its code, RuntimeError stays 503 (not inputs_invalid)."""

    def _reject(**_kw):
        raise main.wa.SimulationInputError("weather_day_missing", "vapour_pressure")

    monkeypatch.setattr(main.wa, "simulate", _reject)
    r = client.post("/v1/simulate", json={"crop": _crop(), **SIM_INPUTS}, headers=HDR)
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "simulation_inputs_invalid"

    def _down(**_kw):
        raise RuntimeError("pcse_simulation_failed")

    monkeypatch.setattr(main.wa, "simulate", _down)
    r = client.post("/v1/simulate", json={"crop": _crop(), **SIM_INPUTS}, headers=HDR)
    assert r.status_code == 503
    assert r.json()["detail"] == {
        "error": "simulation_unavailable",
        "reason": "pcse_simulation_failed",
    }


# ── AGR-02: isolation, timeouts, concurrency ──


class _Gate:
    """A stub simulation that blocks until released, recording peak concurrency."""

    def __init__(self, main):
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.started = 0
        self._real = main.wa.simulate

    def __call__(self, **kw):
        with self.lock:
            self.active += 1
            self.started += 1
            self.peak = max(self.peak, self.active)
        try:
            self.release.wait(timeout=5)
            return self._real(**kw)
        finally:
            with self.lock:
                self.active -= 1


def _wait_idle(gate, timeout=5.0):
    end = time.monotonic() + timeout
    while gate.active and time.monotonic() < end:
        time.sleep(0.01)
    assert gate.active == 0


@pytest.mark.parametrize("path", ["/v1/plan", "/v1/recommend", "/v1/simulate"])
def test_simulation_timeout_is_504_with_no_partial_result(main, client, monkeypatch, path):
    gate = _Gate(main)
    monkeypatch.setattr(main.wa, "simulate", gate)
    monkeypatch.setattr(main, "SIMULATION_TIMEOUT_S", 0.2)
    body = {**SIM_INPUTS, "candidates": [_candidate()]}
    if path == "/v1/simulate":
        body = {"crop": _crop(), **SIM_INPUTS}
    try:
        started = time.monotonic()
        r = client.post(path, json=body, headers=HDR)
        assert time.monotonic() - started < 3, "the request must not wait for the simulation"
        assert r.status_code == 504, r.text
        payload = r.json()
        assert payload["detail"]["error"] == "simulation_timeout"
        assert payload["detail"]["reason"] == "simulation_timeout_exceeded"
        assert set(payload) == {"detail"}  # no plan, no recommendation, no yield
    finally:
        gate.release.set()
        _wait_idle(gate)


def test_request_deadline_cancels_the_whole_plan(main, client, monkeypatch):
    """Two candidates, the second overruns the request deadline ⇒ 504; the first is not returned."""
    calls = []
    real = main.wa.simulate

    def _slow(**kw):
        calls.append(kw["crop"]["name"])
        time.sleep(0.25)
        return real(**kw)

    monkeypatch.setattr(main.wa, "simulate", _slow)
    monkeypatch.setattr(main, "REQUEST_DEADLINE_S", 0.4)
    cands = [_candidate("a"), _candidate("b")]
    r = client.post("/v1/recommend", json={**SIM_INPUTS, "candidates": cands}, headers=HDR)
    assert r.status_code == 504, r.text
    assert r.json()["detail"]["reason"] == "request_deadline_exceeded"
    assert "recommendation" not in r.json() and "plan" not in r.json()
    assert calls == ["wheat", "wheat"]  # both started; the plan from the first is discarded
    time.sleep(0.3)


def test_concurrent_simulations_are_bounded_and_the_loop_stays_responsive(monkeypatch):
    main = _load_main(monkeypatch, AGRIAI_MAX_CONCURRENT_SIMULATIONS="2")
    gate = _Gate(main)
    monkeypatch.setattr(main.wa, "simulate", gate)
    body = {"crop": _crop(), **SIM_INPUTS}

    async def scenario():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://agriai") as ac:
            sims = [
                asyncio.create_task(ac.post("/v1/simulate", json=body, headers=HDR))
                for _ in range(5)
            ]

            async def _two_started():
                while gate.started < 2:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(_two_started(), timeout=5)
            # Two simulations hold both slots and block their threads: the loop still answers.
            t0 = time.monotonic()
            health = await ac.get("/healthz")
            health_latency = time.monotonic() - t0
            await asyncio.sleep(0.1)
            started_while_blocked = gate.started
            gate.release.set()
            return await asyncio.gather(*sims), health, health_latency, started_while_blocked

    try:
        results, health, latency, started_while_blocked = asyncio.run(scenario())
    finally:
        gate.release.set()
        _wait_idle(gate)
    assert health.status_code == 200 and latency < 1.0
    assert started_while_blocked == 2, "a third simulation started while both slots were held"
    assert [r.status_code for r in results] == [200] * 5
    assert gate.peak == 2


def test_timed_out_thread_keeps_its_slot_until_it_finishes(monkeypatch):
    """The slot is freed when the thread ends, not when the request gives up on it."""
    main = _load_main(monkeypatch, AGRIAI_MAX_CONCURRENT_SIMULATIONS="1")
    gate = _Gate(main)
    monkeypatch.setattr(main.wa, "simulate", gate)
    monkeypatch.setattr(main, "SIMULATION_TIMEOUT_S", 0.1)
    # Long enough to read the body on a busy machine (0.4 s was not), shorter than the gate's 5 s.
    monkeypatch.setattr(main, "REQUEST_DEADLINE_S", 2.0)
    client = TestClient(main.app)
    body = {"crop": _crop(), **SIM_INPUTS}
    try:
        first = client.post("/v1/simulate", json=body, headers=HDR)
        assert first.status_code == 504
        assert gate.active == 1  # the abandoned thread still runs
        # Known limit (ADR-0056 §3): readiness describes the engine, not its free slots.
        assert client.get("/readyz").status_code == 200
        second = client.post("/v1/simulate", json=body, headers=HDR)
        assert second.status_code == 503, second.text
        assert second.json()["detail"]["error"] == "simulation_capacity_exhausted"
        assert second.headers.get("retry-after") == "1"
        assert gate.started == 1, "no second simulation may start beside the abandoned one"
    finally:
        gate.release.set()
        _wait_idle(gate)
    third = client.post("/v1/simulate", json=body, headers=HDR)
    assert third.status_code == 200, third.text


@pytest.mark.parametrize(
    "env",
    [
        {"AGRIAI_SIMULATION_TIMEOUT_S": "soon"},
        {"AGRIAI_REQUEST_DEADLINE_S": "0"},
        {"AGRIAI_MAX_CONCURRENT_SIMULATIONS": "999"},
        {"AGRIAI_SIMULATION_TIMEOUT_S": "nan"},
        {"AGRIAI_MAX_CONCURRENT_SIMULATIONS": "2.5"},
    ],
)
def test_invalid_runtime_limits_fail_at_startup(monkeypatch, env):
    with pytest.raises(RuntimeError, match="must be"):
        _load_main(monkeypatch, **env)


# ── AGR-03: one readiness/execution truth ──


def _pcse_stub(monkeypatch, main, available):
    wa = main.wa
    monkeypatch.setattr(wa, "_PCSE_AVAILABLE", available)
    monkeypatch.setattr(wa, "_PCSE_IMPORT_ERROR", None)
    monkeypatch.setattr(wa, "_load_pcse", lambda: types.SimpleNamespace(version="stub"))
    monkeypatch.setattr(wa.pcse_inputs, "build_run_inputs", lambda *a, **k: object())
    monkeypatch.setattr(
        wa,
        "_pcse_run",
        lambda ns, plan: {
            "yield_kg_ha": 4000.0,
            "biomass": 9000.0,
            "water_use": 300.0,
            "stages": [],
            "provenance": "pcse_wofost_uncalibrated",
        },
    )


def _complete_context():
    at = "2026-12-01T00:00:00Z"
    return {
        "decision_at": "2026-12-01T01:00:00Z",
        **{k: k for k in ("field_id", "season_id", "crop_id", "cultivar_id", "growth_stage")},
        "soil_profile": {"source_id": "s", "data_available_at": at, "available_water_mm": 100.0},
        "irrigation_profile": {"source_id": "i", "season_applied_mm": 100.0},
        "weather_snapshot": {
            "source_id": "w",
            "data_available_at": at,
            "gdd": 1500.0,
            "total_rain_mm": 300.0,
        },
        "climate_profile": {"source_id": "c"},
        "water_quality_snapshot": {"source_id": "q", "data_available_at": at},
        "vegetation_snapshot": {
            "snapshot_hash": "v",
            "data_available_at": at,
            "quality_gate": {"executable": True},
        },
        "history_snapshot": {"snapshot_hash": "h", "data_available_at": at},
        "feature_manifest": {"id": "m", "version": "1", "features": ["ndvi"]},
    }


def _usable_evidence():
    return {
        "source": "lab",
        "kind": "ph",
        "strength": "lab",
        "value": 7,
        "confidence": 0.9,
        "observed_at": "2026-11-30T00:00:00Z",
    }


def _numeric_blocks(path, data):
    """Every object of a response that carries an engine-derived number."""
    if path == "/v1/simulate":
        return [data]
    if path == "/v1/plan":
        return [data, *data["ranked"], *data["insufficient"]]
    plan = data["plan"]
    return [data, data["recommendation"], plan, *plan["ranked"], *plan["insufficient"]]


@pytest.mark.parametrize(
    "production,enabled,verified,available",
    list(itertools.product([False, True], repeat=4)),
)
def test_readyz_and_simulate_agree_in_every_mode(
    monkeypatch, production, enabled, verified, available
):
    main = _load_main(monkeypatch)
    _pcse_stub(monkeypatch, main, available)
    monkeypatch.setenv("AGRIAI_PRODUCTION_MODE", "1" if production else "0")
    monkeypatch.setenv("SIM_PCSE_ENABLED", "1" if enabled else "0")
    monkeypatch.setenv("SIM_PCSE_INTEGRATION_VERIFIED", "1" if verified else "0")
    client = TestClient(main.app)
    ready = client.get("/readyz")
    readiness = ready.json()
    assert ready.status_code in (200, 503)
    priced, unpriced = _candidate("a"), _candidate("b", price_per_kg=None)
    bodies = {
        "/v1/simulate": {"crop": _crop(), **SIM_INPUTS},
        "/v1/plan": {**SIM_INPUTS, "candidates": [priced, unpriced]},
        "/v1/recommend": {
            "agronomic_context": _complete_context(),
            "evidence": [_usable_evidence()],
            "candidates": [priced, unpriced],
        },
    }
    for path, body in bodies.items():
        r = client.post(path, json=body, headers=HDR)
        if ready.status_code == 503:
            assert r.status_code == 503, (path, r.text)
            assert r.json()["detail"]["reason"] == readiness["execution_refusal"]
            continue
        assert r.status_code == 200, (path, r.text)
        blocks = _numeric_blocks(path, r.json())
        assert len(blocks) == {"/v1/simulate": 1, "/v1/plan": 3, "/v1/recommend": 5}[path]
        for block in blocks:
            assert block["execution_mode"] == readiness["execution_mode"], (path, block)
            assert block["integration_verified"] is (block["execution_mode"] == "pcse_verified")
            assert block["provenance"] == (
                "deterministic_fallback" if not enabled else "pcse_wofost_uncalibrated"
            )
    # Replay runs no simulation in any mode, and takes no label from what the caller supplied.
    claimed = {"candidates": [{"yield_kg_ha": 1, "integration_verified": True}]}
    replay = client.post(
        "/v1/replay/verify", json={"inputs": claimed, "prior_hash": "0"}, headers=HDR
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["execution_mode"] == "not_executed"
    assert replay.json()["integration_verified"] is False
    assert replay.json()["provenance"] is None
    # Production serves only the verified scientific path.
    if production:
        assert (ready.status_code == 200) is (enabled and verified and available)


def test_production_refuses_unverified_pcse(monkeypatch):
    """AGR-03 witness: flag on + pcse present + not verified in production ⇒ no execution."""
    main = _load_main(monkeypatch)
    _pcse_stub(monkeypatch, main, True)
    monkeypatch.setenv("AGRIAI_PRODUCTION_MODE", "1")
    monkeypatch.setenv("SIM_PCSE_ENABLED", "1")
    with pytest.raises(RuntimeError, match="pcse_integration_unverified"):
        main.wa.simulate(crop=_crop(), **SIM_INPUTS)
    monkeypatch.setenv("AGRIAI_PRODUCTION_MODE", "0")
    out = main.wa.simulate(crop=_crop(), **SIM_INPUTS)
    assert out["execution_mode"] == "pcse_unverified_development"
    assert out["integration_verified"] is False


# ── AGR-04: one version source ──


def test_one_version_source(main, client):
    rp = main.rp
    assert main.VERSION == rp.SERVICE_VERSION
    assert rp.ENGINE_VERSION == f"agriai-engine/{main.VERSION}"
    assert main.app.version == main.VERSION
    assert client.get("/healthz").json()["version"] == main.VERSION
    sim = client.post("/v1/simulate", json={"crop": _crop(), **SIM_INPUTS}, headers=HDR).json()
    assert sim["engine_version"] == rp.ENGINE_VERSION


# ── AGR-05: honest replay and comparable outputs ──


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/simulate", {"crop": _crop(), **SIM_INPUTS}),
        ("/v1/plan", {**SIM_INPUTS, "candidates": [_candidate()]}),
        ("/v1/recommend", {**SIM_INPUTS, "candidates": [_candidate()]}),
    ],
)
def test_responses_carry_engine_version_and_a_recomputable_output_hash(main, client, path, body):
    r = client.post(path, json=body, headers=HDR)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["engine_version"] == main.rp.ENGINE_VERSION
    assert data["output_hash"] == main.rp.compute_output_hash(data)
    # A stored response that was altered no longer matches the hash the engine returned.
    tampered = {**data, "engine_version": "agriai-engine/0.0.0"}
    assert main.rp.compute_output_hash(tampered) != data["output_hash"]
    # Same inputs ⇒ same output hash (deterministic fallback).
    assert client.post(path, json=body, headers=HDR).json()["output_hash"] == data["output_hash"]


def test_replay_verify_says_it_does_not_prove_a_prior_output(main, client):
    inputs = {"a": 1}
    h = main.rp.compute_replay_hash(inputs)
    ok = client.post("/v1/replay/verify", json={"inputs": inputs, "prior_hash": h}, headers=HDR)
    data = ok.json()
    assert data["verified"] is True
    assert data["check"] == "input_hash_recomputation"
    assert data["proves_prior_output"] is False
    assert data["engine_version"] == data["current_engine_version"] == main.rp.ENGINE_VERSION
    bad = {"inputs": inputs, "prior_hash": "0" * 64}
    assert client.post("/v1/replay/verify", json=bad, headers=HDR).json()["verified"] is False
    old = {"inputs": inputs, "prior_hash": h, "engine_version": "agriai-engine/9.1.0"}
    stale = client.post("/v1/replay/verify", json=old, headers=HDR).json()
    assert stale["verified"] is False and stale["engine_version"] == "agriai-engine/9.1.0"


@pytest.mark.parametrize("order", list(itertools.permutations(["verified", "dev", "fallback"])))
def test_a_mix_is_labelled_like_its_weakest_candidate(main, client, monkeypatch, order):
    labels = {
        "verified": ("pcse_verified", True, "pcse_wofost_uncalibrated"),
        "dev": ("pcse_unverified_development", False, "pcse_wofost_uncalibrated"),
        "fallback": ("deterministic_fallback_development", False, "deterministic_fallback"),
    }
    real = main.wa.simulate

    def _mixed(**kw):
        mode, verified, provenance = labels[kw["crop"]["name"]]
        return {
            **real(**kw),
            "execution_mode": mode,
            "integration_verified": verified,
            "provenance": provenance,
        }

    monkeypatch.setattr(main.wa, "simulate", _mixed)
    cands = [_candidate(n, crop=_crop(n), price_per_kg=0.1 * (i + 1)) for i, n in enumerate(order)]
    body = {"candidates": cands, "agronomic_context": _complete_context()}
    data = client.post("/v1/plan", json=body, headers=HDR).json()
    assert {r["name"]: r["execution_mode"] for r in data["ranked"]} == {
        name: mode for name, (mode, _, _) in labels.items()
    }
    body["evidence"] = [_usable_evidence()]
    rec = client.post("/v1/recommend", json=body, headers=HDR).json()
    for block in (data, rec, rec["plan"], rec["recommendation"]):
        assert block["execution_mode"] == "deterministic_fallback_development"
        assert block["provenance"] == "deterministic_fallback"
        assert block["integration_verified"] is False


def test_unknown_or_missing_labels_are_the_weakest(main):
    good = {"execution_mode": "pcse_verified", "integration_verified": True, "provenance": "p"}
    assert main.wa.weakest_execution([good, good]) == good
    for odd in ({}, {**good, "execution_mode": "made_up", "integration_verified": False}):
        worst = main.wa.weakest_execution([good, odd])
        assert worst["execution_mode"] == odd.get("execution_mode")
        assert worst["integration_verified"] is False


def test_a_plan_without_candidates_claims_no_execution(client):
    data = client.post("/v1/plan", json=SIM_INPUTS, headers=HDR).json()
    assert data["ranked"] == [] and data["best"] is None
    assert data["execution_mode"] == "not_executed" and data["integration_verified"] is False


# ── Request guard: token, then bytes, then values, before FastAPI touches the body ──

POST_PATHS = ("/v1/recommend", "/v1/simulate", "/v1/plan", "/v1/replay/verify")


def _drive(app, path, chunks, headers=(), receive=None):
    """One raw ASGI request. Returns (status, json body, body messages the app asked for)."""
    pulled = 0
    sent = []
    pending = list(chunks)

    async def _receive():
        nonlocal pulled
        pulled += 1
        if not pending:
            return {"type": "http.disconnect"}
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    async def _send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json"), *headers],
        "client": ("127.0.0.1", 1),
        "server": ("agriai", 80),
    }
    asyncio.run(app(scope, receive or _receive, _send))
    body = b"".join(m.get("body", b"") for m in sent[1:])
    return sent[0]["status"], json.loads(body), pulled


AUTH = (b"x-agent-token", TOKEN.encode())


@pytest.mark.parametrize("path", POST_PATHS)
@pytest.mark.parametrize("token", [None, b"wrong", b"\xff\xfe"])
def test_the_token_is_checked_before_the_body_is_read(main, path, token):
    headers = [] if token is None else [(b"x-agent-token", token)]
    status, _, pulled = _drive(main.app, path, [b"x" * 1000] * 10, headers)
    assert (status, pulled) == (401, 0)
    main.AGENT_TOKEN = ""
    status, _, pulled = _drive(main.app, path, [b"{}"], [AUTH])
    assert (status, pulled) == (503, 0)


@pytest.mark.parametrize("name", ["recommend", "simulate", "plan", "replay_verify"])
def test_each_handler_also_checks_the_token_itself(main, name):
    """Behind the route guard: a handler reached any other way still refuses."""
    model = {
        "recommend": main.RecommendRequest(),
        "simulate": main.SimulateRequest(),
        "plan": main.PlanRequest(),
        "replay_verify": main.ReplayVerifyRequest(prior_hash="x"),
    }[name]
    with pytest.raises(fastapi.HTTPException) as err:
        asyncio.run(getattr(main, name)(model, x_agent_token="wrong"))
    assert err.value.status_code == 401


def test_every_route_with_a_body_is_guarded(main):
    from fastapi.routing import APIRoute

    with_body = [r for r in main.app.routes if isinstance(r, APIRoute) and r.body_field]
    assert sorted(r.path for r in with_body) == sorted(POST_PATHS)
    assert all(isinstance(r, main.app.router.route_class) for r in with_body)
    assert main.app.router.route_class is not APIRoute


def test_a_declared_oversized_body_is_refused_unread(main):
    length = (b"content-length", str(main.rg.MAX_REQUEST_BODY_BYTES + 1).encode())
    status, body, pulled = _drive(main.app, "/v1/simulate", [b"{}"], [AUTH, length])
    assert (status, pulled) == (413, 0)
    assert body["detail"] == {
        "error": "request_body_too_large",
        "max_bytes": main.rg.MAX_REQUEST_BODY_BYTES,
    }


@pytest.mark.parametrize("headers", [(), ((b"content-length", b"10"),)])
def test_an_undeclared_or_understated_body_is_cut_at_the_cap(main, headers):
    chunk = b" " * 65536
    fit = main.rg.MAX_REQUEST_BODY_BYTES // len(chunk)
    status, body, pulled = _drive(main.app, "/v1/plan", [chunk] * 1000, [AUTH, *headers])
    assert status == 413 and body["detail"]["error"] == "request_body_too_large"
    assert pulled == fit + 1, "reading must stop at the first chunk over the cap"


def test_the_byte_cap_is_exact(main):
    raw = json.dumps({"crop": _crop(), **SIM_INPUTS}).encode()
    at_cap = raw + b" " * (main.rg.MAX_REQUEST_BODY_BYTES - len(raw))
    assert _drive(main.app, "/v1/simulate", [at_cap], [AUTH])[0] == 200
    assert _drive(main.app, "/v1/simulate", [at_cap + b" "], [AUTH])[0] == 413


def test_a_stalled_or_dropped_body_is_named(main, monkeypatch):
    async def _never():
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "REQUEST_DEADLINE_S", 0.05)
    status, body, _ = _drive(main.app, "/v1/plan", [], [AUTH], receive=_never)
    assert (status, body["detail"]) == (408, {"error": "request_body_timeout"})
    status, body, _ = _drive(main.app, "/v1/plan", [], [AUTH])
    assert (status, body["detail"]) == (400, {"error": "request_body_incomplete"})


def test_values_are_counted_across_the_request_including_unknown_fields(main, client):
    base = {"crop": _crop(), **SIM_INPUTS}

    def _values(node):
        kids = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
        return 1 + sum(_values(k) for k in kids)

    room = main.rg.MAX_REQUEST_VALUES - _values(base) - 1
    at_cap = {**base, "no_such_field": [0] * room}
    assert _values(at_cap) == main.rg.MAX_REQUEST_VALUES
    assert client.post("/v1/simulate", json=at_cap, headers=HDR).status_code == 200
    over = {**base, "no_such_field": [0] * (room + 1)}
    r = client.post("/v1/simulate", json=over, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {
        "error": "request_too_many_values",
        "max_values": main.rg.MAX_REQUEST_VALUES,
    }
    # Each evidence item is inside its own caps; together they are not.
    ev = {"source": "s", "kind": "k", "strength": "lab", "value": [0] * 900}
    r = client.post("/v1/recommend", json={"evidence": [ev] * 30}, headers=HDR)
    assert r.json()["detail"]["error"] == "request_too_many_values"


@pytest.mark.parametrize(
    "raw,error",
    [
        (b'{"zzz":' + b"[" * 33 + b"]" * 33 + b"}", "request_too_deep"),
        (b"[" * 100_000, "request_json_unreadable"),
        (b'{"weather":{"gdd":' + b"9" * 5000 + b"}}", "request_json_unreadable"),
        (b'{"crop":"\xff"}', "request_json_unreadable"),
    ],
    ids=["too_deep", "parser_recursion", "digits", "not_utf8"],
)
def test_unreadable_json_is_a_named_422(client, raw, error):
    r = client.post(
        "/v1/simulate", content=raw, headers={**HDR, "content-type": "application/json"}
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == error


def test_malformed_and_null_json_keep_the_validation_shape(client):
    headers = {**HDR, "content-type": "application/json"}
    r = client.post("/v1/simulate", content=b'{"crop":', headers=headers)
    assert r.status_code == 422 and r.json()["detail"][0]["type"] == "json_invalid"
    r = client.post("/v1/simulate", content=b"null", headers=headers)
    assert r.status_code == 422 and r.json()["detail"][0]["type"] == "missing"


def test_input_work_runs_outside_the_event_loop(main, client, monkeypatch):
    """Counting, model validation, normalisation, hashing and rendering are all off the loop."""
    threads = {}

    def _spy(owner, name):
        real = getattr(owner, name)

        def _wrapped(*a, **kw):
            threads.setdefault(name, set()).add(threading.current_thread().name.split("_")[0])
            return real(*a, **kw)

        monkeypatch.setattr(owner, name, _wrapped)

    _spy(main.rg, "_check_request_values")
    _spy(main, "_check_text")  # called by the model validators
    _spy(main.ac, "validate_context")
    _spy(main.ac, "normalized_engine_inputs")
    _spy(main.eb, "bundle_hash")
    _spy(main.pp, "plan_profit")
    _spy(main.rp, "compute_replay_hash")
    _spy(main.rp, "compute_output_hash")
    _spy(main, "JSONResponse")
    body = {
        "agronomic_context": _complete_context(),
        "candidates": [_candidate()],
        "evidence": [_usable_evidence()],
    }
    assert client.post("/v1/recommend", json=body, headers=HDR).status_code == 200
    assert client.post("/v1/plan", json=body, headers=HDR).status_code == 200
    replay = {"inputs": {"a": "b"}, "prior_hash": "x"}
    assert client.post("/v1/replay/verify", json=replay, headers=HDR).status_code == 200
    assert threads == dict.fromkeys(threads, {"agriai-inputs"}) and len(threads) == 9


def test_input_work_respects_the_request_deadline(main, client, monkeypatch):
    release = threading.Event()
    real = main.ac.validate_context
    monkeypatch.setattr(
        main.ac, "validate_context", lambda *a, **k: (release.wait(5), real(*a, **k))[1]
    )
    monkeypatch.setattr(main, "REQUEST_DEADLINE_S", 0.2)
    try:
        r = client.post("/v1/plan", json=SIM_INPUTS, headers=HDR)
    finally:
        release.set()
    assert r.status_code == 504, r.text
    assert r.json()["detail"] == {
        "error": "request_timeout",
        "reason": "request_deadline_exceeded",
    }


def test_one_deadline_covers_the_body_and_the_simulation(main, client, monkeypatch):
    seen = []
    read_body, run_simulation = main.rg.read_body, main._run_simulation

    async def _read(request, deadline):
        seen.append(deadline)
        return await read_body(request, deadline)

    async def _run(*args, deadline):
        seen.append(deadline)
        return await run_simulation(*args, deadline=deadline)

    monkeypatch.setattr(main.rg, "read_body", _read)
    monkeypatch.setattr(main, "_run_simulation", _run)
    for _ in range(2):  # and a second request on the same loop gets its own
        body = {"crop": _crop(), **SIM_INPUTS}
        assert client.post("/v1/simulate", json=body, headers=HDR).status_code == 200
    assert seen[0] == seen[1] and seen[2] == seen[3] and seen[0] < seen[2]


def test_real_and_densest_legitimate_requests_fit_the_caps(main, client):
    """The margins the caps were chosen for: the supervisor's season, and the contract's limit."""
    caps = main.rg.MAX_REQUEST_BODY_BYTES, main.rg.MAX_REQUEST_VALUES, main.rg.MAX_REQUEST_DEPTH
    assert caps == (1024 * 1024, 25_000, 32)

    def _days(n, keys):
        start = date(2025, 1, 1)
        return [
            {
                "date": (start + timedelta(days=i)).isoformat(),
                **{k: round(3.123456789 + i / 7, 9) for k in keys},
            }
            for i in range(n)
        ]

    # Every key server_facts.weather_from_view can emit, for its longest window.
    supervisor_keys = ("tmax", "tmin", "rain_mm", "et0_mm", "solar_radiation_mj_m2", "wind_10m_m_s")
    source = open(
        os.path.join(ROOT, "services", "supervisor-agent", "server_facts.py"), encoding="utf-8"
    ).read()
    assert "WEATHER_WINDOW_MAX_DAYS = 366" in source
    real = {"weather": {"daily": _days(366, supervisor_keys), "total_rain_mm": 1.0}}
    real = {"crop": _crop(), **real, "soil": {}, "agromanagement": {}, "agronomic_context": {}}
    assert len(json.dumps(real)) * 10 < main.rg.MAX_REQUEST_BODY_BYTES
    assert client.post("/v1/simulate", json=real, headers=HDR).status_code == 200

    required = ("tmin", "tmax", "rain_mm", "solar_radiation_mj_m2", "wind_m_s")
    snapshot = {"daily": _days(731, (*required, *(f"v{i}" for i in range(6))))}
    dense = {
        "weather": snapshot,
        "soil": SIM_INPUTS["soil"],
        "agronomic_context": {"weather_snapshot": snapshot},
        "candidates": [_candidate(f"c{i}") for i in range(20)],
    }
    assert len(json.dumps(dense)) * 2 < main.rg.MAX_REQUEST_BODY_BYTES
    r = client.post("/v1/recommend", json=dense, headers=HDR)
    assert r.status_code == 200, r.text[:300]


# ── Per-field bounds on every endpoint that takes the field ──


@pytest.mark.parametrize(
    "value,reason",
    [
        (_nest(13), "payload_too_deep"),
        ({"x": [0] * 1001}, "container_too_large"),
        ({"x": "y" * 4097}, "string_too_long"),
        ({"x": float("inf")}, "non_finite_number"),
        ({"x": 10**400}, "number_out_of_range"),
        ({"x": "\ud800"}, "text_not_utf8"),
        ({"x": {"\ud800": 1}}, "text_not_utf8"),
    ],
)
def test_replay_inputs_are_bounded(client, value, reason):
    raw = json.dumps({"inputs": value, "prior_hash": "x"})
    headers = {**HDR, "content-type": "application/json"}
    r = client.post("/v1/replay/verify", content=raw, headers=headers)
    assert r.status_code == 422, r.text
    assert reason in _detail_messages(r)


@pytest.mark.parametrize("path", ["/v1/plan", "/v1/recommend"])
def test_evidence_item_cap_is_exact(main, client, path):
    ev = {"source": "x", "kind": "ph", "strength": "lab", "value": 7}
    assert main.MAX_EVIDENCE_ITEMS == 200
    ok = client.post(path, json={**SIM_INPUTS, "evidence": [ev] * 200}, headers=HDR)
    assert "at most" not in ok.text
    over = client.post(path, json={**SIM_INPUTS, "evidence": [ev] * 201}, headers=HDR)
    assert over.status_code == 422 and "at most 200" in _detail_messages(over)


@pytest.mark.parametrize(
    "path,place",
    [
        ("/v1/recommend", lambda n: {"field_id": n}),
        ("/v1/recommend", lambda n: {"crop": n}),
        ("/v1/plan", lambda n: {"candidates": [{**_candidate(), "name": n}]}),
        *(
            (
                "/v1/plan",
                lambda n, k=k: {
                    "evidence": [{"source": "s", "kind": "k", "strength": "lab", k: n}]
                },
            )
            for k in ("source", "kind", "unit", "observed_at", "strength")
        ),
        ("/v1/replay/verify", lambda n: {"prior_hash": n}),
        ("/v1/replay/verify", lambda n: {"prior_hash": "x", "engine_version": n}),
    ],
)
def test_names_are_capped_at_128_characters(client, path, place):
    at_cap = client.post(path, json=place("n" * 128), headers=HDR)
    assert "at most 128 characters" not in at_cap.text
    over = client.post(path, json=place("n" * 129), headers=HDR)
    assert over.status_code == 422, over.text
    assert "at most 128 characters" in _detail_messages(over)


# ── Inputs that used to be a bare 500, or a wrong label ──


@pytest.mark.parametrize("snapshot", [{"indices": {"ndvi": 0.5}}, {"indices": [1]}])
def test_malformed_vegetation_indices_are_422(client, snapshot):
    body = {**SIM_INPUTS, "agronomic_context": {"vegetation_snapshot": snapshot}}
    r = client.post("/v1/recommend", json=body, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["reason"] == "malformed_vegetation_snapshot"


@pytest.mark.parametrize("stamp", ["0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59"])
@pytest.mark.parametrize("path", ["/v1/simulate", "/v1/plan", "/v1/recommend"])
def test_timestamps_without_a_utc_instant_are_422(client, path, stamp):
    for context in ({"decision_at": stamp}, {"soil_profile": {"observed_at": stamp}}):
        r = client.post(path, json={**SIM_INPUTS, "agronomic_context": context}, headers=HDR)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["reason"] == "timestamp_out_of_range"


@pytest.mark.parametrize(
    "patch",
    [
        {"weather": {"gdd": 10**400}},
        {"soil": {"available_water_mm": 10**400}},
        {"candidates": [{**_candidate(), "costs": {"seed": 10**400}}]},
        {"candidates": [{**_candidate(), "crop": {**_crop(), "max_yield_kg_ha": 10**400}}]},
        {"candidates": [{**_candidate(), "price_per_kg": 10**400}]},
        {"evidence": [{"source": "s", "kind": "k", "strength": "lab", "value": -(10**400)}]},
    ],
)
def test_integers_beyond_a_float_are_422(client, patch):
    body = {**SIM_INPUTS, "candidates": [_candidate()], **patch}
    assert client.post("/v1/plan", json=body, headers=HDR).status_code == 422


def test_the_largest_float_sized_integer_is_accepted(main):
    main._check_json_bounds([2**1023 - 1, -(2**1023 - 1), True])
    with pytest.raises(ValueError, match="number_out_of_range"):
        main._check_json_bounds(2**1023)


@pytest.mark.parametrize(
    "costs,crop", [({"\ud800": 1.0}, _crop()), ({"seed": 1.0}, {**_crop(), "note": "\ud800"})]
)
def test_text_that_is_not_utf8_is_the_callers_422(client, costs, crop):
    """A lone surrogate in a cost name used to come back as 503 non_finite_output."""
    raw = json.dumps({**SIM_INPUTS, "candidates": [_candidate(costs=costs, crop=crop)]})
    headers = {**HDR, "content-type": "application/json"}
    r = client.post("/v1/plan", content=raw, headers=headers)
    assert r.status_code == 422, r.text


@pytest.mark.parametrize(
    "context,reason",
    [
        ({"crop_card": "ab"}, "invalid_agronomic_context"),
        ({"weather_snapshot": [[1, 2, 3]]}, "malformed_agronomic_context"),
        (
            {"irrigation_profile": {"application_efficiency": "x"}},
            "irrigation_efficiency_invalid",
        ),
        (
            {
                "irrigation_profile": {"application_efficiency": 0.5},
                "history_snapshot": {"irrigation_events": [{"depth_mm": "x"}]},
            },
            "irrigation_event_invalid:0:depth_mm",
        ),
    ],
)
def test_reasons_are_codes_not_python_messages(client, context, reason):
    body = {"crop": _crop(), **SIM_INPUTS, "agronomic_context": context}
    r = client.post("/v1/simulate", json=body, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["reason"] == reason


@pytest.mark.parametrize("path", ["/v1/simulate", "/v1/plan", "/v1/recommend"])
def test_a_non_finite_engine_output_is_503_on_every_endpoint(main, client, monkeypatch, path):
    """An infinite yield is the engine's fault: not a missing input, and not the caller's 422."""
    real = main.wa.simulate
    monkeypatch.setattr(main.wa, "simulate", lambda **k: {**real(**k), "yield_kg_ha": float("inf")})
    body = {**SIM_INPUTS, "crop": _crop(), "candidates": [_candidate()]}
    if path == "/v1/recommend":
        body["crop"] = "wheat"
    r = client.post(path, json=body, headers=HDR)
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == {
        "error": "simulation_output_invalid",
        "reason": "non_finite_output",
    }


@pytest.mark.parametrize("path", ["/v1/plan", "/v1/recommend"])
def test_economics_that_overflow_are_the_callers_422(client, path):
    body = {**SIM_INPUTS, "candidates": [_candidate(price_per_kg=1e308)]}
    r = client.post(path, json=body, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["reason"] == "economics_out_of_range"


@pytest.mark.parametrize(
    "management,reason",
    [
        ({"max_duration_days": "99999"}, "agromanagement.max_duration_days"),
        ({"max_duration_days": " 732 "}, "agromanagement.max_duration_days"),
        (
            {"planting_date": " 2026-01-01", "harvest_date": "\t2028-01-03"},
            "agromanagement.planting_date..harvest_date",
        ),
    ],
)
def test_the_horizon_reads_text_numbers_and_padded_dates(client, management, reason):
    body = {"crop": _crop(), **SIM_INPUTS, "agromanagement": management}
    r = client.post("/v1/simulate", json=body, headers=HDR)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "simulation_horizon_exceeded"
    assert r.json()["detail"]["reason"] == reason


def test_a_season_at_the_end_of_the_calendar_does_not_overflow(main):
    pi = main.wa.pcse_inputs
    day = date(9999, 12, 30)
    plan = pi.build_agromanagement(
        {"planting_date": day.isoformat(), "max_duration_days": 300},
        main.wa.sim_crop_registry.get("wheat"),
        day,
        date(9999, 12, 31),
    )
    assert plan["season"]["end_limit"] == "9999-12-31"


# ── Slots, deadline and defaults ──


def test_no_simulation_starts_after_the_deadline(main, monkeypatch):
    calls = []
    monkeypatch.setattr(main.wa, "simulate", lambda **kw: calls.append(kw))

    async def scenario():
        past = asyncio.get_running_loop().time() - 1
        with pytest.raises(fastapi.HTTPException) as err:
            await main._run_simulation({}, {}, {}, {}, deadline=past)
        return err.value

    error = asyncio.run(scenario())
    time.sleep(0.05)
    assert error.status_code == 504 and error.detail["reason"] == "request_deadline_exceeded"
    assert calls == []


def test_a_failed_submit_gives_its_slot_back(monkeypatch):
    main = _load_main(monkeypatch, AGRIAI_MAX_CONCURRENT_SIMULATIONS="1")
    client = TestClient(main.app)
    body = {"crop": _crop(), **SIM_INPUTS}
    executor = main._SIM_EXECUTOR

    class _Closed:
        def submit(self, *a, **k):
            raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(main, "_SIM_EXECUTOR", _Closed())
    for _ in range(3):  # more failures than slots
        r = client.post("/v1/simulate", json=body, headers=HDR)
        assert r.status_code == 503, r.text
        assert r.json()["detail"]["reason"] == "simulation_executor_unavailable"
    monkeypatch.setattr(main, "_SIM_EXECUTOR", executor)
    assert client.post("/v1/simulate", json=body, headers=HDR).status_code == 200


def test_the_default_limits_and_where_operators_see_them(main):
    defaults = {
        "AGRIAI_SIMULATION_TIMEOUT_S": main.SIMULATION_TIMEOUT_S,
        "AGRIAI_REQUEST_DEADLINE_S": main.REQUEST_DEADLINE_S,
        "AGRIAI_MAX_CONCURRENT_SIMULATIONS": main.MAX_CONCURRENT_SIMULATIONS,
    }
    assert list(defaults.values()) == [10, 18, 2]
    compose = open(os.path.join(ROOT, "docker-compose.v9.yml"), encoding="utf-8").read()
    example = open(os.path.join(ROOT, ".env.example"), encoding="utf-8").read().splitlines()
    for name, value in defaults.items():
        assert f"{name}: ${{{name}:-{value:g}}}" in compose
        assert f"{name}={value:g}" in example
    skill = os.path.join(ROOT, "services", "supervisor-agent", "skills", "crop_model_skill.py")
    client_timeout = open(skill, encoding="utf-8").read().count("httpx.AsyncClient(timeout=20.0)")
    assert client_timeout >= 2 and main.REQUEST_DEADLINE_S < 20


def test_the_replay_probe_matches_the_current_engine_version(main, client):
    """The version is hashed, so the functional probe's fixed hash moves with it."""
    path = os.path.join(ROOT, "runtime-verification", "functional_probes", "agriai-engine.json")
    probe = json.load(open(path, encoding="utf-8"))["probes"][0]
    r = client.post(probe["path"], json=probe["request_body"], headers=HDR).json()
    for assertion in probe["response_assertions"]:
        assert r[assertion["field"]] == assertion["equals"], assertion


# ── First pcse import: once, and the process looks the same afterwards ──

_FAKE_PCSE = """
import logging.config, sys, time
import pcse_import_log
pcse_import_log.runs += 1
print("building demo database")
logging.config.dictConfig({"version": 1, "disable_existing_loggers": True, "root": {"level": "ERROR"}})
sys.path.append("/fake/.pcse")
time.sleep(0.2)
if pcse_import_log.fail:
    raise OSError("home is read-only")
__version__ = "fake"
"""


@pytest.mark.parametrize("fail", [False, True])
def test_two_first_requests_load_pcse_once_and_restore_the_process(
    main, monkeypatch, tmp_path, fail
):
    package = tmp_path / "pcse"
    package.mkdir()
    (package / "__init__.py").write_text(_FAKE_PCSE, encoding="utf-8")
    names = {
        "base": "MultiCropDataProvider ParameterProvider WeatherDataContainer WeatherDataProvider",
        "input": "NASAPowerWeatherDataProvider WOFOST72SiteDataProvider YAMLCropDataProvider",
        "models": "Wofost72_WLP_CWB",
        "util": "reference_ET wind10to2",
    }
    for module, classes in names.items():
        (package / f"{module}.py").write_text(
            "".join(f"class {c}: pass\n" for c in classes.split()),
            encoding="utf-8",
        )
    for name in [n for n in sys.modules if n == "pcse" or n.startswith("pcse.")]:
        monkeypatch.delitem(sys.modules, name)
    log = types.SimpleNamespace(runs=0, fail=fail)
    monkeypatch.setitem(sys.modules, "pcse_import_log", log)
    monkeypatch.syspath_prepend(str(tmp_path))
    wa = main.wa
    monkeypatch.setattr(wa, "_PCSE", None)
    monkeypatch.setattr(wa, "_PCSE_IMPORT_ERROR", None)

    root = logging.getLogger()
    host = logging.getLogger("agriai.host.before.pcse")
    before = (sys.stdout, list(root.handlers), root.level, list(sys.path))
    barrier = threading.Barrier(2)
    outcomes = []

    def _first_request():
        barrier.wait()
        try:
            outcomes.append(wa._load_pcse().version)
        except Exception as exc:
            outcomes.append(type(exc).__name__)

    workers = [threading.Thread(target=_first_request) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
        after = (sys.stdout, list(root.handlers), root.level, list(sys.path))
        assert after == before
        assert host.disabled is False
        assert log.runs == 1
        assert sorted(outcomes) == (["OSError", "RuntimeError"] if fail else ["fake", "fake"])
    finally:
        sys.stdout = before[0]
        host.disabled = False
        for name in [n for n in sys.modules if n == "pcse" or n.startswith("pcse.")]:
            del sys.modules[name]
