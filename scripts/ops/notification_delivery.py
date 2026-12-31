"""Record one signed notification-provider receipt through the authenticated platform.

    python scripts/ops/notification_delivery.py --tenant TENANT < provider-receipt.json

Supply SAHOOL_PLATFORM_URL, SAHOOL_OPERATOR_TOKEN and a pinned, base64-encoded
SAHOOL_NOTIFICATION_RECEIPT_PUBLIC_KEY from the trusted deployment environment.
Only the provider's verified observation is submitted. This command never sends a
notification and cannot promote a send acknowledgement to final delivery.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
from datetime import UTC, datetime
from uuid import UUID

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

if __package__:
    from .operator_session import Refused, _client, _read, _require, _text
else:
    from operator_session import Refused, _client, _read, _require, _text

_LIMIT = 16_384
_FIELDS = {"alert_key", "channel", "status", "error"}


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "Duplicate receipt field")
    return obj


def _observation(raw: bytes, tenant: str) -> dict:
    _require(0 < len(raw) <= _LIMIT, "Expected one bounded receipt")
    envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(envelope, dict) and set(envelope) == {"receipt", "signature"})
    source = envelope["receipt"]
    expected = _FIELDS | {"tenant_id", "provider", "provider_receipt_id", "observed_at"}
    _require(isinstance(source, dict) and set(source) == expected, "Incomplete provider evidence")
    _require(_text(envelope["signature"]), "Missing signature")
    key = base64.b64decode(os.getenv("SAHOOL_NOTIFICATION_RECEIPT_PUBLIC_KEY", ""), validate=True)
    canonical = json.dumps(
        source, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    Ed25519PublicKey.from_public_bytes(key).verify(
        base64.b64decode(envelope["signature"], validate=True),
        b"sahool.notification.delivery.v1\n" + canonical,
    )
    _require(str(UUID(tenant)) == tenant == source["tenant_id"], "Receipt tenant mismatch")
    _require(all(_text(source[k]) for k in expected - {"error"}), "Missing provider evidence")
    observed = datetime.fromisoformat(source["observed_at"])
    _require(observed.tzinfo is not None and observed <= datetime.now(UTC), "Invalid receipt time")
    _require(len(source["alert_key"]) <= 512 and len(source["channel"]) <= 64)
    status, error = source["status"], source["error"]
    _require(status in ("sent", "delivered", "failed"), "Unsupported provider status")
    _require(
        (_text(error) and len(error) <= 2000) if status == "failed" else error is None,
        "Invalid delivery failure evidence",
    )
    return {key: source[key] for key in _FIELDS}


async def run(tenant: str, raw: bytes, *, transport=None):
    body = _observation(raw, tenant)
    async with _client(transport) as client:
        identity = _read(await client.get("/api/v1/me"))
        _require(
            identity.get("tenant_id") == tenant and _text(identity.get("user_id")),
            "Operator tenant mismatch",
        )
        saved = _read(await client.post("/api/v1/notifications/delivery", json=body))
        _require(
            set(saved) == _FIELDS | {"delivery_id"}
            and all(saved[key] == value for key, value in body.items())
            and _text(saved["delivery_id"])
            and str(UUID(saved["delivery_id"])) == saved["delivery_id"],
            "Receipt confirmation mismatch",
        )
        return {"delivery_id": saved["delivery_id"], "status": saved["status"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(run(args.tenant, sys.stdin.buffer.read(_LIMIT + 1)))
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (InvalidSignature, ValueError, OSError, httpx.HTTPError, RecursionError):
        print("Could not verify the receipt or the platform response", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
