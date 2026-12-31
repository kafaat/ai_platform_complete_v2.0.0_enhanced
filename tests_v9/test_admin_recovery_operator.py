"""Exceptional admin operations use bounded grants and review-bound requeue."""

from __future__ import annotations

import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from functools import partial

import httpx
import pytest

from scripts.ops import admin_recovery as operator

pytestmark = pytest.mark.unit
TENANT = "3c4db4be-4b97-4f6a-afd2-0f041597567d"
TARGET = "037c146a-722a-4316-b1d9-7914739b24ec"
BASE = "/api/v1/admin/break-glass"
EVENTS = "/api/v1/admin/events/dead-letter"
OUTBOX = "/api/v1/admin/outbox/dead-letter"


@pytest.fixture
def cli(monkeypatch, capsys, caplog):
    bearer = secrets.token_hex()
    monkeypatch.setenv("SAHOOL_OPERATOR_TOKEN", bearer)
    monkeypatch.setenv("SAHOOL_PLATFORM_URL", "https://platform.test")
    original = operator.run
    caplog.set_level(logging.DEBUG, logger="httpx")

    def call(role, http, *args, error=None, private=()):
        def respond(request):
            assert request.headers["Authorization"] == f"Bearer {bearer}"
            if request.url.path == "/api/v1/me":
                return httpx.Response(
                    200, json={"role": role, "user_id": "14", "tenant_id": TENANT}
                )
            return http(request)

        monkeypatch.setattr(
            operator, "run", partial(original, transport=httpx.MockTransport(respond))
        )
        status = operator.main(["--tenant", TENANT, *args])
        out, err = capsys.readouterr()
        assert all(value not in out + err + caplog.text for value in (bearer, *private))
        if error:
            assert status == 1 and not out and error in err, (out, err)
        else:
            assert status == 0 and not err, err
            return json.loads(out)

    return call


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("success", None),
        ("expired", "Expired grant"),
        ("mismatch", "Unverified field result"),
        ("get-denied", "Platform HTTP 403"),
        ("timeout", "Operation unconfirmed"),
        ("revocation-failed", "Revocation unconfirmed for grant 17"),
    ],
)
def test_grant_revoked_before_display_even_when_access_fails(monkeypatch, cli, mode, error):
    token = secrets.token_urlsafe(32)
    mfa = "581319"
    prompts = iter(["Inspect field mappings", mfa])
    monkeypatch.setattr(operator.getpass, "getpass", lambda prompt: next(prompts))
    actions = []

    def handler(req):
        actions.append(req.method)
        if req.method == "POST":
            assert req.url.path == BASE and json.loads(req.content) == {
                "target_tenant_id": TARGET,
                "duration_minutes": 1,
                "mfa_code": mfa,
                "reason": "Inspect field mappings",
            }
            expires = datetime.now(UTC) + timedelta(seconds=-60 if mode == "expired" else 60)
            return httpx.Response(
                200,
                json={
                    "grant_id": 17,
                    "grant_token": token,
                    "target_tenant_id": TARGET,
                    "mfa_verified": True,
                    "expires_at": expires.isoformat(),
                },
            )
        if req.method == "GET":
            assert req.url.path == f"{BASE}/{token}/fields"
            if mode == "timeout":
                raise httpx.ReadTimeout(token)
            if mode == "get-denied":
                return httpx.Response(403, json={"detail": token})
            return httpx.Response(
                200,
                json={
                    "target_tenant_id": TENANT if mode == "mismatch" else TARGET,
                    "fields": [{"field_id": "plot", "name": token}],
                    "total": 1,
                },
            )
        assert req.method == "DELETE" and req.url.path == f"{BASE}/17"
        return httpx.Response(
            200,
            json={
                "grant_id": 17,
                "revoked": mode != "revocation-failed",
                "target_tenant_id": TARGET,
            },
        )

    result = cli(
        "platform_admin", handler, "fields", "--target", TARGET, private=(token, mfa), error=error
    )
    assert actions == (["POST", "DELETE"] if mode == "expired" else ["POST", "GET", "DELETE"])
    if not error:
        assert result == {
            "target_tenant_id": TARGET,
            "fields": [{"field_id": "plot"}],
            "total": 1,
            "grant_id": 17,
            "revoked": True,
        }


def test_no_arguments_or_echoing_terminal_for_mfa(cli, monkeypatch, capsys):
    def denied(request):
        pytest.fail("Unexpected privileged action")

    def prompt(_):
        raise operator.getpass.GetPassWarning("unprotected input")

    monkeypatch.setattr(operator.getpass, "getpass", prompt)
    cli("platform_admin", denied, "fields", "--target", TARGET, error="Operation unconfirmed")
    cli("owner", denied, "fields", "--target", TARGET, error="Wrong tenant")
    cli("platform_admin", denied, "events", error="Wrong tenant")
    secret = secrets.token_hex()
    with pytest.raises(SystemExit):
        operator.main(["--tenant", TENANT, "fields", "--target", TARGET, "--mfa", secret])
    assert secret not in capsys.readouterr().err


@pytest.mark.parametrize("action", ["events", "outbox"])
def test_recheck_review_and_address_only_the_selected_rows(cli, action):
    rows = [
        {
            "outbox_id": i,
            "event_id": f"event-{i}",
            "retry_count": 7,
            "last_error": "sensitive error",
        }
        for i in (9, 3)
    ]
    writes = []

    def handler(req):
        if req.method == "GET":
            if action == "events":
                assert req.url.path == EVENTS and req.url.params["include_review"] == "true"
                data = {"dead_letter": rows, "reviewed_requeue_supported": True}
            else:
                assert req.url.path == OUTBOX
                data = {"sample": rows}
            return httpx.Response(200, json={**data, "total": len(rows)})
        assert req.method == "POST"
        writes.append(req.url.path)
        if action == "events":
            assert req.url.path == EVENTS + "/requeue-all"
            assert req.url.params["require_review"] == "true"
            assert json.loads(req.content) == {"reviewed_outbox_ids": [3, 9]}
            return httpx.Response(200, json={"requeued_outbox_ids": [3, 9], "requeued_count": 2})
        assert req.url.path == OUTBOX + "/requeue" and dict(req.url.params) == {"outbox_id": "3"}
        return httpx.Response(200, json={"outbox_id": 3, "requeued_count": 1})

    command = ["events"] if action == "events" else ["outbox", "3"]
    call = partial(cli, "owner", handler, *command, private=("sensitive error",))
    review = call()
    assert not writes and review["rows"][0]["outbox_id"] == 3
    rows[1]["retry_count"] += 1
    call("--review", review["review"], error="Review changed")
    assert not writes
    new = call()
    done = call("--review", new["review"])
    assert len(writes) == 1 and done["requeued_count"] == len(new["rows"])


def test_refuse_unbounded_or_incomplete_review(cli):
    def old(req):
        assert req.method == "GET"
        return httpx.Response(200, json={"dead_letter": [], "total": 0})

    cli("owner", old, "events", error="lacks reviewed requeue")
    cli("owner", old, "outbox", "0", error="positive outbox ID")

    def truncated(req):
        assert req.method == "GET"
        return httpx.Response(
            200,
            json={
                "dead_letter": [
                    {"outbox_id": i + 1, "event_id": str(i), "retry_count": 7} for i in range(500)
                ],
                "total": 500,
                "reviewed_requeue_supported": True,
            },
        )

    cli("owner", truncated, "events", error="Incomplete")
