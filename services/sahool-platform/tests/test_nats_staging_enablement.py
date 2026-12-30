"""W3-01: FEATURE_NATS_PUBLISHERS staging enablement — preflight, backlog signal, readiness.

Pure-logic layer (no database, no broker): the declarative stream, the preflight verdicts,
the relay gate, the backlog warning, and the /readyz and /metrics surfaces. The real
PostgreSQL + JetStream proof is ``tests_v9/test_nats_outbox_staging_enablement_live.py``;
the real broker identities are proven in ``tests_v9/test_nats_least_privilege.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]

#: The deployed shape (compose: ``tls://<identity>:<password>@sahool-nats:4222``). A test-only
#: value: the preflight fails closed as ``credentials_missing`` without a user and a password.
_URL = "tls://sahool-platform:test-only-password@sahool-nats:4222"


# ── doubles for the broker (not the database) ──────────────────────────────────────


class _NotFound(Exception):
    pass


class _JS:
    def __init__(self, *, stream=None, consumers=()):
        self.stream = stream
        self.consumers = set(consumers)

    async def stream_info(self, name):
        if self.stream is None:
            raise _NotFound(name)
        return SimpleNamespace(config=self.stream)

    async def consumer_info(self, stream, name):
        if name not in self.consumers:
            raise _NotFound(name)
        return SimpleNamespace(name=name)


class _NC:
    def __init__(self, js, connected=True):
        self._js, self.is_connected = js, connected

    def jetstream(self):
        return self._js


def _spec_config(**override):
    from shared.nats_stream_contract import STREAM_SPEC

    values = {**STREAM_SPEC, **override}
    return SimpleNamespace(**values)


def _all_consumers(pick_queue=False):
    from shared.nats_stream_contract import REQUIRED_CONSUMERS

    return {g[-1] if pick_queue else g[0] for g in REQUIRED_CONSUMERS}


# ── the declarative stream ─────────────────────────────────────────────────────────


def test_stream_config_is_the_declared_spec_and_matches_the_server_echo():
    from shared.nats_stream_contract import STREAM_SPEC, stream_config, stream_drift

    cfg = stream_config()
    assert cfg.name == "sahool" and cfg.subjects == ["sahool.>"], cfg
    # The server echoes enums and numbers; the drift check must read them as the spec.
    assert stream_drift(cfg) == [], f"the spec does not match its own config: {stream_drift(cfg)}"
    assert STREAM_SPEC["retention"] == "limits" and STREAM_SPEC["max_age"] == 0, (
        "retention changed: shared.notification_consumers.validate_stream requires "
        "limits + unlimited retention"
    )


def test_drift_is_reported_field_by_field_never_silently_accepted():
    from shared.nats_stream_contract import stream_drift

    drift = stream_drift(_spec_config(max_age=3600, subjects=["sahool.events.>"]))
    assert any(d.startswith("max_age") for d in drift), drift
    assert any(d.startswith("subjects") for d in drift), drift


def test_notification_agent_creates_the_stream_from_the_declaration():
    text = (ROOT / "agents" / "notification" / "agent.py").read_text(encoding="utf-8")
    assert "add_stream(stream_config())" in text, "the agent must create the declared stream"
    assert 'StreamConfig(name="sahool"' not in text, "an inline stream definition came back"


# ── credentials: presence as booleans, never values ────────────────────────────────


def test_credential_facts_are_booleans_and_never_carry_the_secret():
    from shared.nats_stream_contract import credential_facts

    facts = credential_facts("tls://sahool-platform:s3cr3t-value@sahool-nats:4222")
    assert facts == {
        "url_present": True,
        "user_present": True,
        "password_present": True,
        "tls": True,
    }, facts
    assert "s3cr3t" not in json.dumps(facts), "a credential value leaked into the facts"
    assert credential_facts("nats://sahool-nats:4222")["password_present"] is False, "no password"
    assert credential_facts(None)["url_present"] is False, "no URL must read as absent"


# ── preflight verdicts (fail closed) ───────────────────────────────────────────────


async def test_preflight_fails_closed_without_credentials_even_when_the_topology_matches():
    """A broker that accepts anyone (no ``authorization``) connects fine and has the topology:
    the relay must still not publish tenant events over an unauthenticated connection."""
    from shared.nats_stream_contract import run_preflight

    js = _JS(stream=_spec_config(), consumers=_all_consumers())
    for url in (
        "nats://sahool-nats:4222",
        "tls://sahool-nats:4222",
        "tls://sahool-platform@sahool-nats:4222",  # a bare user is a token to nats-py
        "tls://:only-a-password@sahool-nats:4222",
        None,
        "",
    ):
        out = await run_preflight(_NC(js), flag=True, url=url)
        assert out["status"] == "failed", f"{url!r}: unauthenticated connection passed: {out}"
        assert out["errors"] == ["credentials_missing"], (url, out)
    out = await run_preflight(_NC(js), flag=True, url=_URL)
    assert out["status"] == "passed" and out["errors"] == [], out
    # Plain ``nats://`` with credentials is accepted: nats-py upgrades it to TLS when the
    # broker announces ``tls_required``, so the scheme is not the connection's TLS state.
    out = await run_preflight(_NC(js), flag=True, url="nats://u:p@sahool-nats:4222")
    assert out["status"] == "passed", out
    assert "only-a-password" not in json.dumps(out) and "test-only" not in json.dumps(out)


async def test_gate_does_not_start_the_relay_without_credentials():
    from shared.nats_stream_contract import PreflightState

    js = _JS(stream=_spec_config(), consumers=_all_consumers())
    state, started = PreflightState(), []

    async def start():
        started.append(True)

    assert await state.gate(_NC(js), start, url="nats://sahool-nats:4222", retry_s=0.01) is False
    await asyncio.sleep(0.05)  # several background retries: still no credentials, still held
    assert started == [], "the relay started over an unauthenticated connection"
    snap = state.snapshot(flag=True)
    assert snap["status"] == "failed" and snap["relay"] == "held", snap
    assert "credentials_missing" in snap["errors"], snap
    await state.reset()

    state = PreflightState()
    assert await state.gate(_NC(js), start, url=_URL) is True and started == [True]
    await state.reset()


async def test_preflight_fails_closed_when_not_connected():
    from shared.nats_stream_contract import run_preflight

    out = await run_preflight(_NC(_JS(), connected=False), flag=True, url=_URL)
    assert out["status"] == "failed" and "not_connected" in out["errors"], out
    out = await run_preflight(None, flag=True, url=_URL)
    assert out["status"] == "failed", f"no connection must not pass: {out}"


async def test_preflight_fails_on_missing_stream_then_on_missing_consumers():
    from shared.nats_stream_contract import run_preflight

    out = await run_preflight(_NC(_JS()), flag=True, url=_URL)
    assert out["status"] == "failed" and out["stream"]["exists"] is False, out
    assert out["errors"] == ["stream_info:_NotFound"], out

    out = await run_preflight(_NC(_JS(stream=_spec_config())), flag=True, url=_URL)
    assert out["stream"]["exists"] and out["stream"]["covers_platform_events"], out
    missing = [e for e in out["errors"] if e.startswith("consumer_missing:")]
    assert out["status"] == "failed" and len(missing) == 4, out


async def test_preflight_passes_with_either_notification_mode_and_rejects_drift():
    from shared.nats_stream_contract import run_preflight

    for queue_mode in (False, True):
        js = _JS(stream=_spec_config(), consumers=_all_consumers(pick_queue=queue_mode))
        out = await run_preflight(_NC(js), flag=True, url=_URL)
        assert out["status"] == "passed", f"queue_mode={queue_mode}: {out}"

    js = _JS(stream=_spec_config(subjects=["other.>"]), consumers=_all_consumers())
    out = await run_preflight(_NC(js), flag=True, url=_URL)
    assert out["status"] == "failed", out
    assert {"stream_drift", "stream_does_not_cover_platform_events"} <= set(out["errors"]), out


# ── the relay gate ─────────────────────────────────────────────────────────────────


async def test_gate_holds_the_relay_until_the_preflight_passes():
    from shared.nats_stream_contract import PreflightState

    js = _JS()
    state, started = PreflightState(), []

    async def start():
        started.append(True)

    assert await state.gate(_NC(js), start, url=_URL, retry_s=0.01) is False
    assert started == [], "the relay started while the stream was missing"
    assert state.gate_task is not None and not state.gate_task.done(), "no background retry"

    js.stream, js.consumers = _spec_config(), _all_consumers()
    await asyncio.wait_for(state.gate_task, timeout=2)
    assert started == [True], "provisioning the topology did not start the relay"
    assert state.snapshot(flag=True)["status"] == "passed", state.snapshot(flag=True)
    await state.reset()
    assert state.result is None and state.gate_task is None, "reset left state behind"


async def test_reset_cancels_a_pending_gate():
    from shared.nats_stream_contract import PreflightState

    state = PreflightState()

    async def start():
        raise AssertionError("must not start")

    await state.gate(_NC(_JS()), start, url=_URL, retry_s=3600)
    task = state.gate_task
    await state.reset()
    assert task.cancelled(), "a stopped platform left the gate retrying"


async def test_readiness_is_not_passed_while_the_gate_still_holds_the_relay():
    """A /readyz refresh that sees the topology pass must not report ``passed`` before the
    relay runs; it wakes the gate instead of waiting for the next retry tick."""
    from shared.nats_stream_contract import PreflightState

    js = _JS()
    state, started = PreflightState(), []

    async def start():
        started.append(True)

    await state.gate(_NC(js), start, url=_URL, retry_s=3600)
    js.stream, js.consumers = _spec_config(), _all_consumers()
    snap = await state.refresh(_NC(js), flag=True, url=_URL, ttl=0)
    assert snap["status"] == "pending", f"readiness passed while the relay was held: {snap}"
    assert "relay_not_started_yet" in snap["errors"], snap
    await asyncio.wait_for(state.gate_task, timeout=2)
    assert started == [True], "the refresh did not wake the gate (retry_s is an hour)"
    assert state.snapshot(flag=True)["status"] == "passed", state.snapshot(flag=True)
    await state.reset()


async def test_a_relay_start_failure_fails_readiness_and_is_retried():
    from shared.nats_stream_contract import PreflightState

    js = _JS(stream=_spec_config(), consumers=_all_consumers())
    state, calls = PreflightState(), []

    async def start():
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("worker construction failed")

    assert await state.gate(_NC(js), start, url=_URL, retry_s=0.01) is False, "start raised"
    snap = state.snapshot(flag=True)
    assert snap["status"] == "failed", f"a failed relay start read as ready: {snap}"
    assert "relay_start:RuntimeError" in snap["errors"], snap
    await asyncio.wait_for(state.gate_task, timeout=2)
    assert len(calls) == 2 and state.relay == "started", "the failed start was not retried"
    assert state.snapshot(flag=True)["status"] == "passed", state.snapshot(flag=True)
    await state.reset()


async def test_a_failed_recheck_after_the_relay_started_is_degraded_not_failed():
    """Fail closed only until the relay first starts: a broker blip after that (nats-py
    reconnecting reads ``not_connected``) must not turn readiness red for the whole platform."""
    from shared.nats_stream_contract import PreflightState

    js = _JS(stream=_spec_config(), consumers=_all_consumers())
    state, started = PreflightState(), []

    async def start():
        started.append(True)

    assert await state.gate(_NC(js), start, url=_URL) is True and started == [True]
    snap = await state.refresh(_NC(js, connected=False), flag=True, url=_URL, ttl=0)
    assert snap["status"] == "degraded", f"a broker blip after start failed readiness: {snap}"
    assert snap["relay"] == "started" and "not_connected" in snap["errors"], snap
    snap = await state.refresh(_NC(js), flag=True, url=_URL, ttl=0)
    assert snap["status"] == "passed", f"reconnecting did not clear the degraded state: {snap}"
    await state.reset()


async def test_a_preflight_that_never_passed_stays_failed_not_degraded():
    from shared.nats_stream_contract import PreflightState

    state = PreflightState()

    async def start():
        raise AssertionError("must not start")

    await state.gate(_NC(_JS(), connected=False), start, url=_URL, retry_s=3600)
    snap = await state.refresh(_NC(_JS(), connected=False), flag=True, url=_URL, ttl=0)
    assert snap["status"] == "failed" and snap["relay"] == "held", snap
    await state.reset()


class _CountingJS(_JS):
    """A broker that answers slowly and counts how many preflights reached it."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.stream_info_calls = 0

    async def stream_info(self, name):
        self.stream_info_calls += 1
        await asyncio.sleep(0.05)
        return await super().stream_info(name)


async def test_concurrent_refreshes_of_a_stale_result_run_one_preflight():
    """Single flight: callers queued behind a running preflight reuse its result, so a probe
    storm on /readyz does not become one broker round trip per caller."""
    from shared.nats_stream_contract import PreflightState

    js = _CountingJS(stream=_spec_config(), consumers=_all_consumers())
    state = PreflightState()
    snaps = await asyncio.gather(
        *(state.refresh(_NC(js), flag=True, url=_URL, ttl=60) for _ in range(10))
    )
    assert js.stream_info_calls == 1, f"{js.stream_info_calls} preflights for 10 concurrent calls"
    assert {s["status"] for s in snaps} == {"passed"}, snaps
    await state.reset()


class _SlowJS(_JS):
    """A broker whose ACL silently drops the request: the reply never comes."""

    async def stream_info(self, name):
        await asyncio.sleep(3600)


async def test_the_startup_preflight_is_bounded_by_an_overall_timeout(monkeypatch):
    from shared import nats_stream_contract as contract

    state = contract.PreflightState()

    async def start():
        raise AssertionError("must not start")

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    started = await asyncio.wait_for(
        state.gate(_NC(_SlowJS()), start, url=_URL, retry_s=3600, timeout=0.05), timeout=2
    )
    assert started is False and loop.time() - t0 < 1.0, "the startup preflight was not bounded"
    snap = state.snapshot(flag=True)
    assert snap["status"] == "failed" and snap["errors"] == ["preflight_timeout"], snap
    assert state.relay == "held", "a timed-out preflight must hold the relay, not start it"
    await state.reset()

    monkeypatch.setenv(contract.PREFLIGHT_OVERALL_TIMEOUT_ENV, "0.05")
    assert contract.preflight_overall_timeout() == 0.05
    out = await asyncio.wait_for(
        contract.run_preflight_bounded(_NC(_SlowJS()), flag=True, url=_URL), timeout=2
    )
    assert out["status"] == "failed" and out["errors"] == ["preflight_timeout"], out
    for bad in ("", "nope", "-1", "0"):
        monkeypatch.setenv(contract.PREFLIGHT_OVERALL_TIMEOUT_ENV, bad)
        assert (
            contract.preflight_overall_timeout()
            == contract.DEFAULT_PREFLIGHT_OVERALL_TIMEOUT_SECONDS
        ), bad


async def test_learning_worker_group_follows_the_environment(monkeypatch):
    from shared import nats_stream_contract as contract

    monkeypatch.delenv(contract.LEARNING_WORKER_ENV, raising=False)
    monkeypatch.delenv(contract.LEARNING_DURABLE_ENV, raising=False)
    assert contract.required_consumer_groups() == contract.REQUIRED_CONSUMERS, (
        "the default groups must equal the declared REQUIRED_CONSUMERS (and the ACL)"
    )

    monkeypatch.setenv(contract.LEARNING_DURABLE_ENV, "canonical-execution-learning-v2")
    groups = contract.required_consumer_groups()
    assert ("canonical-execution-learning-v2-season-closed",) in groups, groups
    js = _JS(stream=_spec_config(), consumers=_all_consumers())
    out = await contract.run_preflight(_NC(js), flag=True, url=_URL)
    assert out["status"] == "failed", f"a renamed durable base was satisfied by old names: {out}"
    assert "acl_note" in out["learning_worker"], "renamed base must explain the ACL limit"
    monkeypatch.delenv(contract.LEARNING_DURABLE_ENV)

    monkeypatch.setenv(contract.LEARNING_WORKER_ENV, "not_deployed")
    js = _JS(stream=_spec_config(), consumers={"notif_domain_events"})
    out = await contract.run_preflight(_NC(js), flag=True, url=_URL)
    assert out["status"] == "passed", f"declared not_deployed still required the worker: {out}"
    assert out["learning_worker"]["mode"] == "not_deployed", "the choice must be reported"
    js = _JS(stream=_spec_config(), consumers=set())
    out = await contract.run_preflight(_NC(js), flag=True, url=_URL)
    assert out["status"] == "failed", "notification consumer stays required in any mode"

    monkeypatch.setenv(contract.LEARNING_WORKER_ENV, "skip-it")
    js = _JS(stream=_spec_config(), consumers=_all_consumers())
    out = await contract.run_preflight(_NC(js), flag=True, url=_URL)
    assert out["status"] == "failed", f"an unknown mode must fail closed: {out}"
    assert f"invalid_{contract.LEARNING_WORKER_ENV}" in out["errors"], out


def test_snapshot_reports_disabled_when_the_flag_is_off_and_pending_before_a_run():
    from shared.nats_stream_contract import PreflightState

    state = PreflightState()
    assert state.snapshot(flag=False) == {"status": "disabled", "flag": False}, "flag off"
    assert state.snapshot(flag=True)["status"] == "pending", "never-run preflight must not pass"


# ── the outbox backlog signal ──────────────────────────────────────────────────────


def test_backlog_with_flag_off_warns_that_enabling_replays_the_held_events():
    from api.event_bus import NATS_PUBLISHERS_FLAG, outbox_backlog_summary

    out = outbox_backlog_summary(
        {
            "held": 7,
            "dead_letter": 0,
            "oldest_held_age_seconds": 86400.04,
            "sees_all_tenants": True,
        },
        flag_enabled=False,
    )
    assert out["held"] == 7 and out["replay_on_enable"] == 7, out
    assert out["oldest_held_age_seconds"] == 86400.0 and out["scope"] == "all_tenants", out
    assert len(out["warnings"]) == 1, out
    assert NATS_PUBLISHERS_FLAG in out["warnings"][0] and "will replay 7" in out["warnings"][0], out


def test_backlog_with_flag_on_reports_draining_and_dead_letter_and_scope():
    from api.event_bus import outbox_backlog_summary

    out = outbox_backlog_summary(
        {"held": 2, "dead_letter": 3, "oldest_held_age_seconds": 5.0, "sees_all_tenants": False},
        flag_enabled=True,
    )
    assert out["replay_on_enable"] == 0, out
    text = " | ".join(out["warnings"])
    assert "draining 2" in text and "3 event(s) exhausted" in text, text
    assert out["scope"] == "tenant_scoped_undercount" and "RLS" in text, out


def test_backlog_says_when_held_events_wait_for_the_streams_subjects():
    from api.event_bus import outbox_backlog_summary

    out = outbox_backlog_summary(
        {
            "held": 20,
            "held_subject_not_covered": 10,
            "dead_letter": 0,
            "oldest_held_age_seconds": 5.0,
            "sees_all_tenants": True,
        },
        flag_enabled=True,
    )
    assert out["held_subject_not_covered"] == 10, out
    text = " | ".join(out["warnings"])
    assert "10 held event(s) have a subject the live sahool stream does not take" in text, text
    assert "last checked within 45 s" in text, "a check in the past must not read as the present"
    assert "sahool.events" not in text, "/readyz is unauthenticated: no subject names"


def test_empty_backlog_has_no_warnings():
    from api.event_bus import outbox_backlog_summary

    out = outbox_backlog_summary(
        {"held": 0, "dead_letter": 0, "oldest_held_age_seconds": None, "sees_all_tenants": True},
        flag_enabled=False,
    )
    assert out["warnings"] == [] and out["oldest_held_age_seconds"] is None, out


def test_backlog_sql_counts_dead_letters_at_the_workers_own_retry_limit():
    from api.event_bus import OUTBOX_BACKLOG_SQL, OUTBOX_MAX_RETRIES, OutboxWorker

    worker = OutboxWorker(pool=None, nats_publish_fn=None)
    assert worker.max_retries == OUTBOX_MAX_RETRIES, "backlog and worker disagree on DLQ limit"
    assert "retry_count < $1" in OUTBOX_BACKLOG_SQL, "held rows must stop at the retry limit"
    assert "retry_count >= $1" in OUTBOX_BACKLOG_SQL, "dead letters start at the retry limit"
    upper = OUTBOX_BACKLOG_SQL.upper()
    assert "INSERT" not in upper and "UPDATE" not in upper, "the backlog probe must only read"
    assert "WHERE STATUS IN ('PENDING', 'FAILED')" in upper, (
        "the probe must match idx_outbox_pending's predicate, not scan every sent row"
    )


# ── /readyz and /metrics ───────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    from api import main
    from api.routers import platform_health
    from fastapi.testclient import TestClient

    from shared.nats_stream_contract import NATS_PREFLIGHT

    monkeypatch.setenv("SAHOOL_ENV", "development")
    monkeypatch.setenv("NATS_URL", _URL)
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    monkeypatch.setattr(main, "_DB_POOL", None)
    monkeypatch.setattr(main.NATS_RELAY, "conn", None)
    backlog = {
        "status": "ok",
        "held": 4,
        "held_subject_not_covered": 3,
        "dead_letter": 1,
        "oldest_held_age_seconds": 12.5,
        "scope": "all_tenants",
        "replay_on_enable": 4,
        "warnings": ["FEATURE_NATS_PUBLISHERS is off: enabling it will replay 4 held event(s)"],
        "runtime": {
            "status": "ok",
            "held": 6,
            "dead_letter": 2,
            "oldest_held_age_seconds": 7.5,
            "scope": "all_tenants",
        },
    }

    async def _backlog():  # stubbed at the store-function level: no fake pool
        return dict(backlog)

    monkeypatch.setattr(platform_health, "_outbox_backlog", _backlog)
    NATS_PREFLIGHT.result, NATS_PREFLIGHT.checked_at = None, None
    NATS_PREFLIGHT.relay, NATS_PREFLIGHT._wake = None, None
    yield TestClient(main.app)
    NATS_PREFLIGHT.result, NATS_PREFLIGHT.checked_at = None, None
    NATS_PREFLIGHT.relay, NATS_PREFLIGHT._wake = None, None


def test_readyz_flag_off_reports_disabled_and_the_replay_warning(client, monkeypatch):
    monkeypatch.delenv("FEATURE_NATS_PUBLISHERS", raising=False)
    resp = client.get("/readyz")
    body = resp.json()
    assert resp.status_code == 200, body
    assert body["nats_preflight"] == {"status": "disabled", "flag": False}, body
    assert body["outbox"]["replay_on_enable"] == 4 and body["outbox"]["warnings"], body


def test_readyz_flag_on_without_a_broker_fails_closed(client, monkeypatch):
    monkeypatch.setenv("FEATURE_NATS_PUBLISHERS", "true")
    resp = client.get("/readyz")
    body = resp.json()
    assert resp.status_code == 503, body
    assert body["status"] == "not ready", body
    assert body["nats_preflight"]["status"] == "failed", body
    assert "not_connected" in body["nats_preflight"]["errors"], body
    assert body["outbox"]["held"] == 4, "the backlog signal must survive a failed readiness"


def test_readyz_flag_on_with_a_passing_preflight_is_ready(client, monkeypatch):
    from api import main

    monkeypatch.setenv("FEATURE_NATS_PUBLISHERS", "true")
    js = _JS(stream=_spec_config(), consumers=_all_consumers())
    monkeypatch.setattr(main.NATS_RELAY, "conn", _NC(js))
    resp = client.get("/readyz")
    body = resp.json()
    assert resp.status_code == 200, body
    pre = body["nats_preflight"]
    assert pre["status"] == "passed", body
    assert pre["consumers_present"] == pre["consumers_checked"] == 4, body
    # unauthenticated probe: verdict and codes only, never the broker topology
    leaked = {"credentials", "consumers", "stream"} & set(pre)
    assert not leaked, f"/readyz leaks broker topology: {sorted(leaked)}"
    assert "notif_domain_events" not in json.dumps(body), "consumer name on a public probe"


def test_readyz_after_the_relay_started_stays_ready_and_degraded_on_a_broker_blip(
    client, monkeypatch
):
    from api import main

    from shared.nats_stream_contract import NATS_PREFLIGHT

    monkeypatch.setenv("FEATURE_NATS_PUBLISHERS", "true")
    js = _JS(stream=_spec_config(), consumers=_all_consumers())

    async def start():
        return None

    assert asyncio.run(NATS_PREFLIGHT.gate(_NC(js), start, url=_URL)) is True
    monkeypatch.setattr(main.NATS_RELAY, "conn", _NC(js, connected=False))
    NATS_PREFLIGHT.checked_at = -1e9  # stale: /readyz re-checks against the disconnected client
    resp = client.get("/readyz")
    body = resp.json()
    assert resp.status_code == 200, f"a broker blip after start took the platform down: {body}"
    pre = body["nats_preflight"]
    assert pre["status"] == "degraded" and pre["relay"] == "started", body
    assert "not_connected" in pre["errors"], body


def test_readyz_flag_on_without_credentials_reports_credentials_missing(client, monkeypatch):
    from api import main

    monkeypatch.setenv("FEATURE_NATS_PUBLISHERS", "true")
    monkeypatch.setenv("NATS_URL", "nats://sahool-nats:4222")
    js = _JS(stream=_spec_config(), consumers=_all_consumers())
    monkeypatch.setattr(main.NATS_RELAY, "conn", _NC(js))
    resp = client.get("/readyz")
    body = resp.json()
    assert resp.status_code == 503, f"an unauthenticated relay connection read as ready: {body}"
    assert body["nats_preflight"]["status"] == "failed", body
    assert body["nats_preflight"]["errors"] == ["credentials_missing"], body


def test_readyz_strips_consumer_names_from_error_codes(client, monkeypatch):
    from api import main

    monkeypatch.setenv("FEATURE_NATS_PUBLISHERS", "true")
    monkeypatch.setattr(main.NATS_RELAY, "conn", _NC(_JS(stream=_spec_config())))
    body = client.get("/readyz").json()
    assert body["nats_preflight"]["errors"] == ["consumer_missing"], body
    assert "canonical-execution-learning" not in json.dumps(body), "consumer name leaked"


def test_metrics_expose_backlog_dead_letter_and_flag_gauges(client, monkeypatch):
    monkeypatch.delenv("FEATURE_NATS_PUBLISHERS", raising=False)
    text = client.get("/metrics").text
    for line in (
        "sahool_platform_outbox_held 4",
        "sahool_platform_outbox_held_subject_not_covered 3",
        "sahool_platform_outbox_dead_letter 1",
        "sahool_platform_outbox_oldest_held_age_seconds 12.5",
        "sahool_platform_outbox_backlog_all_tenants 1",
        "sahool_platform_nats_publishers_enabled 0",
        "sahool_platform_nats_preflight_passed 0",
        "sahool_platform_outbox_backlog_probe_ok 1",
        "sahool_platform_runtime_outbox_probe_ok 1",
        "sahool_platform_runtime_outbox_held 6",
        "sahool_platform_runtime_outbox_dead_letter 2",
        "sahool_platform_runtime_outbox_oldest_held_age_seconds 7.5",
        "sahool_platform_up 1",
    ):
        assert line in text.splitlines(), f"missing gauge line {line!r}"


def test_outbox_alerts_and_panels_read_gauges_the_platform_exposes(client):
    """The outbox alerts read two counters that no code emitted, so held events alerted nobody."""
    import yaml

    root = Path(__file__).resolve().parents[3]
    gauge = re.compile(r"\bsahool_\w*(?:outbox|nats)\w*")
    groups = yaml.safe_load((root / "prometheus/alerts.yml").read_text(encoding="utf-8"))["groups"]
    rules = {r["alert"]: r["expr"] for g in groups for r in g["rules"] if "alert" in r}
    alerts = {
        name: set(gauge.findall(rules[name]))
        for name in (
            "SahoolOutboxBacklogGrowing",
            "SahoolOutboxSubjectNotCovered",
            "SahoolOutboxPublishFailures",
            "SahoolRuntimeOutboxBacklogGrowing",
            "SahoolRuntimeOutboxDeadLetter",
            "SahoolOutboxProbeBlind",
        )
    }
    assert alerts == {
        "SahoolOutboxBacklogGrowing": {
            "sahool_platform_outbox_oldest_held_age_seconds",
            "sahool_platform_nats_publishers_enabled",
        },
        "SahoolOutboxSubjectNotCovered": {
            "sahool_platform_outbox_held_subject_not_covered",
            "sahool_platform_nats_publishers_enabled",
        },
        "SahoolOutboxPublishFailures": {"sahool_platform_outbox_dead_letter"},
        "SahoolRuntimeOutboxBacklogGrowing": {
            "sahool_platform_runtime_outbox_oldest_held_age_seconds"
        },
        "SahoolRuntimeOutboxDeadLetter": {"sahool_platform_runtime_outbox_dead_letter"},
        "SahoolOutboxProbeBlind": {
            "sahool_platform_outbox_backlog_probe_ok",
            "sahool_platform_outbox_backlog_all_tenants",
            "sahool_platform_runtime_outbox_probe_ok",
        },
    }
    read = {m for expr in rules.values() for m in gauge.findall(expr)}
    for path in sorted((root / "grafana/dashboards/json").glob("*.json")):
        for panel in json.loads(path.read_text(encoding="utf-8")).get("panels", []):
            for target in panel.get("targets", []):
                read.update(gauge.findall(target.get("expr", "")))
    exposed = {
        ln.split()[0] for ln in client.get("/metrics").text.splitlines() if ln and ln[0] != "#"
    }
    assert read <= exposed, f"nothing emits {sorted(read - exposed)}"


def _fires(expr: str, gauges: dict[str, float]) -> bool:
    """Evaluates ``gauge OP number [and gauge OP number ...]``, the form of the outbox alerts."""
    import operator

    ops = {">": operator.gt, "<": operator.lt, "==": operator.eq, ">=": operator.ge}
    verdicts = []
    for term in expr.split(" and "):
        m = re.fullmatch(r"\s*(\w+)\s*(>=|==|>|<)\s*([0-9.]+)\s*", term)
        assert m, f"a term this test cannot evaluate: {term!r}"
        verdicts.append(ops[m[2]](gauges[m[1]], float(m[3])))
    return all(verdicts)


@pytest.mark.parametrize(
    "alert,gauge,quiet,firing",
    [
        ("SahoolOutboxBacklogGrowing", "oldest_held_age_seconds", 300, 301),
        ("SahoolOutboxSubjectNotCovered", "held_subject_not_covered", 0, 1),
    ],
)
def test_the_backlog_alerts_fire_at_their_threshold_and_only_with_the_relay_on(
    alert, gauge, quiet, firing
):
    """Events are held on purpose while the relay is off, and nobody checks a subject then."""
    import yaml

    root = Path(__file__).resolve().parents[3]
    groups = yaml.safe_load((root / "prometheus/alerts.yml").read_text(encoding="utf-8"))["groups"]
    (rule,) = [r for g in groups for r in g["rules"] if r.get("alert") == alert]
    name = f"sahool_platform_outbox_{gauge}"
    for value, enabled, expected in (
        (firing, 1, True),
        (quiet, 1, False),
        (firing, 0, False),
        (1e6, 0, False),
    ):
        gauges = {name: value, "sahool_platform_nats_publishers_enabled": enabled}
        assert _fires(rule["expr"], gauges) is expected, (rule["expr"], gauges)


_EMPTY = {"status": "ok", "held": 0, "dead_letter": 0, "oldest_held_age_seconds": None}


@pytest.mark.parametrize(
    ("runtime", "says"),
    [
        ({"status": "error", "error": "TimeoutError"}, {"probe_ok 0"}),
        (
            {**_EMPTY, "scope": "all_tenants"},
            {"probe_ok 1", "held 0", "dead_letter 0", "oldest_held_age_seconds 0"},
        ),
        # Nothing seen by a role held to one tenant is not nothing there.
        (
            {**_EMPTY, "scope": "tenant_scoped_undercount"},
            {"probe_ok 0", "held 0", "dead_letter 0", "oldest_held_age_seconds 0"},
        ),
    ],
)
@pytest.mark.parametrize("main_outbox", ["ok", "error"])
def test_a_runtime_outbox_nobody_could_read_is_not_an_empty_one(
    client, monkeypatch, runtime, says, main_outbox
):
    from api.routers import platform_health

    known = platform_health._outbox_backlog

    async def _backlog():
        first = await known() if main_outbox == "ok" else {"status": "error", "error": "x"}
        return {**first, "runtime": runtime}

    monkeypatch.setattr(platform_health, "_outbox_backlog", _backlog)
    prefix = "sahool_platform_runtime_outbox_"
    lines = client.get("/metrics").text.splitlines()
    assert {ln.removeprefix(prefix) for ln in lines if ln.startswith(prefix)} == says
    assert f"sahool_platform_outbox_backlog_probe_ok {int(main_outbox == 'ok')}" in lines


def _outbox_rule(alert: str) -> str:
    import yaml

    root = Path(__file__).resolve().parents[3]
    groups = yaml.safe_load((root / "prometheus/alerts.yml").read_text(encoding="utf-8"))["groups"]
    (rule,) = [r for g in groups for r in g["rules"] if r.get("alert") == alert]
    return rule["expr"]


@pytest.mark.parametrize(
    "alert,gauge,quiet,firing",
    [
        ("SahoolRuntimeOutboxBacklogGrowing", "oldest_held_age_seconds", 300, 301),
        ("SahoolRuntimeOutboxDeadLetter", "dead_letter", 0, 1),
    ],
)
def test_the_second_outbox_alerts_fire_at_their_threshold_whatever_the_switch(
    alert, gauge, quiet, firing
):
    expr = _outbox_rule(alert)
    for value, expected in ((firing, True), (quiet, False)):
        assert _fires(expr, {f"sahool_platform_runtime_outbox_{gauge}": value}) is expected


@pytest.mark.parametrize("every_tenant", [1, 0])
@pytest.mark.parametrize(("first", "second"), [(1, 1), (0, 1), (1, 0), (0, 0)])
def test_an_outbox_nobody_can_count_raises_an_alert_of_its_own(first, second, every_tenant):
    gauges = {
        "sahool_platform_outbox_backlog_probe_ok": first,
        "sahool_platform_outbox_backlog_all_tenants": every_tenant,
        "sahool_platform_runtime_outbox_probe_ok": second,
    }
    fires = any(
        _fires(term, gauges) for term in _outbox_rule("SahoolOutboxProbeBlind").split(" or ")
    )
    assert fires is (0 in (first, second, every_tenant))


async def test_backlog_probe_without_a_pool_is_disabled_not_zero(monkeypatch):
    from api import main
    from api.routers import platform_health

    monkeypatch.setattr(main, "_DB_POOL", None)
    monkeypatch.setattr(main, "_JOBS_POOL", None)
    out = await platform_health._outbox_backlog()
    assert out == {"status": "disabled"}, f"no pool must not read as an empty backlog: {out}"


def test_metrics_answer_without_a_pool(client, monkeypatch):
    """The probe then says ``disabled`` and names no second outbox: the page must not need it."""
    from api import event_bus, main
    from api.routers import platform_health

    monkeypatch.setattr(main, "_JOBS_POOL", None)
    monkeypatch.setattr(platform_health, "_outbox_backlog", event_bus.probe_outbox_backlog)
    page = client.get("/metrics")
    lines = page.text.splitlines()
    assert page.status_code == 200
    assert "sahool_platform_outbox_backlog_probe_ok 0" in lines
    assert "sahool_platform_runtime_outbox_probe_ok 0" in lines
    assert not [ln for ln in lines if ln.startswith("sahool_platform_runtime_outbox_held")]


async def test_backlog_probe_is_cached_and_single_flight(monkeypatch):
    """/readyz and /metrics are unauthenticated: a flood must not take one jobs-pool connection
    per request (max 4, shared with the relay). Concurrent and repeated calls inside the cache
    window share one measurement."""
    from api import event_bus, main

    calls = []

    async def _measure(pool, *, flag, timeout):  # the store-level read, not a fake connection
        calls.append(flag)
        await asyncio.sleep(0.01)
        return {"status": "ok", "held": len(calls)}

    monkeypatch.setattr(event_bus, "_probe_outbox_backlog_uncached", _measure)
    monkeypatch.setattr(event_bus, "_BACKLOG_CACHE", None)
    monkeypatch.setattr(main, "_JOBS_POOL", object())  # never acquired: _measure replaces that
    monkeypatch.delenv("FEATURE_NATS_PUBLISHERS", raising=False)

    outs = await asyncio.gather(*(event_bus.probe_outbox_backlog() for _ in range(20)))
    assert len(calls) == 1, f"{len(calls)} concurrent probes each took a jobs connection"
    assert all(o == {"status": "ok", "held": 1} for o in outs), outs
    await event_bus.probe_outbox_backlog()
    assert len(calls) == 1, "a call inside the cache window re-probed"
    outs[0]["held"] = 99
    assert (await event_bus.probe_outbox_backlog())["held"] == 1, "callers share a mutable dict"

    out = await event_bus.probe_outbox_backlog(max_age=0)
    assert len(calls) == 2 and out["held"] == 2, "an expired cache was not refreshed"


# ── the learning worker follows the same flag ──────────────────────────────────────


def _learning_worker(monkeypatch):
    import importlib.util

    path = ROOT / "services/sahool-platform/workers/canonical_execution_learning_worker.py"
    spec = importlib.util.spec_from_file_location("_w301_learning_worker", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)  # its dataclass looks itself up here
    spec.loader.exec_module(module)
    return module


async def test_learning_worker_is_not_ready_while_publishers_are_off(monkeypatch):
    worker = _learning_worker(monkeypatch)
    monkeypatch.delenv("FEATURE_NATS_PUBLISHERS", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert worker.event_source_readiness()["status"] == "publishers_disabled", (
        "flag off ⇒ not ready"
    )
    with pytest.raises(RuntimeError, match="FEATURE_NATS_PUBLISHERS is off"):
        await worker.preflight()  # raises before touching PostgreSQL or NATS

    monkeypatch.setenv("FEATURE_NATS_PUBLISHERS", "true")
    assert worker.event_source_readiness() == {
        "flag": "FEATURE_NATS_PUBLISHERS",
        "enabled": True,
        "status": "passed",
    }, "flag on ⇒ the event source is ready"


def test_compose_keeps_the_flag_off_for_both_platform_and_worker():
    import yaml

    services = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))[
        "services"
    ]
    for name in ("sahool-platform", "sahool-canonical-execution-learning-worker"):
        value = services[name]["environment"]["FEATURE_NATS_PUBLISHERS"]
        assert value == "${FEATURE_NATS_PUBLISHERS:-false}", f"{name} enables the flag: {value}"
