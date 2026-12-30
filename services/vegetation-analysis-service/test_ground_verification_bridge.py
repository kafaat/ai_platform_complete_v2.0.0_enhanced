import hashlib
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from ground_verification_bridge import SCOUTING_TASKS_PATH, GroundVerificationBridge

from shared.security.service_tenant_assertion import verify_tenant_assertion

TENANT = "11111111-1111-4111-8111-111111111111"
ASSERTION_KEY = "assertion-signing-key-at-least-32-chars"
ANOMALY = {
    "anomaly_ref": "urn:sahool:anomaly:anomaly_1",
    "tenant_id": TENANT,
    "field_id": "fld_demo",
    "season_id": "sea_demo",
    "severity": "high",
    "reason_codes": [],
}


@pytest.fixture
def service_env(monkeypatch):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "agent-token")
    monkeypatch.setenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", ASSERTION_KEY)
    monkeypatch.setenv("FIELD_SERVICE_TENANT_ASSERTION_KEY_ID", "current")


def _route_to(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    class Client(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Client)


@pytest.mark.asyncio
async def test_bridge_creates_reference_only_task(monkeypatch, service_env):
    seen = {}

    async def handler(request):
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        payload = json.loads(request.content)
        assert "anomaly_ref" in payload, payload
        assert "suspected_condition" not in payload, "the task carries no diagnosis"
        return httpx.Response(201, json={"task_id": "tsk_123", "persisted": True})

    _route_to(monkeypatch, handler)
    bridge = GroundVerificationBridge("http://task-service")
    result = await bridge.create_scouting_task(
        anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="a" * 64
    )
    assert result.task_ref == "urn:sahool:task:tsk_123", result
    # W1-20: the owner's route, not the /v1/tasks/scouting no service served.
    assert seen["path"] == SCOUTING_TASKS_PATH == "/internal/field-tasks/scouting", seen["path"]


@pytest.mark.asyncio
async def test_bridge_calls_the_owner_with_service_credentials_not_the_user_token(
    monkeypatch, service_env
):
    seen = {}

    async def handler(request):
        seen.update(request.headers)
        return httpx.Response(201, json={"task_ref": "urn:sahool:task:t1", "persisted": True})

    _route_to(monkeypatch, handler)
    await GroundVerificationBridge("http://fm").create_scouting_task(
        anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="b" * 64
    )
    assert "authorization" not in seen, "the user's bearer token is not forwarded to the owner"
    assert seen["x-agent-token"] == "agent-token", seen
    assert seen["x-service-name"] == "vegetation-analysis-service", seen
    assert seen["x-tenant-id"] == TENANT, seen
    assert seen["idempotency-key"] == "b" * 64, seen
    claims = verify_tenant_assertion(
        seen["x-tenant-assertion"],
        {"current": ASSERTION_KEY},
        "vegetation-analysis-service",
        TENANT,
        expected_method="POST",
        expected_path=SCOUTING_TASKS_PATH,
        expected_request_id=seen["x-request-id"],
    )
    assert claims.tenant_id == TENANT, claims


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unset", "error"),
    [
        ("TASK_SERVICE_URL", "task_service_not_configured"),
        ("SAHOOL_AGENT_TOKEN", "task_service_token_not_configured"),
        ("FIELD_SERVICE_TENANT_ASSERTION_KEY", "task_service_tenant_assertion_unavailable"),
    ],
)
async def test_bridge_fails_closed_before_any_request(monkeypatch, service_env, unset, error):
    monkeypatch.setenv("TASK_SERVICE_URL", "http://fm")
    monkeypatch.delenv(unset, raising=False)

    async def handler(request):
        raise AssertionError("no request may be sent without the full credential set")

    _route_to(monkeypatch, handler)
    with pytest.raises(RuntimeError, match=error):
        await GroundVerificationBridge().create_scouting_task(
            anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="c" * 64
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (409, {"detail": {"code": "anomaly_already_has_task"}}, "task_service_rejected:409"),
        (202, {"task_id": "t"}, "task_service_persistence_unconfirmed"),
        (500, {"task_id": "t", "persisted": True}, "task_service_rejected:500"),
        (201, {"task_id": "t", "persisted": False}, "task_service_persistence_unconfirmed"),
        (201, {"persisted": True}, "task_service_missing_task_ref"),
    ],
)
async def test_only_a_stored_task_is_accepted(monkeypatch, service_env, status, body, error):
    async def handler(request):
        return httpx.Response(status, json=body)

    _route_to(monkeypatch, handler)
    with pytest.raises(RuntimeError, match=error) as caught:
        await GroundVerificationBridge("http://fm").create_scouting_task(
            anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="d" * 64
        )
    assert type(caught.value) is RuntimeError


@pytest.mark.asyncio
async def test_a_409_naming_the_anomalys_task_hands_that_task_back(monkeypatch, service_env):
    from ground_verification_bridge import TaskAlreadyExists

    async def handler(request):
        return httpx.Response(
            409,
            json={
                "detail": {
                    "code": "anomaly_already_has_task",
                    "task_ref": "t-existing",
                    "anomaly_ref": ANOMALY["anomaly_ref"],
                    "field_id": ANOMALY["field_id"],
                    "season_id": ANOMALY["season_id"],
                }
            },
        )

    _route_to(monkeypatch, handler)
    with pytest.raises(TaskAlreadyExists, match="task_service_rejected:409") as caught:
        await GroundVerificationBridge("http://fm").create_scouting_task(
            anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="f" * 64
        )
    assert caught.value.task_ref == "urn:sahool:task:t-existing", caught.value.task_ref


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replacement",
    [
        {"code": "idempotency_key_reused_with_different_request"},
        {"field_id": "fld_other"},
        {"season_id": "sea_other"},
        {"anomaly_ref": "urn:sahool:anomaly:anomaly_2"},
        {"season_id": None},
    ],
)
async def test_conflict_requires_the_owner_to_confirm_the_same_scope(
    monkeypatch, service_env, replacement
):
    async def handler(request):
        detail = {
            "code": "anomaly_already_has_task",
            "task_ref": "t-existing",
            "anomaly_ref": ANOMALY["anomaly_ref"],
            "field_id": ANOMALY["field_id"],
            "season_id": ANOMALY["season_id"],
            **replacement,
        }
        return httpx.Response(409, json={"detail": detail})

    _route_to(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="task_service_rejected:409") as caught:
        await GroundVerificationBridge("http://fm").create_scouting_task(
            anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="f" * 64
        )
    assert type(caught.value) is RuntimeError


@pytest.mark.asyncio
async def test_an_unreadable_2xx_body_is_unconfirmed_not_a_crash(monkeypatch, service_env):
    async def handler(request):
        return httpx.Response(201, content=b"<html>proxy</html>")

    _route_to(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="task_service_persistence_unconfirmed") as caught:
        await GroundVerificationBridge("http://fm").create_scouting_task(
            anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="f" * 64
        )
    assert caught.value.__cause__ is None, "a log of the chain would hold the body"


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [None, "", " ", "urn:sahool:task:", True, 1.5, ["t"], {}])
async def test_an_answer_that_names_no_task_names_none(monkeypatch, service_env, named):
    """A null became the task "urn:sahool:task:None", attached to the anomaly for good."""
    listed = {**ANOMALY, "task_ref": named}

    async def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"items": [listed]})
        return httpx.Response(201, json={"persisted": True, "task_ref": named})

    _route_to(monkeypatch, handler)
    bridge = GroundVerificationBridge("http://fm")
    with pytest.raises(RuntimeError, match="task_service_status_unreadable"):
        await bridge.find_scouting_task(anomaly=ANOMALY, tenant_id=TENANT)
    with pytest.raises(RuntimeError, match="task_service_missing_task_ref"):
        await bridge.create_scouting_task(
            anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="f" * 64
        )
    listed["task_ref"] = 17  # a number is a name
    found = await bridge.find_scouting_task(anomaly=ANOMALY, tenant_id=TENANT)
    assert found == "urn:sahool:task:17"


@pytest.mark.asyncio
async def test_an_anomaly_of_another_tenant_is_refused(monkeypatch, service_env):
    async def handler(request):
        raise AssertionError("a tenant mismatch must not reach the owner")

    _route_to(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="task_service_tenant_mismatch"):
        await GroundVerificationBridge("http://fm").create_scouting_task(
            anomaly={**ANOMALY, "tenant_id": "22222222-2222-4222-8222-222222222222"},
            tenant_id=TENANT,
            idempotency_key="e" * 64,
        )


def _key(anomaly_ref: str) -> str:
    return hashlib.sha256(f"{anomaly_ref}|verification".encode()).hexdigest()


@pytest.fixture
def route(monkeypatch, tmp_path):
    """The verification route over the real SQLite anomaly store (no stubbed store)."""
    import main
    import routers.anomalies as anomalies
    from anomaly_runtime import AnomalyStoreFacade
    from anomaly_store import AnomalyStore

    backend = AnomalyStore(str(tmp_path / "anomalies.db"))
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": TENANT})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: claims["tenant_id"])
    monkeypatch.setattr(anomalies, "_store", AnomalyStoreFacade(backend))
    detected = backend.upsert_detected(dict(ANOMALY))
    assert detected["aggregate_version"] == 1, detected
    return anomalies, backend


class _Bridge:
    """The bridge's function, recording calls; ``during`` runs while the task is dispatched."""

    def __init__(self, task_ref="urn:sahool:task:t-1", *, error=None, during=None):
        self.task_ref, self.error, self.during, self.calls = task_ref, error, during, []

    async def create_scouting_task(self, **kwargs):
        self.calls.append(kwargs)
        if self.during is not None:
            self.during()
        if isinstance(self.error, Exception):
            raise self.error
        if self.error is not None:
            raise RuntimeError(self.error)
        return type("R", (), {"task_ref": self.task_ref})()

    async def find_scouting_task(self, **kwargs):
        return None


async def _request(anomalies, version):
    from anomaly_requests import VerificationRequest

    return await anomalies.request_ground_verification(
        ANOMALY["anomaly_ref"],
        VerificationRequest(expected_version=version),
        authorization="Bearer user-jwt",
        token=object(),
    )


async def test_the_verification_route_passes_the_verified_tenant_and_stores_the_task_ref(
    monkeypatch, route
):
    """routers/anomalies.py hands the bridge the JWT-verified tenant and records its task_ref."""
    anomalies, backend = route
    bridge = _Bridge()
    monkeypatch.setattr(anomalies, "_bridge", bridge)
    result = await _request(anomalies, 1)
    (call,) = bridge.calls
    assert call["tenant_id"] == TENANT, call
    assert "authorization" not in call, "the user's bearer is not handed to the bridge"
    assert call["idempotency_key"] == _key(ANOMALY["anomaly_ref"]), (
        "one deterministic key per anomaly, so a retry replays"
    )
    assert result["status"] == "verification_requested", result
    assert result["task_ref"] == "urn:sahool:task:t-1", result
    reservation = result["payload"]["verification_reservation"]
    assert reservation["state"] == "attached", reservation
    assert reservation["prior_status"] == "detected", reservation
    assert backend.get(ANOMALY["anomaly_ref"])["task_ref"] == "urn:sahool:task:t-1", (
        "the task is attached in the store, not only in the response"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "version", "task_ref", "reason"),
    [
        ("resolved", 1, None, "invalid_transition:resolved->verification_requested"),
        ("confirmed", 1, None, "invalid_transition:confirmed->verification_requested"),
        ("rejected", 1, None, "invalid_transition:rejected->verification_requested"),
        ("verification_requested", 1, "urn:sahool:task:t-0", "invalid_transition"),
        ("detected", 2, None, "aggregate_version_conflict"),
        ("inconclusive", 1, "urn:sahool:task:t-0", "reverification_not_supported"),
    ],
)
async def test_a_refused_verification_creates_no_field_task(
    monkeypatch, status, version, task_ref, reason
):
    """Review MEDIUM (W1-20): the lifecycle check runs before the bridge, so a request the
    anomaly lifecycle refuses never stores an orphan scouting task in field-management."""
    import main
    import routers.anomalies as anomalies
    from fastapi import HTTPException

    record = {
        "anomaly_ref": ANOMALY["anomaly_ref"],
        "tenant_id": TENANT,
        "payload": ANOMALY,
        "status": status,
        "aggregate_version": version,
        "task_ref": task_ref,
    }
    calls = []

    class Store:  # the anomaly store's functions, not a database connection
        async def get(self, ref, *, tenant_id):
            return record

        async def reserve_verification(self, ref, **kwargs):
            calls.append("reserve")
            raise AssertionError("no reservation may be taken for a refused request")

        async def transition(self, ref, status, **kwargs):
            calls.append("transition")
            raise AssertionError("no transition may run for a refused request")

    bridge = _Bridge("urn:sahool:task:t-orphan")
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": TENANT})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: claims["tenant_id"])
    monkeypatch.setattr(anomalies, "_store", Store())
    monkeypatch.setattr(anomalies, "_bridge", bridge)
    with pytest.raises(HTTPException) as caught:
        await _request(anomalies, 1)
    assert caught.value.status_code == 409, caught.value.detail
    assert reason in str(caught.value.detail), caught.value.detail
    assert calls == [] and bridge.calls == [], (
        f"no field task, reservation or transition for a refused request: {calls} {bridge.calls}"
    )


def test_the_verification_sources_follow_the_lifecycle():
    import routers.anomalies as anomalies

    assert anomalies._VERIFICATION_SOURCES == {"detected", "triaged", "inconclusive"}, (
        "only states the lifecycle lets move to verification_requested may reach the bridge"
    )


# --- SCOUTING-ANOMALY-VERIFY-RACE-ORPHAN-TASK-01: reserve before dispatch -------------------


async def test_a_concurrent_resolve_during_dispatch_cannot_strand_the_task(monkeypatch, route):
    """The anomaly is reserved against the expected version before the task is dispatched, so
    a resolve racing the dispatch (with the version it read, or with the current one) is refused
    and the stored task ends attached. Before the fix the resolve won and the task was left
    pending in field-management with no anomaly pointing at it."""
    from anomaly_store import InvalidTransition

    anomalies, backend = route
    ref = ANOMALY["anomaly_ref"]
    refused = []

    def concurrent_resolve():
        for version in (1, backend.get(ref)["aggregate_version"]):
            try:
                backend.transition(ref, "resolved", expected_version=version, tenant_id=TENANT)
            except InvalidTransition as exc:
                refused.append(str(exc))

    monkeypatch.setattr(
        anomalies, "_bridge", _Bridge("urn:sahool:task:t-raced", during=concurrent_resolve)
    )
    result = await _request(anomalies, 1)
    assert len(refused) == 2, f"both racing resolves must be refused, got {refused}"
    assert "verification_reservation_pending" in refused, refused
    stored = backend.get(ref)
    assert stored["status"] == "verification_requested", stored
    assert stored["task_ref"] == "urn:sahool:task:t-raced", "the dispatched task is attached"
    assert result["task_ref"] == stored["task_ref"], result


async def test_a_verification_result_during_dispatch_is_refused(monkeypatch, route):
    """No result callback may close the anomaly while its task has not been attached yet."""
    from anomaly_store import InvalidTransition

    anomalies, backend = route
    ref = ANOMALY["anomaly_ref"]
    seen = []

    def concurrent_result():
        current = backend.get(ref)
        try:
            backend.transition(
                ref, "rejected", expected_version=current["aggregate_version"], tenant_id=TENANT
            )
        except InvalidTransition as exc:
            seen.append(str(exc))

    monkeypatch.setattr(anomalies, "_bridge", _Bridge(during=concurrent_result))
    await _request(anomalies, 1)
    assert seen == ["verification_reservation_pending"], seen
    assert backend.get(ref)["status"] == "verification_requested", "not closed under the dispatch"


@pytest.mark.parametrize(
    "error",
    [
        "task_service_not_configured",
        "task_service_rejected:422",
        "task_service_rejected:403",
        "task_service_tenant_assertion_unavailable",
    ],
)
async def test_a_bridge_failure_that_stored_nothing_restores_the_prior_state(
    monkeypatch, route, error
):
    from fastapi import HTTPException

    anomalies, backend = route
    ref = ANOMALY["anomaly_ref"]
    backend.transition(ref, "triaged", expected_version=1, tenant_id=TENANT)
    monkeypatch.setattr(anomalies, "_bridge", _Bridge(error=error))
    with pytest.raises(HTTPException) as caught:
        await _request(anomalies, 2)
    assert caught.value.status_code == 424, caught.value.detail
    assert caught.value.detail == {
        "code": "verification_dispatch_failed",
        "reason": error,
        "reservation": "released",
    }, caught.value.detail
    stored = backend.get(ref)
    assert stored["status"] == "triaged", f"the prior state returns: {stored}"
    assert not stored["task_ref"], stored
    assert "verification_reservation" not in stored["payload"], stored["payload"]
    assert stored["payload"]["verification_reservation_released"]["reason"] == error, stored
    # The anomaly is open again: it can be resolved, or verified with its current version.
    monkeypatch.setattr(anomalies, "_bridge", _Bridge("urn:sahool:task:t-2"))
    retried = await _request(anomalies, stored["aggregate_version"])
    assert retried["task_ref"] == "urn:sahool:task:t-2", retried


async def test_an_ambiguous_bridge_failure_keeps_the_reservation_until_a_replay_attaches(
    monkeypatch, route
):
    """A transport failure may come after the owner stored the task. The reservation is kept, so
    the anomaly cannot be closed under a possibly stored task; a retry with the original version
    replays the same key and attaches the same task."""
    from anomaly_store import InvalidTransition
    from fastapi import HTTPException

    anomalies, backend = route
    ref = ANOMALY["anomaly_ref"]
    monkeypatch.setattr(anomalies, "_bridge", _Bridge(error="task_service_unavailable"))
    with pytest.raises(HTTPException) as caught:
        await _request(anomalies, 1)
    assert caught.value.status_code == 424, caught.value.detail
    assert caught.value.detail["reservation"] == "pending", caught.value.detail
    pending = backend.get(ref)
    assert pending["payload"]["verification_reservation"]["state"] == "pending", pending
    with pytest.raises(InvalidTransition, match="verification_reservation_pending"):
        backend.transition(
            ref, "resolved", expected_version=pending["aggregate_version"], tenant_id=TENANT
        )
    bridge = _Bridge("urn:sahool:task:t-replayed")
    monkeypatch.setattr(anomalies, "_bridge", bridge)
    resumed = await _request(anomalies, 1)
    assert [c["idempotency_key"] for c in bridge.calls] == [_key(ref)], bridge.calls
    assert resumed["task_ref"] == "urn:sahool:task:t-replayed", resumed
    assert resumed["payload"]["verification_reservation"]["state"] == "attached", resumed


async def test_a_replay_after_success_returns_the_same_task(monkeypatch, route):
    anomalies, backend = route
    monkeypatch.setattr(anomalies, "_bridge", _Bridge("urn:sahool:task:t-once"))
    first = await _request(anomalies, 1)
    replay_bridge = _Bridge("urn:sahool:task:t-other")
    monkeypatch.setattr(anomalies, "_bridge", replay_bridge)
    replay = await _request(anomalies, 1)
    assert replay["task_ref"] == first["task_ref"] == "urn:sahool:task:t-once", replay
    assert replay["aggregate_version"] == first["aggregate_version"], "a replay writes nothing"
    assert replay_bridge.calls == [], "a finished request is not dispatched again"


async def test_an_attach_failure_is_an_explicit_409_and_a_retry_attaches(monkeypatch, route):
    """The task is stored but the attach fails (a store failure or a concurrent holder). The
    caller gets the explicit lifecycle conflict naming the task; the reservation stays pending,
    so nothing can close the anomaly, and a retry attaches the same task."""
    from anomaly_store import InvalidTransition
    from fastapi import HTTPException

    anomalies, backend = route
    ref = ANOMALY["anomaly_ref"]
    real_attach = backend.attach_verification_task

    def failing_attach(*args, **kwargs):
        raise InvalidTransition("aggregate_version_conflict")

    monkeypatch.setattr(backend, "attach_verification_task", failing_attach)
    monkeypatch.setattr(anomalies, "_bridge", _Bridge("urn:sahool:task:t-stored"))
    with pytest.raises(HTTPException) as caught:
        await _request(anomalies, 1)
    assert caught.value.status_code == 409, caught.value.detail
    assert caught.value.detail == {
        "code": "verification_lifecycle_conflict",
        "reason": "aggregate_version_conflict",
        "task_ref": "urn:sahool:task:t-stored",
        "task_attached": False,
    }, caught.value.detail
    assert backend.get(ref)["payload"]["verification_reservation"]["state"] == "pending", (
        "the reservation still holds the anomaly"
    )
    monkeypatch.setattr(backend, "attach_verification_task", real_attach)
    resumed = await _request(anomalies, 1)
    assert resumed["task_ref"] == "urn:sahool:task:t-stored", resumed


class _Signal:
    """A required-verification signal as anomaly_engine.detect_signals returns it."""

    def __init__(self, observation):
        self.primary_observation_ref = f"urn:sahool:observation:{observation}"
        self.signal_type = "ndvi_decline"
        self.verification_requirement = "required"

    def to_dict(self):
        return {
            "primary_observation_ref": self.primary_observation_ref,
            "signal_type": self.signal_type,
            "verification_requirement": self.verification_requirement,
        }


async def test_automatic_verification_reports_a_lifecycle_conflict_and_keeps_going(
    monkeypatch, tmp_path
):
    """Review W1-20 (g/B): on the detect route a lifecycle conflict used to escape as an
    unhandled InvalidTransition (HTTP 500) and drop every other anomaly of the call. It is now
    reported on that anomaly, and the next anomaly is still verified. Since the reservation
    comes first, an anomaly moved by someone else is refused before any task is dispatched."""
    import main
    import routers.anomalies as anomalies
    from anomaly_requests import DetectRequest
    from anomaly_runtime import AnomalyStoreFacade
    from anomaly_store import AnomalyStore

    backend = AnomalyStore(str(tmp_path / "anomalies.db"))
    real_reserve = backend.reserve_verification

    def reserve_after_a_concurrent_triage(ref, **kwargs):
        if ref.endswith(":raced"):
            # Another request moved the anomaly between detection and the reservation.
            backend.transition(ref, "triaged", expected_version=1, tenant_id=TENANT)
        return real_reserve(ref, **kwargs)

    monkeypatch.setattr(backend, "reserve_verification", reserve_after_a_concurrent_triage)

    class Bridge:
        def __init__(self):
            self.calls = []

        async def create_scouting_task(self, *, anomaly, **kwargs):
            name = anomaly["anomaly_ref"].rsplit(":", 1)[1]
            self.calls.append(name)
            return type("R", (), {"task_ref": f"urn:sahool:task:{name}"})()

    async def baselines(field_id, request, token):
        return [{"stub": True}]

    def detect(**kwargs):
        return [_Signal("raced"), _Signal("calm")]

    original_upsert = backend.upsert_detected

    def upsert(payload):
        obs = payload["primary_observation_ref"].rsplit(":", 1)[1]
        return original_upsert({**ANOMALY, **payload, "anomaly_ref": f"urn:sahool:anomaly:{obs}"})

    monkeypatch.setattr(backend, "upsert_detected", upsert)
    bridge = Bridge()
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": TENANT})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: claims["tenant_id"])
    monkeypatch.setattr(anomalies, "_store", AnomalyStoreFacade(backend))
    monkeypatch.setattr(anomalies, "_bridge", bridge)
    monkeypatch.setattr(anomalies, "_baselines", baselines)
    monkeypatch.setattr(anomalies, "detect_signals", detect)
    result = await anomalies.detect_signal_anomalies(
        "fld_demo",
        DetectRequest(season_id="sea_demo", auto_request_verification=True),
        authorization="Bearer user-jwt",
        token=object(),
    )
    raced, calm = result["anomalies"]
    assert raced["verification_lifecycle_conflict"] == {
        "code": "verification_lifecycle_conflict",
        "reason": "aggregate_version_conflict",
        "task_ref": None,
        "task_attached": False,
    }, raced
    assert not raced["task_ref"], raced
    assert calm["status"] == "verification_requested", calm
    assert calm["task_ref"] == "urn:sahool:task:calm", calm
    assert "current_evaluation" in calm, "the evaluation travels with the attached record"
    assert bridge.calls == ["calm"], f"no task is dispatched for the raced anomaly: {bridge.calls}"


@pytest.mark.parametrize(
    "error",
    [
        "task_service_unavailable",
        "task_service_rejected:503",
        "task_service_rejected:500",
        "task_service_rejected:409",
        "task_service_persistence_unconfirmed",
        "task_service_missing_task_ref",
    ],
)
async def test_a_failure_that_may_have_stored_a_task_keeps_the_reservation(
    monkeypatch, route, error
):
    """A 5xx, a 409 (the owner already holds a task for this anomaly) or a processed 2xx that
    does not confirm the task may each leave a stored task behind: the reservation is kept and
    the detail names the version that resumes it."""
    from fastapi import HTTPException

    anomalies, backend = route
    monkeypatch.setattr(anomalies, "_bridge", _Bridge(error=error))
    with pytest.raises(HTTPException) as caught:
        await _request(anomalies, 1)
    pending = backend.get(ANOMALY["anomaly_ref"])
    assert caught.value.status_code == 424, caught.value.detail
    assert caught.value.detail == {
        "code": "verification_dispatch_failed",
        "reason": error,
        "reservation": "pending",
        "resume_expected_version": pending["aggregate_version"],
    }, caught.value.detail
    assert pending["payload"]["verification_reservation"]["state"] == "pending", pending


async def test_a_pending_reservation_resumes_with_the_current_version(monkeypatch, route):
    """Review of SCOUTING-ANOMALY-VERIFY-RACE-ORPHAN-TASK-01: the version the reservation was
    taken from was the only way back in, and nothing showed it. A request with the version the
    anomaly has now (the one the 424 detail names) resumes the same reservation and key."""
    from fastapi import HTTPException

    anomalies, backend = route
    ref = ANOMALY["anomaly_ref"]
    monkeypatch.setattr(anomalies, "_bridge", _Bridge(error="task_service_rejected:503"))
    with pytest.raises(HTTPException) as caught:
        await _request(anomalies, 1)
    current = caught.value.detail["resume_expected_version"]
    assert current == backend.get(ref)["aggregate_version"] != 1, caught.value.detail
    bridge = _Bridge("urn:sahool:task:t-resumed")
    monkeypatch.setattr(anomalies, "_bridge", bridge)
    resumed = await _request(anomalies, current)
    assert [c["idempotency_key"] for c in bridge.calls] == [_key(ref)], bridge.calls
    assert resumed["task_ref"] == "urn:sahool:task:t-resumed", resumed
    assert resumed["payload"]["verification_reservation"]["state"] == "attached", resumed
    # A stale version that is neither the reserved nor the current one is still refused.
    with pytest.raises(HTTPException) as stale:
        await _request(anomalies, current)
    assert stale.value.status_code == 409, stale.value.detail


async def test_a_409_naming_the_existing_task_attaches_it(monkeypatch, route):
    """The owner keeps one task per anomaly; when it answers 409 with that task's ref, the
    reservation attaches it instead of staying pending behind a refusal every replay repeats."""
    from ground_verification_bridge import TaskAlreadyExists

    anomalies, backend = route
    monkeypatch.setattr(
        anomalies, "_bridge", _Bridge(error=TaskAlreadyExists("urn:sahool:task:t-existing"))
    )
    attached = await _request(anomalies, 1)
    assert attached["task_ref"] == "urn:sahool:task:t-existing", attached
    assert attached["payload"]["verification_reservation"]["state"] == "attached", attached
    assert backend.get(ANOMALY["anomaly_ref"])["task_ref"] == "urn:sahool:task:t-existing", (
        "the existing task is stored on the anomaly"
    )


async def test_detect_resumes_a_reservation_left_by_a_transient_outage(monkeypatch, tmp_path):
    """Review reproduction: auto-verification met a 503, the reservation stayed pending, and
    the next detect skipped the anomaly because it was already verification_requested, so it
    stayed locked with no task. Detect now resumes the reservation with the same key."""
    import main
    import routers.anomalies as anomalies
    from anomaly_requests import DetectRequest
    from anomaly_runtime import AnomalyStoreFacade
    from anomaly_store import AnomalyStore

    backend = AnomalyStore(str(tmp_path / "anomalies.db"))
    original_upsert = backend.upsert_detected

    def upsert(payload):
        return original_upsert({**ANOMALY, **payload})

    async def baselines(field_id, request, token):
        return [{"stub": True}]

    monkeypatch.setattr(backend, "upsert_detected", upsert)
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": TENANT})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: claims["tenant_id"])
    monkeypatch.setattr(anomalies, "_store", AnomalyStoreFacade(backend))
    monkeypatch.setattr(anomalies, "_baselines", baselines)
    monkeypatch.setattr(anomalies, "detect_signals", lambda **kwargs: [_Signal("outage")])

    async def detect():
        return await anomalies.detect_signal_anomalies(
            "fld_demo",
            DetectRequest(season_id="sea_demo", auto_request_verification=True),
            authorization="Bearer user-jwt",
            token=object(),
        )

    failing = _Bridge(error="task_service_rejected:503")
    monkeypatch.setattr(anomalies, "_bridge", failing)
    (first,) = (await detect())["anomalies"]
    assert first["verification_reservation_outcome"] == "pending", first
    assert first["status"] == "verification_requested" and not first["task_ref"], first
    healthy = _Bridge("urn:sahool:task:t-after-outage")
    monkeypatch.setattr(anomalies, "_bridge", healthy)
    (second,) = (await detect())["anomalies"]
    ref = ANOMALY["anomaly_ref"]
    assert [c["idempotency_key"] for c in healthy.calls] == [_key(ref)], healthy.calls
    assert failing.calls[0]["idempotency_key"] == _key(ref), "the same key is replayed"
    assert second["task_ref"] == "urn:sahool:task:t-after-outage", second
    stored = backend.get(ref)
    assert stored["payload"]["verification_reservation"]["state"] == "attached", stored
    # The anomaly is no longer locked: its verification result is accepted.
    closed = backend.transition(
        ref, "rejected", expected_version=stored["aggregate_version"], tenant_id=TENANT
    )
    assert closed["status"] == "rejected", closed
    (third,) = (await detect())["anomalies"]
    assert len(healthy.calls) == 1, "a closed anomaly is not dispatched again"
    assert third["status"] == "rejected", third


_TERMS = ("severity", "verification_deadline", "reason_codes")


def _terms(evaluation):
    return {name: evaluation[name] for name in _TERMS}


@pytest.fixture
def scouting(monkeypatch, tmp_path):
    """The detect route over a real store: `measure` sets the baseline, `ask` dispatches."""
    from types import SimpleNamespace

    import main
    import routers.anomalies as anomalies
    from anomaly_engine import detect_signals
    from anomaly_requests import DetectRequest
    from anomaly_runtime import AnomalyStoreFacade
    from anomaly_store import AnomalyStore

    backend = AnomalyStore(str(tmp_path / "anomalies.db"))
    found = {}

    async def baselines(field_id, request, token):
        return [
            {
                "baseline_type": found["baseline_type"],
                "deviation": "-0.05",
                "deviation_percent": str(found["percent"]),
                "expected_confidence": "0.9",
                "primary_observation_ref": "urn:sahool:observation:latest",
                "baseline_run_ref": "urn:sahool:processing-run:run_1",
            }
        ]

    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": TENANT})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: claims["tenant_id"])
    monkeypatch.setattr(anomalies, "_store", AnomalyStoreFacade(backend))
    monkeypatch.setattr(anomalies, "_baselines", baselines)
    monkeypatch.setattr(anomalies, "detect_signals", detect_signals)

    async def detect(auto=True, bridge=None):
        monkeypatch.setattr(anomalies, "_bridge", bridge)
        (record,) = (
            await anomalies.detect_signal_anomalies(
                "fld_demo",
                DetectRequest(season_id="sea_demo", auto_request_verification=auto),
                authorization="Bearer user-jwt",
                token=object(),
            )
        )["anomalies"]
        return record

    return SimpleNamespace(
        detect=detect,
        measure=lambda baseline_type, percent: found.update(
            baseline_type=baseline_type, percent=percent
        ),
        store=backend,
        routes=anomalies,
    )


async def test_the_visit_carries_the_evaluation_that_asked_for_it(scouting):
    """The anomaly was first seen as a mild drop; a later baseline makes it critical and asks for
    the visit. The task was sent with the first terms: low priority, three days instead of one.
    A retry sends the very same terms, or the owner refuses its key."""
    scouting.measure("previous_valid", -10)
    first = await scouting.detect(False)
    assert first["payload"]["severity"] == "low", first
    scouting.measure("same_phenological_stage", -40)
    failing = _Bridge(error="task_service_rejected:503")
    asked = _terms((await scouting.detect(bridge=failing))["current_evaluation"])
    # Milder again by the time of the retry: what was asked for does not change with it.
    scouting.measure("previous_valid", -10)
    healthy = _Bridge("urn:sahool:task:t1")
    done = await scouting.detect(bridge=healthy)
    sent = [_terms(call["anomaly"]) for call in (*failing.calls, *healthy.calls)]
    assert sent == [asked] * 2, sent
    assert asked["severity"] == "critical", sent
    assert "baseline:same_phenological_stage" in asked["reason_codes"], sent
    # The anomaly itself keeps what it was first detected with, and says what asked for the visit.
    assert done["payload"]["severity"] == "low" and done["task_ref"] == "urn:sahool:task:t1", done
    assert _terms(done["payload"]["verification_reservation"]["evaluation"]) == asked, done


async def test_a_visit_given_back_is_asked_for_again_on_the_newest_terms(scouting):
    """404: the owner stored nothing, so the next request may carry other terms, never milder ones.
    One that brings none (a person's request) keeps the last ones, not those of the first
    detection."""
    from anomaly_requests import VerificationRequest

    scouting.measure("previous_valid", -10)
    await scouting.detect(False)
    scouting.measure("same_phenological_stage", -25)
    refused = _Bridge(error="task_service_rejected:404")
    high = await scouting.detect(bridge=refused)
    assert high["status"] == "detected", high
    scouting.measure("same_phenological_stage", -40)
    critical = await scouting.detect(bridge=refused)
    sent = [_terms(call["anomaly"]) for call in refused.calls]
    assert sent == [_terms(r["current_evaluation"]) for r in (high, critical)], sent
    assert [item["severity"] for item in sent] == ["high", "critical"], sent

    healthy = _Bridge("urn:sahool:task:t1")
    scouting.routes._bridge = healthy
    await scouting.routes.request_ground_verification(
        critical["anomaly_ref"],
        VerificationRequest(expected_version=critical["aggregate_version"]),
        authorization="Bearer user-jwt",
        token=object(),
    )
    assert [_terms(call["anomaly"]) for call in healthy.calls] == sent[1:], healthy.calls


T0 = datetime(2026, 12, 27, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)


class _Owner:
    """field-management's scouting routes: one task per key, a replay answers with it, the same
    key with another body is 409, and a list by anomaly. ``answer`` is the status it gives."""

    def __init__(self):
        self.answer, self.stores, self.posts, self.reads, self.tasks = 201, True, [], [], {}
        self.listing = None
        self.before_post = None

    def __call__(self, request):
        key = request.headers.get("idempotency-key")
        if request.method == "GET":
            scope = dict(request.url.params)
            self.reads.append(scope)
            if self.listing is not None:
                return self.listing
            items = [
                {**body, "task_ref": f"urn:sahool:task:{name}"}
                for name, body in self.tasks.items()
                if all(body[field] == value for field, value in scope.items())
            ]
            return httpx.Response(200, json={"items": items})
        body = json.loads(request.content)
        self.posts.append(body)
        if self.before_post:
            self.before_post()
        if self.stores:
            if self.tasks.setdefault(key, body) != body:
                detail = {"code": "idempotency_key_reused_with_different_request"}
                return httpx.Response(409, json={"detail": detail})
        if self.answer != 201:
            return httpx.Response(self.answer, json={"detail": "x"})
        return httpx.Response(201, json={"persisted": True, "task_ref": f"urn:sahool:task:{key}"})


@pytest.fixture
def visits(scouting, monkeypatch, service_env):
    """The routes, the store and the bridge as they are; the owner behind HTTP; one clock."""
    import anomaly_engine
    import anomaly_store
    from anomaly_requests import VerificationRequest

    clock = {"now": T0}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(anomaly_store, "datetime", Clock)
    monkeypatch.setattr(anomaly_engine, "datetime", Clock)
    owner = _Owner()
    _route_to(monkeypatch, lambda request: owner(request))
    bridge = GroundVerificationBridge("http://fm")

    async def ask(version=None):
        """A person's request: it brings no evaluation. The record, or the refusal's detail."""
        from fastapi import HTTPException

        monkeypatch.setattr(scouting.routes, "_bridge", bridge)
        (record,) = scouting.store.list(TENANT, "fld_demo", "sea_demo")
        try:
            return await scouting.routes.request_ground_verification(
                record["anomaly_ref"],
                VerificationRequest(expected_version=version or record["aggregate_version"]),
                authorization="Bearer user-jwt",
                token=object(),
            )
        except HTTPException as exc:
            return exc.detail

    async def critical_asked_at_t0(answer, stores):
        scouting.measure("same_phenological_stage", -40)
        owner.answer, owner.stores = answer, stores
        await scouting.detect(bridge=bridge)
        assert [post["priority"] for post in owner.posts] == ["critical"], owner.posts
        assert owner.posts[0]["verification_deadline"] == (T0 + 24 * HOUR).isoformat()
        owner.answer, owner.stores = 201, True

    scouting.owner, scouting.ask, scouting.asked = owner, ask, critical_asked_at_t0
    scouting.at = lambda hours: clock.update(now=T0 + hours * HOUR)
    scouting.bridge = bridge
    scouting.stored = lambda: scouting.store.list(TENANT, "fld_demo", "sea_demo")[0]
    return scouting


def _overdue_since(post):
    return [c.split(":", 1)[1] for c in post["reason_codes"] if c.startswith("visit_overdue_since")]


async def test_a_first_request_by_a_person_carries_the_newest_evaluation_and_names_it(visits):
    """No automatic request came before it. The task was sent on the first evaluation, priority 4
    and three days, although a critical one was known."""
    visits.measure("previous_valid", -10)
    first = await visits.detect(False)
    visits.at(1)
    visits.measure("same_phenological_stage", -40)
    newest = await visits.detect(False)
    assert newest["aggregate_version"] == 1, "a request being written now is not refused"
    visits.at(2)
    done = await visits.ask(version=1)
    (post,) = visits.owner.posts
    assert post["priority"] == "critical", post
    assert post["verification_deadline"] == (T0 + 25 * HOUR).isoformat(), post
    assert "baseline:same_phenological_stage" in post["reason_codes"], post
    asked_by = done["payload"]["verification_reservation"]["evaluation"]
    assert asked_by["detected_at"] == (T0 + HOUR).isoformat(), asked_by
    assert asked_by["severity"] == "critical", asked_by
    assert _terms(done["payload"]) == _terms(first["payload"]), "the first detection is not lost"


async def test_the_newest_evaluation_stands_whether_it_is_milder_or_the_first(visits):
    visits.measure("same_phenological_stage", -40)
    await visits.detect(False)
    visits.at(1)
    visits.measure("previous_valid", -10)
    await visits.detect(False)
    ref = visits.stored()["anomaly_ref"]
    # A detection that started earlier and finished later is not the newest.
    late = {**visits.stored()["payload"], "detected_at": T0.isoformat()}
    visits.store.record_evaluation(ref, evaluation=late, tenant_id=TENANT)
    await visits.ask()
    assert [post["priority"] for post in visits.owner.posts] == ["low"], visits.owner.posts


@pytest.mark.parametrize("automatic", [False, True])
async def test_a_visit_nobody_made_is_not_made_milder_by_a_later_reading(visits, automatic):
    """Critical at T0 and refused; milder against another baseline two days later; asked for
    again, by a person or by the detection itself."""
    await visits.asked(404, False)
    visits.at(48)
    visits.measure("previous_valid", -13 if automatic else -10)
    if automatic:
        await visits.detect(True, visits.bridge)
    else:
        await visits.detect(False)
        assert visits.stored()["payload"]["latest_evaluation"]["severity"] == "low"
        await visits.ask()
    assert len(visits.owner.posts) == 2, visits.owner.posts
    last = visits.owner.posts[-1]
    assert last["priority"] == "critical", last
    assert last["verification_deadline"] == (T0 + 72 * HOUR).isoformat(), last
    assert _overdue_since(last) == [(T0 + 24 * HOUR).isoformat()], last


async def test_a_visit_given_back_takes_the_newer_of_two_equal_readings(visits):
    await visits.asked(404, False)
    visits.at(1)
    visits.measure("same_phenological_stage", -45)
    await visits.detect(False)
    visits.measure("previous_valid", -45)
    await visits.detect(False)
    await visits.ask()
    assert "baseline:previous_valid" in visits.owner.posts[-1]["reason_codes"], visits.owner.posts


async def test_a_visit_already_asked_for_keeps_its_record_as_its_owner_read_it(visits):
    """field-management compares a digest of the whole record before it delivers a result."""
    await visits.asked(201, True)
    before = visits.stored()
    assert before["status"] == "verification_requested" and before["task_ref"], before
    visits.at(1)
    visits.measure("previous_valid", -10)
    await visits.detect(True, visits.bridge)
    assert visits.stored() == before


async def test_a_refused_visit_is_dated_from_the_day_it_is_asked_for_again(visits):
    """404 at T0, asked for again 48 h later: the 24 h limit had passed a day before."""
    await visits.asked(404, False)
    visits.at(48)
    visits.owner.answer, visits.owner.stores = 404, False
    assert (await visits.ask())["reservation"] == "released"
    visits.at(100)
    visits.owner.answer, visits.owner.stores = 201, True
    done = await visits.ask()
    again, last = visits.owner.posts[1:]
    assert again["verification_deadline"] == (T0 + 72 * HOUR).isoformat(), again
    assert last["verification_deadline"] == (T0 + 124 * HOUR).isoformat(), last
    # It is late, and says so: as urgent as it was, due since the first day.
    due = (T0 + 24 * HOUR).isoformat()
    for post in (again, last):
        assert post["priority"] == "critical" and _overdue_since(post) == [due], post
    evaluation = done["payload"]["verification_reservation"]["evaluation"]
    assert evaluation["visit_overdue_since"] == due, evaluation
    assert evaluation["detected_at"] == T0.isoformat(), "the evaluation itself is not renewed"
    assert visits.owner.reads == [], "the owner said no: there is nothing to ask it"


async def test_a_deadline_still_ahead_is_not_moved(visits):
    await visits.asked(404, False)
    visits.at(23)
    await visits.ask()
    assert visits.owner.posts[1] == visits.owner.posts[0], visits.owner.posts


async def test_a_new_detection_does_not_hide_that_the_visit_is_overdue(visits):
    await visits.asked(404, False)
    visits.at(48)
    await visits.detect(True, visits.bridge)
    last = visits.owner.posts[-1]
    assert last["verification_deadline"] == (T0 + 72 * HOUR).isoformat(), last
    assert _overdue_since(last) == [(T0 + 24 * HOUR).isoformat()], last


async def test_an_unanswered_visit_is_attached_when_its_owner_holds_it(visits):
    """503 after the task was stored: 48 h later that task is the visit, with its own terms."""
    await visits.asked(503, True)
    visits.at(48)
    done = await visits.ask()
    (stored,) = visits.owner.tasks
    assert done["task_ref"] == f"urn:sahool:task:{stored}", done
    assert len(visits.owner.posts) == 1, "it is not sent a second time"
    assert _overdue_since(done["payload"]["verification_reservation"]["evaluation"]) == []


async def test_an_unanswered_visit_is_dated_again_only_when_its_owner_holds_none(visits):
    await visits.asked(503, False)
    visits.at(48)
    visits.owner.answer, visits.owner.stores = 503, False
    refused = await visits.ask()
    visits.owner.answer, visits.owner.stores = 201, True
    visits.at(49)
    done = await visits.ask(refused["resume_expected_version"])
    first, second, third = visits.owner.posts
    assert second["verification_deadline"] == (T0 + 72 * HOUR).isoformat(), second
    assert second["priority"] == "critical", second
    assert _overdue_since(second) == [first["verification_deadline"]], second
    assert third == second, "the new terms are an attempt of their own, repeated as they were sent"
    ref = done["anomaly_ref"]
    assert visits.owner.reads == [
        {"field_id": "fld_demo", "season_id": "sea_demo", "anomaly_ref": ref}
    ]
    assert len(visits.owner.tasks) == 1 and done["task_ref"], done


async def test_an_unanswered_visit_not_yet_due_is_sent_again_as_it_was(visits):
    await visits.asked(503, True)
    visits.at(23)
    done = await visits.ask()
    assert done["task_ref"] and visits.owner.posts[0] == visits.owner.posts[1], done
    assert visits.owner.reads == []


async def test_a_reading_worse_than_the_first_but_not_than_the_request_changes_nothing(visits):
    """Low at first, asked for as critical and unanswered: the critical reading is no news."""
    visits.measure("previous_valid", -10)
    await visits.detect(False)
    visits.at(1)
    visits.measure("same_phenological_stage", -40)
    await visits.detect(False)
    visits.owner.answer, visits.owner.stores = 503, False
    await visits.ask()
    visits.owner.answer, visits.owner.stores = 201, True
    visits.at(2)
    done = await visits.ask()
    first, second = visits.owner.posts
    assert first["priority"] == "critical" and second == first
    assert done["task_ref"] and visits.owner.reads == []


@pytest.mark.parametrize("automatic", [False, True])
async def test_a_field_that_got_worse_while_nobody_knew_is_visited_as_such(visits, automatic):
    """Low at T0 and unanswered; critical an hour later. The visit went out as low, due days on."""
    visits.measure("previous_valid", -10)
    visits.owner.answer, visits.owner.stores = 503, False
    await visits.detect(False)
    await visits.ask()
    visits.owner.answer, visits.owner.stores = 201, True
    visits.at(1)
    visits.measure("same_phenological_stage", -40)
    if automatic:
        await visits.detect(True, visits.bridge)
    else:
        await visits.detect(False)
        await visits.ask()
    first, last = visits.owner.posts
    assert (first["priority"], last["priority"]) == ("low", "critical")
    assert last["verification_deadline"] == (T0 + 25 * HOUR).isoformat(), last
    assert _overdue_since(last) == [] and len(visits.owner.reads) == 1
    assert visits.stored()["task_ref"], visits.stored()


async def test_a_worse_reading_does_not_replace_the_task_its_owner_holds(visits):
    visits.measure("previous_valid", -10)
    visits.owner.answer, visits.owner.stores = 503, True
    await visits.detect(False)
    await visits.ask()
    visits.owner.answer = 201
    visits.at(1)
    visits.measure("same_phenological_stage", -40)
    await visits.detect(True, visits.bridge)
    assert len(visits.owner.posts) == 1 and len(visits.owner.tasks) == 1
    assert visits.stored()["task_ref"].endswith(next(iter(visits.owner.tasks)))


async def test_a_visit_overdue_and_worse_keeps_the_day_it_was_first_due(visits):
    visits.measure("previous_valid", -10)
    visits.owner.answer, visits.owner.stores = 503, False
    await visits.detect(False)
    await visits.ask()
    due = visits.owner.posts[0]["verification_deadline"]
    visits.owner.answer, visits.owner.stores = 201, True
    visits.at(24 * 30)
    visits.measure("same_phenological_stage", -40)
    await visits.detect(True, visits.bridge)
    last = visits.owner.posts[-1]
    assert last["priority"] == "critical" and _overdue_since(last) == [due], last
    assert last["verification_deadline"] == (T0 + (24 * 30 + 24) * HOUR).isoformat(), last


@pytest.mark.parametrize(
    "listing",
    [
        httpx.Response(503, json={"detail": "field task store unavailable"}),
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(200, content=b"<html>proxy</html>"),
        httpx.Response(200, json={"detail": "x"}),
        httpx.Response(200, json={"items": None}),
        httpx.Response(200, json={"items": [{"task_ref": "t", "anomaly_ref": "another"}]}),
    ],
)
async def test_while_the_owner_does_not_say_nothing_is_dated_or_sent(visits, listing):
    await visits.asked(503, False)
    before = visits.stored()
    visits.at(48)
    visits.owner.listing = listing
    detail = await visits.ask()
    assert detail["reservation"] == "pending", detail
    assert detail["reason"].startswith("task_service_"), detail
    assert len(visits.owner.posts) == 1, visits.owner.posts
    assert visits.stored() == before


async def test_a_first_attempt_that_lands_late_is_the_visit(visits):
    """It was stored between the owner's "none" and the new attempt, on the first terms. The
    conflict does not name it, and every retry met the same conflict."""
    await visits.asked(503, False)
    (first,) = visits.owner.posts
    visits.at(48)

    def lands():
        key = visits.routes._verification_key(first["anomaly_ref"])
        visits.owner.tasks.setdefault(key, first)

    visits.owner.before_post = lands
    done = await visits.ask()
    assert len(visits.owner.posts) == 2 and len(visits.owner.tasks) == 1, visits.owner.posts
    assert done["task_ref"] and done["task_ref"].endswith(next(iter(visits.owner.tasks))), done


async def test_the_owner_is_asked_with_service_credentials_for_that_method(
    monkeypatch, service_env
):
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, json={"items": []})

    _route_to(monkeypatch, handler)
    bridge = GroundVerificationBridge("http://fm")
    assert await bridge.find_scouting_task(anomaly=ANOMALY, tenant_id=TENANT) is None
    assert "authorization" not in seen and "idempotency-key" not in seen, seen
    verify_tenant_assertion(
        seen["x-tenant-assertion"],
        {"current": ASSERTION_KEY},
        "vegetation-analysis-service",
        TENANT,
        expected_method="GET",
        expected_path=SCOUTING_TASKS_PATH,
        expected_request_id=seen["x-request-id"],
    )


@pytest.mark.asyncio
async def test_two_tasks_for_one_anomaly_are_not_answered_with_the_first(monkeypatch, service_env):
    scope = {name: ANOMALY[name] for name in ("field_id", "season_id", "anomaly_ref")}
    held = [{"task_ref": "t-1", **scope}]
    _route_to(monkeypatch, lambda _: httpx.Response(200, json={"items": held}))
    bridge = GroundVerificationBridge("http://fm")
    found = await bridge.find_scouting_task(anomaly=ANOMALY, tenant_id=TENANT)
    assert found == "urn:sahool:task:t-1"
    held.append({"task_ref": "t-2", **scope})
    with pytest.raises(RuntimeError, match="task_service_status_unreadable"):
        await bridge.find_scouting_task(anomaly=ANOMALY, tenant_id=TENANT)


async def test_a_reservation_older_than_this_rule_is_retried_as_it_was_first_sent(scouting):
    """Its key may already have reached the owner with the terms of the stored anomaly."""
    scouting.measure("previous_valid", -10)
    first = await scouting.detect(False)
    scouting.store.reserve_verification(
        first["anomaly_ref"],
        expected_version=first["aggregate_version"],
        idempotency_key=scouting.routes._verification_key(first["anomaly_ref"]),
        tenant_id=TENANT,
    )
    scouting.measure("same_phenological_stage", -10)
    healthy = _Bridge("urn:sahool:task:t1")
    await scouting.detect(bridge=healthy)
    assert [_terms(c["anomaly"]) for c in healthy.calls] == [_terms(first["payload"])]


@pytest.mark.parametrize("route", ["baseline-comparisons", "signal-anomalies/detect"])
async def test_two_stages_for_one_image_are_the_requests_own_error(monkeypatch, route):
    """422, not 500: over the application, with the timeline the only thing replaced."""
    import main

    entry = {
        "indicator": {"code": "ndvi"},
        "observation_quality": {
            "gate_status": "passed",
            "valid_pixel_ratio": "0.9",
            "field_coverage_ratio": "0.9",
            "field_cloud_ratio": "0.1",
            "policy": {"use_case": "anomaly_detection", "policy_version": "2.0.0"},
            "score": "0.9",
        },
    }
    now = datetime.now(UTC)
    entries = [
        {
            **entry,
            "observation_ref": f"o{days}",
            "acquired_at": (now - timedelta(days=days)).isoformat(),
            "summary": {"mean": 0.5},
        }
        for days in (6, 1)
    ]
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://vegetation") as client:
        _route_to(monkeypatch, lambda _request: httpx.Response(200, json={"entries": entries}))
        monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": TENANT})
        monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: claims["tenant_id"])
        response = await client.post(
            f"/v1/fields/fld_demo/{route}",
            headers={"Authorization": "Bearer user-jwt"},
            json={
                "season_id": "sea_demo",
                "current_stage": "flowering",
                "stage_by_observation": {"o1": "maturity"},
            },
        )
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "growth_stage_conflict_for_current_observation"


def test_a_verification_request_cannot_name_a_priority():
    """It was accepted with 200 and never read."""
    from anomaly_requests import VerificationRequest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        VerificationRequest(expected_version=1, priority="critical")


@pytest.mark.parametrize(("percent", "signals"), [("0", 0), ("0.0004", 1), ("-0.0004", 1)])
def test_no_change_is_not_an_increase(percent, signals):
    from decimal import Decimal

    from anomaly_engine import detect_signals

    found = detect_signals(
        field_id="fld_demo",
        indicator="ndvi",
        comparisons=[
            {
                "baseline_type": "previous_valid",
                "deviation": str(Decimal(percent) / 200),
                "deviation_percent": percent,
                "expected_confidence": "0.9",
                "primary_observation_ref": "o",
                "baseline_run_ref": "r",
            }
        ],
        min_deviation_percent=Decimal("0"),
    )
    assert len(found) == signals, found


def _ask_for_imagery(url, token):
    from post_execution_bridge import PostExecutionBridge

    bridge = PostExecutionBridge()
    bridge.raster_url = url
    return bridge.schedule_follow_up(
        field_id="F",
        season_id="S",
        execution_request_id="E",
        authorization=token,
        tenant_id=TENANT,
        days_after=5,
        indicators=["ndvi"],
    )


def _tell_the_platform(url, token, what):
    from post_execution_bridge import PostExecutionBridge

    bridge = PostExecutionBridge()
    bridge.platform_url = url
    said = {"authorization": token, "tenant_id": TENANT, "payload": {}}
    if what == "verify":
        return bridge.verify_outcome(execution_request_id="E", verified_by="u", **said)
    return bridge.attribute_learning(outcome_id="O", attributed_by="u", **said)


def _bridge_call(asked, url, token):
    bridge = GroundVerificationBridge(url)
    if asked == "create":
        return bridge.create_scouting_task(
            anomaly=ANOMALY, tenant_id=TENANT, idempotency_key="a" * 64
        )
    if asked == "find":
        return bridge.find_scouting_task(anomaly=ANOMALY, tenant_id=TENANT)
    if asked == "imagery":
        return _ask_for_imagery(url, token)
    return _tell_the_platform(url, token, asked)


def _assert_safe_failure(error, caplog, marker):
    import traceback

    # A tracer may inspect the implicit exception even when traceback rendering hides it.
    assert error.__cause__ is None and error.__context__ is None
    assert marker not in "".join(traceback.format_exception(error))
    assert marker not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["create", "find", "imagery", "verify", "attribute"])
@pytest.mark.parametrize("suffix", ["\n", " ", "-é", "\r\n", "\t"])
async def test_a_malformed_token_is_not_in_the_error_or_its_causes(
    monkeypatch, service_env, suffix, asked, caplog
):
    """Reject the token before even httpcore's debug logger can quote it."""
    marker = "bad" + "-header-secret"
    token = marker + suffix
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", token)
    import asyncio

    connected = []

    def refuse(reader, writer):
        connected.append(True)
        writer.close()

    server = await asyncio.start_server(refuse, "127.0.0.1", 0)
    async with server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        reason = {
            "verify": "outcome_verification_unavailable",
            "attribute": "learning_attribution_unavailable",
            "imagery": "raster_follow_up_unavailable",
        }.get(asked, "task_service_unavailable")
        with (
            caplog.at_level("DEBUG"),
            pytest.raises(RuntimeError, match=f"^{reason}$") as caught,
        ):
            await _bridge_call(asked, url, token)
    assert not connected
    assert caught.value.__suppress_context__
    _assert_safe_failure(caught.value, caplog, marker)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "reason"),
    [
        ("find", "task_service_status_unreadable"),
        ("create", "task_service_persistence_unconfirmed"),
        ("imagery", "raster_follow_up_contract_mismatch"),
        ("verify", "outcome_verification_contract_mismatch"),
        ("attribute", "learning_attribution_contract_mismatch"),
    ],
)
@pytest.mark.parametrize(
    "failure", ["html", "bytes", "array", "deep", "object", "transport", "nonfinite", "surrogate"]
)
async def test_bridge_failure_keeps_body_and_credentials_out_of_trace(
    monkeypatch, service_env, caplog, asked, reason, failure
):
    marker = "response" + "-private-marker"
    calls = []

    async def handler(request):
        calls.append(request.method)
        if failure == "transport":
            raise httpx.ReadTimeout(marker, request=request)
        body = {
            "html": "<html>" + marker,
            "bytes": b"\xff" + marker.encode(),
            "array": json.dumps([marker]),
            "deep": "[" * 5000 + marker,
            "object": json.dumps({"detail": marker}),
            "nonfinite": b'{"items":[],"persisted":true,"task_id":"ok","outcome_id":"O","learning_attribution_id":"A","weight":NaN}',
            "surrogate": b'{"items":[],"persisted":true,"task_id":"ok","outcome_id":"O","learning_attribution_id":"A","label":"\\ud800"}',
        }[failure]
        return httpx.Response(202 if asked == "imagery" else 200, content=body)

    _route_to(monkeypatch, handler)
    pattern = "^[a-z_]+_unavailable$" if failure == "transport" else f"^{reason}$"
    with caplog.at_level("DEBUG"), pytest.raises(RuntimeError, match=pattern) as caught:
        await _bridge_call(asked, "http://test-owner", "Bearer test")
    assert calls == ["GET" if asked == "find" else "POST"]
    _assert_safe_failure(caught.value, caplog, marker)


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["imagery", "verify", "attribute"])
async def test_public_bridge_result_omits_internal_diagnostics(monkeypatch, asked):
    allowed = {
        "imagery": {
            "time_basis": "delivery_receipt_received_at",
            "due_at": "2026-12-30T12:00:00Z",
            "field_id": "F",
            "outcome_verified": False,
        },
        "verify": {"outcome_id": "O", "execution_request_id": "E", "success": False},
        "attribute": {"learning_attribution_id": "A", "outcome_id": "O", "replay": True},
    }[asked]

    async def handler(request):
        if asked == "imagery":
            allowed["request_id"] = request.headers["Idempotency-Key"]
        return httpx.Response(
            202 if asked == "imagery" else 200,
            json={**allowed, "debug": "internal trace", "headers": {"Authorization": "private"}},
        )

    _route_to(monkeypatch, handler)
    result = await _bridge_call(asked, "http://test-owner", "Bearer test")
    returned = result["request"] if asked == "imagery" else result
    assert returned == allowed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "reply"),
    [
        ("verify", {"execution_request_id": "other", "outcome_id": "O"}),
        ("attribute", {"learning_attribution_id": "A", "outcome_id": "other"}),
    ],
)
async def test_platform_reply_for_another_write_is_rejected(monkeypatch, asked, reply):
    async def handler(request):
        return httpx.Response(200, json=reply)

    _route_to(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="_contract_mismatch$"):
        await _bridge_call(asked, "http://test-owner", "Bearer test")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "payload", "operation"),
    [
        (
            "/v1/fields/F/post-execution-observations",
            {"execution_request_id": "E", "season_id": "S"},
            "raster_follow_up",
        ),
        (
            "/v1/execution-requests/E/remote-sensing-outcome",
            {
                "execution_plan_id": "P",
                "dispatch_authorization_id": "A",
                "decision_id": "D",
                "receipt_id": "R",
                "verification_state": "verified_failure",
                "evidence_snapshot_id": "S",
                "idempotency_key": "i",
            },
            "outcome_verification",
        ),
        (
            "/v1/outcomes/O/remote-sensing-attribution",
            {
                "model_id": "M",
                "label": "negative",
                "evidence_snapshot_id": "S",
                "idempotency_key": "i",
            },
            "learning_attribution",
        ),
    ],
)
async def test_unreadable_owner_reply_is_a_safe_424(monkeypatch, path, payload, operation, caplog):
    import main
    from fastapi import FastAPI
    from routers import outcomes

    app = FastAPI()
    app.include_router(outcomes.router)
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": TENANT})
    calls = []

    async def owner(request):
        calls.append(request.method)
        return httpx.Response(
            202 if operation == "raster_follow_up" else 200, content=b"\xffbody-private"
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test-service"
    ) as client:
        _route_to(monkeypatch, owner)
        headers = {
            "Authorization": "Bearer synthetic",
            "X-Verified-By": "U",
            "X-Attributed-By": "U",
        }
        with caplog.at_level("DEBUG"):
            response = await client.post(path, headers=headers, json=payload)
    assert calls == ["POST"]
    assert response.status_code == 424
    assert response.json() == {"detail": f"{operation}_contract_mismatch"}
    assert "body-private" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("what", "refused"),
    [("verify", "outcome_verification_rejected"), ("attribute", "learning_attribution_rejected")],
)
async def test_an_outcome_the_platform_refuses_is_not_taken_for_recorded(
    service_env, what, refused
):
    import asyncio

    async def forbid(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(forbid, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        with pytest.raises(RuntimeError, match=f"^{refused}:403$"):
            await _tell_the_platform(url, "canary", what)
