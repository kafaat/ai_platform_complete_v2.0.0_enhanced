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
import os
import threading
import time
import types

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
            "could not convert",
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
    monkeypatch.setattr(main, "REQUEST_DEADLINE_S", 0.4)
    client = TestClient(main.app)
    body = {"crop": _crop(), **SIM_INPUTS}
    try:
        first = client.post("/v1/simulate", json=body, headers=HDR)
        assert first.status_code == 504
        assert gate.active == 1  # the abandoned thread still runs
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
    sim = client.post("/v1/simulate", json={"crop": _crop(), **SIM_INPUTS}, headers=HDR)
    readiness = ready.json()
    if ready.status_code == 200:
        assert sim.status_code == 200, sim.text
        assert sim.json()["execution_mode"] == readiness["execution_mode"]
        assert sim.json()["integration_verified"] is (
            readiness["execution_mode"] == "pcse_verified"
        )
    else:
        assert ready.status_code == 503
        assert sim.status_code == 503, sim.text
        assert sim.json()["detail"]["reason"] == readiness["execution_refusal"]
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
