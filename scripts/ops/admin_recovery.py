"""Exceptional administration over the authenticated platform, one action per invocation.

Set the trusted HTTPS SAHOOL_PLATFORM_URL and inject SAHOOL_OPERATOR_TOKEN.
Use --tenant UUID for the signed-in tenant. A platform admin can run:
    fields --target UUID         Hidden reason and MFA prompts, then automatic revocation.
    revoke GRANT_ID              Recovery if automatic revocation could not be verified.

A tenant owner can inspect the affected rows, resolve the cause, then requeue:
    events                       Review failed event IDs and retry counts.
    events --review DIGEST       Recheck and requeue only the reviewed set.
    outbox OUTBOX_ID             Review one failed row from the current sample.
    outbox OUTBOX_ID --review DIGEST
Use the digest from the review. Do not retry an unconfirmed write blindly.
Deploy reviewed requeue support on every platform instance before enabling it here.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import logging
import re
import sys
import warnings
from datetime import UTC, datetime
from uuid import UUID

import httpx

if __package__:
    from .operator_session import Refused, _client, _read, _require, _text
else:
    from operator_session import Refused, _client, _read, _require, _text


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _hidden(prompt):
    # Never fall back to an echoing terminal or stdin in unattended environments.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt).strip()


async def _revoke(client, grant_id, target=None):
    _require(_positive(grant_id), "Invalid grant identifier")
    try:
        result = _read(await client.delete(f"/api/v1/admin/break-glass/{grant_id}"))
        _require(
            result.get("revoked") is True
            and _positive(result.get("grant_id"))
            and result["grant_id"] == grant_id
            and (target is None or result.get("target_tenant_id") == target)
        )
    except (Refused, httpx.HTTPError, ValueError) as exc:
        raise Refused(
            f"Revocation unconfirmed for grant {grant_id}. Check audit and revoke immediately."
        ) from exc
    return {"grant_id": grant_id, "revoked": True}


async def _fields(client, target):
    reason = _hidden("Audited access reason: ")
    _require(8 <= len(reason) <= 1000, "Expected 8 to 1000 characters for the reason")
    mfa = _hidden("Current MFA code: ")
    _require(re.fullmatch("[0-9]{6,10}", mfa) and mfa not in reason, "Invalid MFA or reason")
    grant = _read(
        await client.post(
            "/api/v1/admin/break-glass",
            json={
                "target_tenant_id": target,
                "duration_minutes": 1,
                "reason": reason,
                "mfa_code": mfa,
            },
        )
    )
    grant_id = grant.get("grant_id")
    _require(_positive(grant_id), "Missing grant ID. Check the grant audit immediately")
    try:
        token = grant.get("grant_token")
        _require(
            grant.get("target_tenant_id") == target
            and grant.get("mfa_verified") is True
            and _text(token)
            and re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
            and _text(grant.get("expires_at")),
            "Unverified grant",
        )
        expires = datetime.fromisoformat(grant["expires_at"])
        _require(expires.tzinfo and expires > datetime.now(UTC), "Expired grant")
        # The server requires the capability in this path. Keep it out of httpx access logs.
        logger = logging.getLogger("httpx")

        def hide_grant(record):
            return token not in record.getMessage()

        logger.addFilter(hide_grant)
        try:
            data = _read(await client.get(f"/api/v1/admin/break-glass/{token}/fields"))
        finally:
            logger.removeFilter(hide_grant)
        rows = data.get("fields")
        _require(
            data.get("target_tenant_id") == target
            and isinstance(rows, list)
            and type(data.get("total")) is int
            and data["total"] == len(rows)
            and all(isinstance(row, dict) and _text(row.get("field_id")) for row in rows),
            "Unverified field result",
        )
        fields = [{"field_id": row["field_id"]} for row in rows]
        _require(token not in json.dumps(fields) and mfa not in json.dumps(fields))
    finally:
        revoked = await _revoke(client, grant_id, target)
    return {**revoked, "target_tenant_id": target, "fields": fields, "total": len(fields)}


async def _dead_letters(client, args, actor):
    events = args.action == "events"
    if events:
        body = _read(
            await client.get("/api/v1/admin/events/dead-letter", params={"include_review": "true"})
        )
        _require(body.get("reviewed_requeue_supported") is True, "Server lacks reviewed requeue")
        rows = body.get("dead_letter")
    else:
        _require(_positive(args.outbox_id), "Expected a positive outbox ID")
        body = _read(await client.get("/api/v1/admin/outbox/dead-letter"))
        rows = body.get("sample")
    total = body.get("total")
    _require(
        type(total) is int
        and isinstance(rows, list)
        and total >= 0
        and (len(rows) == total < 500 if events else len(rows) == min(total, 50))
        and all(
            isinstance(row, dict)
            and _positive(row.get("outbox_id"))
            and _text(row.get("event_id"))
            and type(row.get("retry_count")) is int
            for row in rows
        )
        and len({row["outbox_id"] for row in rows}) == len(rows),
        "Incomplete or ambiguous review",
    )
    if not events:
        rows = [row for row in rows if row["outbox_id"] == args.outbox_id]
        _require(
            len(rows) == 1 and rows[0]["retry_count"] >= 5, "ID absent from dead-letter sample"
        )
    rows.sort(key=lambda row: row["outbox_id"])
    scope = [args.tenant, actor, args.action, rows]
    digest = hashlib.sha256(json.dumps(scope, sort_keys=True, allow_nan=False).encode()).hexdigest()
    if args.review is None:
        summary = [
            {key: row[key] for key in ("outbox_id", "event_id", "retry_count")} for row in rows
        ]
        return {"tenant_id": args.tenant, "rows": summary, "review": digest if rows else None}
    _require(rows and args.review == digest, "Review changed or empty. Inspect the queue again")
    ids = [row["outbox_id"] for row in rows]
    if events:
        response = await client.post(
            "/api/v1/admin/events/dead-letter/requeue-all",
            params={"require_review": "true"},
            json={"reviewed_outbox_ids": ids},
        )
        result = _read(response)
        proof = result.get("requeued_outbox_ids")
        _require(proof == ids and all(map(_positive, proof)), "Unconfirmed requeued set")
    else:
        response = await client.post(
            "/api/v1/admin/outbox/dead-letter/requeue", params={"outbox_id": args.outbox_id}
        )
        result = _read(response)
        _require(_positive(result.get("outbox_id")) and result["outbox_id"] == args.outbox_id)
    _require(
        _positive(result.get("requeued_count")) and result["requeued_count"] == len(ids),
        "Unconfirmed requeue count",
    )
    return {"tenant_id": args.tenant, "requeued_outbox_ids": ids, "requeued_count": len(ids)}


async def run(args, *, transport=None):
    async with _client(transport) as client:
        identity = _read(await client.get("/api/v1/me"))
        admin = args.action in ("fields", "revoke")
        _require(
            identity.get("tenant_id") == args.tenant
            and _text(identity.get("user_id"))
            and identity.get("role") == ("platform_admin" if admin else "owner"),
            "Wrong tenant or role",
        )
        if args.action == "fields":
            _require(args.target != args.tenant, "Expected a different target tenant")
            return await _fields(client, args.target)
        if args.action == "revoke":
            return await _revoke(client, args.grant_id)
        return await _dead_letters(client, args, identity["user_id"])


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments. See --help. Never pass credentials as arguments.\n")


def main(argv=None):
    parser = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tenant", required=True, type=lambda value: str(UUID(value)))
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("fields").add_argument(
        "--target", required=True, type=lambda value: str(UUID(value))
    )
    actions.add_parser("revoke").add_argument("grant_id", type=int)
    actions.add_parser("events").add_argument("--review")
    outbox = actions.add_parser("outbox")
    outbox.add_argument("outbox_id", type=int)
    outbox.add_argument("--review")
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(run(args))
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (
        KeyboardInterrupt,
        EOFError,
        OSError,
        getpass.GetPassWarning,
        httpx.HTTPError,
        ValueError,
        RecursionError,
    ):
        print(
            "Operation unconfirmed. Check the audit and grant status before retrying.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
