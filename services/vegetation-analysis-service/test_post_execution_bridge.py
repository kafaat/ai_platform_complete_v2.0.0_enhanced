import asyncio
import importlib.util
from pathlib import Path

import httpx
import pytest

MODULE = Path(__file__).with_name("post_execution_bridge.py")
spec = importlib.util.spec_from_file_location("post_execution_bridge", MODULE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_idempotency_is_deterministic():
    a = mod.PostExecutionBridge._idempotency("t", "f", "e", "2026-07-20")
    b = mod.PostExecutionBridge._idempotency("t", "f", "e", "2026-07-20")
    assert a == b and a.startswith("idmp_rs10_")


def test_follow_up_fails_closed(monkeypatch):
    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            return httpx.Response(503, request=httpx.Request("POST", "http://x"))

    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kwargs: Client())
    bridge = mod.PostExecutionBridge()
    with pytest.raises(RuntimeError, match="raster_follow_up_rejected:503"):
        asyncio.run(
            bridge.schedule_follow_up(
                field_id="fld_x",
                season_id="sea_x",
                execution_request_id="exe_x",
                authorization="Bearer x",
                tenant_id="00000000-0000-0000-0000-000000000001",
                days_after=5,
                indicators=["ndvi"],
            )
        )


def test_outcome_delegates_to_decision_service(monkeypatch):
    captured = {}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            captured["url"] = url
            captured["headers"] = kwargs["headers"]
            return httpx.Response(
                200,
                json={"accepted": True, "outcome_id": "out_1", "execution_request_id": "exe_1"},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kwargs: Client())
    result = asyncio.run(
        mod.PostExecutionBridge().verify_outcome(
            execution_request_id="exe_1",
            authorization="Bearer x",
            tenant_id="t",
            verified_by="usr_1",
            payload={"x": 1},
        )
    )
    assert result["accepted"] is True
    assert (
        captured["url"]
        == "http://sahool-platform:8000/api/v1/execution-requests/exe_1/verify-outcome"
    )
    assert captured["headers"]["Authorization"] == "Bearer x"
    assert "X-Verified-By" not in captured["headers"]
    assert "X-Tenant-Id" not in captured["headers"]


def test_attribution_uses_session_boundary_without_caller_actor(monkeypatch):
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(403, json={"detail": "permission denied"})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        mod.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "must-not-reach-user-boundary")
    with pytest.raises(RuntimeError, match="learning_attribution_rejected:403"):
        asyncio.run(
            mod.PostExecutionBridge().attribute_learning(
                outcome_id="out_1",
                authorization="Bearer user-jwt",
                tenant_id="t",
                attributed_by="forged-owner",
                payload={"idempotency_key": "request-1"},
            )
        )
    assert len(captured) == 1
    request = captured[0]
    assert (
        str(request.url) == "http://sahool-platform:8000/api/v1/outcomes/out_1/learning-attribution"
    )
    assert request.headers["Authorization"] == "Bearer user-jwt"
    assert "X-Attributed-By" not in request.headers
    assert "X-Tenant-Id" not in request.headers
    assert "must-not-reach-user-boundary" not in str(request.headers)


def _reply(monkeypatch, data):
    real = httpx.AsyncClient

    def serve(request):
        imagery = "imagery-ingestion-requests" in request.url.path
        if imagery:
            payload = {
                "request_id": request.headers["Idempotency-Key"],
                "time_basis": "delivery_receipt_received_at",
                "due_at": "2026-03-19T13:00:00Z",
                "field_id": "F",
                **data,
            }
            return httpx.Response(202, json=payload)
        return httpx.Response(200, json=data)

    monkeypatch.setattr(
        mod.httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(serve), **kwargs),
    )


async def _call(name):
    bridge = mod.PostExecutionBridge()
    request = {
        "authorization": "Bearer synthetic",
        "tenant_id": "00000000-0000-0000-0000-000000000001",
    }
    if name == "outcome_verification":
        return await bridge.verify_outcome(
            execution_request_id="E", verified_by="U", payload={}, **request
        )
    if name == "learning_attribution":
        return await bridge.attribute_learning(
            outcome_id="O", attributed_by="U", payload={}, **request
        )
    return await bridge.schedule_follow_up(
        field_id="F",
        season_id="S",
        execution_request_id="E",
        days_after=5,
        indicators=["ndvi"],
        **request,
    )


_SCENE = {
    "item_id": "s",
    "provider": "cdse",
    "datetime": "2026-03-19T14:00:00Z",
    "cloud_cover_pct": 0.0,
}
_JOB = {
    "indicator": "ndvi",
    "status": "planned",
    "run_id": 42,
    "item_id": 13,
    "reused_existing_job": False,
}
_RESULT = {"scene": _SCENE, "jobs": [_JOB], "observation_verified": False}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "data"),
    [
        ("outcome_verification", {"outcome_id": "O"}),
        (
            "outcome_verification",
            {
                "outcome_id": "O",
                "execution_request_id": "E",
                "success": {"debug": "private-canary"},
            },
        ),
        (
            "outcome_verification",
            {"outcome_id": "O", "execution_request_id": "E", "success": "false"},
        ),
        (
            "learning_attribution",
            {"learning_attribution_id": "A", "outcome_id": "O", "label": ["private-canary"]},
        ),
        (
            "learning_attribution",
            {"learning_attribution_id": "A", "outcome_id": "O", "weight": True},
        ),
        (
            "raster_follow_up",
            {"result": {**_RESULT, "scene": {**_SCENE, "provider": {"debug": "private-canary"}}}},
        ),
        (
            "raster_follow_up",
            {"result": {**_RESULT, "jobs": [{**_JOB, "status": ["private-canary"]}]}},
        ),
        ("raster_follow_up", {"result": {**_RESULT, "jobs": {"debug": "private-canary"}}}),
        ("raster_follow_up", {"result": ["private-canary"]}),
        ("raster_follow_up", {"field_id": "G"}),
    ],
)
async def test_public_reply_rejects_missing_identity_or_wrong_types(
    monkeypatch, operation, data, caplog
):
    _reply(monkeypatch, data)
    with pytest.raises(RuntimeError, match=f"^{operation}_contract_mismatch$") as exc:
        await _call(operation)
    assert exc.value.__context__ is exc.value.__cause__ is None
    assert "private-canary" not in caplog.text


@pytest.mark.asyncio
async def test_follow_up_only_projects_known_scene_and_job_fields(monkeypatch):
    diagnostics = {"debug": {"headers": {"Authorization": "private-canary"}}}
    result = {
        **_RESULT,
        **diagnostics,
        "scene": {**_SCENE, **diagnostics},
        "jobs": [{**_JOB, **diagnostics}],
    }
    _reply(monkeypatch, {"result": result})
    answer = await _call("raster_follow_up")
    assert answer["request"]["result"] == _RESULT
    assert "private-canary" not in str(answer)


@pytest.mark.parametrize("status", [201, 204, 206, 302])
async def test_another_success_status_than_the_agreed_one_is_not_success(status):
    async def ask(code):
        async def send():
            return httpx.Response(code, json={"field_id": "F"})

        return await mod.PostExecutionBridge()._post(send, {}, "raster_follow_up")

    assert await ask(200) == {"field_id": "F"}
    with pytest.raises(RuntimeError, match="contract_mismatch"):
        await ask(status)
