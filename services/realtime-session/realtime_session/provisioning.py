"""Broker device-only credentials from the dedicated TLS gateway to a pinned receiver."""

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .contracts import SessionError
from .platform import PlatformAuthority

_PATH = "/api/v1/realtime/xiaozhi/leases"


class ProvisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["availability", "grant", "revoke"]
    field_id: str = Field(min_length=1, max_length=128)
    device_id: str = Field(min_length=1, max_length=128)
    consent: StrictBool = False
    voice_consent: StrictBool = False
    session_id: str | None = Field(None, pattern="^[0-9a-f]{32}$")


def _origin(value):
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path
        or "\\" in value
        or value != "https://" + url.netloc
    ):
        raise ValueError("invalid secure origin")
    return value


def _config():
    path = os.getenv("SAHOOL_DEVICE_PROVISIONING_FILE")
    if not path:
        raise SessionError(503, "device_provisioning_disabled")
    config = json.loads(Path(path).read_bytes())
    for name in ("origin", "management", "receiver"):
        _origin(config[name])
    if not isinstance(config["receiver_bearer"], str) or not config["receiver_bearer"].strip():
        raise ValueError("receiver credential missing")
    return config


async def _close(client, url, headers, sid):
    response = await client.delete(url + "/" + sid, headers=headers)
    if response.status_code not in (200, 404):
        raise SessionError(503, "lease_closure_unconfirmed")
    return {"status": "closed" if response.status_code == 200 else "not_found"}


async def broker(client, config, request, token):
    auth = {"Authorization": "Bearer " + token}
    url = config["management"] + _PATH
    if request.action == "revoke":
        if not request.session_id:
            raise SessionError(422, "lease_id_required")
        # close_owned checks the original principal even if the farm toggle was disabled.
        return await _close(client, url, auth, request.session_id)

    authority = PlatformAuthority(os.environ.get("PLATFORM_API_URL", ""), client)
    principal = await authority.identity(token)
    await authority.authorize_field(token, principal, request.field_id)
    query = urlencode({"view": "integrations", "device_id": request.device_id})
    context = await authority._get(
        "/api/v1/fields/" + quote(request.field_id, safe="") + "?" + query,
        token,
    )
    if (
        context.get("tenant_id") != principal.tenant_id
        or context.get("field_id") != request.field_id
        or context.get("device_id") != request.device_id
        or context.get("links", {}).get("leases") is not True
    ):
        raise SessionError(403, "device_lease_denied")
    bindings = [
        d
        for d in config["devices"]
        if all(d[k] == context[k] for k in ("tenant_id", "farm_id", "field_id", "device_id"))
    ]
    if len(bindings) != 1:
        raise SessionError(404, "device_receiver_not_registered")
    binding = bindings[0]
    mac = binding["mac"].lower()
    cid = str(UUID(binding["client_id"]))
    if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        raise ValueError("invalid device")
    if request.action == "availability":
        # A previous tab may have gone away after grant delivery. Query only this
        # exact owner and registered binding, never the device connection secret.
        response = await client.post(
            url,
            headers=auth,
            json={
                "action": "status",
                "field_id": request.field_id,
                "device_id": mac,
                "client_id": cid,
            },
        )
        if response.status_code != 200:
            raise SessionError(503, "lease_status_unavailable")
        state = response.json()
        if state == {"status": "inactive"}:
            return {"available": True}
        expiry = state.get("expires_at")
        if (
            state.get("status") != "active"
            or not re.fullmatch("[0-9a-f]{32}", state.get("session_id") or "")
            or not time.time() < expiry <= time.time() + 301
        ):
            raise SessionError(503, "lease_status_unavailable")
        return {"status": "active", "session_id": state["session_id"], "expires_at": expiry}
    if not request.consent or not request.voice_consent:
        raise SessionError(403, "explicit_device_consent_required")
    issued = await client.post(
        url,
        headers=auth,
        json={
            "field_id": request.field_id,
            "device_id": mac,
            "client_id": cid,
            "consent": True,
            "voice_consent": True,
        },
    )
    if issued.status_code != 201:
        raise SessionError(
            issued.status_code if issued.status_code in (401, 403, 409, 429) else 503,
            "device_grant_refused",
        )
    data = issued.json()
    sid = data["session_id"]
    if not re.fullmatch("[0-9a-f]{32}", sid):
        raise SessionError(503, "invalid_device_grant")
    try:
        expiry = data["expires_at"]
        if (
            data["device_id"] != mac
            or data["client_id"] != cid
            or data["voice_read_only"] is not True
            or not time.time() < expiry <= time.time() + 301
            or not data["websocket"]["token"]
            or not data["websocket"]["url"].startswith("wss://")
        ):
            raise ValueError("inconsistent lease")
        ws = data["websocket"]
        # No user bearer is forwarded to the provisioner. It must acknowledge this exact device.
        delivered = await client.post(
            config["receiver"] + "/v1/device-grants",
            headers={"Authorization": "Bearer " + config["receiver_bearer"]},
            json={
                "session_id": sid,
                "expires_at": expiry,
                "device_id": mac,
                "client_id": cid,
                "websocket": {key: ws[key] for key in ("url", "token", "version")},
            },
        )
        if (
            delivered.status_code != 200
            or delivered.json() != {"accepted": True, "session_id": sid, "client_id": cid}
            or expiry <= time.time()
        ):
            raise SessionError(503, "device_delivery_unconfirmed")
    except (Exception, asyncio.CancelledError):
        await asyncio.shield(_close(client, url, auth, sid))
        raise
    return {"status": "active", "session_id": sid, "expires_at": expiry}


async def provision(request, token, origin):
    try:
        config = _config()
        if not origin or origin != config["origin"]:
            raise SessionError(403, "trusted_origin_required")
        async with httpx.AsyncClient(timeout=3, follow_redirects=False, trust_env=False) as client:
            async with asyncio.timeout(12):
                return await broker(client, config, request, token)
    except SessionError:
        raise
    except (ValueError, TypeError, KeyError, OSError, AttributeError, httpx.HTTPError):
        raise SessionError(503, "device_provisioning_unavailable") from None
