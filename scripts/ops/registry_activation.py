"""WX-11.6 registry operator. All writes go through the authenticated platform.

Set SAHOOL_PLATFORM_URL to a trusted HTTPS origin. Inject SAHOOL_OPERATOR_TOKEN
from the tenant owner's session. Never put credentials on the command line.
Use the model and optional feature set shown in the model review panel.

    python scripts/ops/registry_activation.py --tenant TENANT --model MODEL list
    ... claim COMMAND
    ... receipt COMMAND --claim-id CLAIM < observed.json
    ... rollback RECEIPT < reason.txt

Use claim and receipt only in the designated adapter process, with its
REGISTRY_ADAPTER_ID and the same per-command REGISTRY_DELIVERY_TOKEN on retries.
Do not make a competing claim for a job already handled by the automatic worker.
An activated receipt requires the observed active_artifact_uri, active_artifact_digest
and registry_version. A failed receipt requires failure_reason. Both require
receipt_state. If the outcome is unknown, read the registry before reporting it.
The rollback action only queues work. No command here changes a registry alias.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys

import httpx

if __package__:
    from .operator_session import Refused, _client, _id, _read, _require, _text
else:
    from operator_session import Refused, _client, _id, _read, _require, _text


async def _review(client, args):
    identity = _read(await client.get("/api/v1/me"))
    _require(
        identity.get("role") == "owner"
        and identity.get("tenant_id") == args.tenant
        and _text(identity.get("user_id")),
        "The current operator is not the expected tenant owner",
    )
    params = {"model_id": args.model}
    if args.feature_set:
        params["feature_set_id"] = args.feature_set
    body = _read(await client.get("/api/v1/learning/calibration-dataset", params=params))
    rows = body.get("model_history")
    _require(
        body.get("tenant_id") == args.tenant
        and body.get("model_id") == args.model
        and body.get("feature_set_id") == args.feature_set
        and body.get("dataset_fingerprint")
        and all(body.get(key) is True for key in ("authoritative", "persisted", "read_only"))
        and isinstance(rows, list)
        and all(isinstance(row, dict) for row in rows),
        "Missing or unverified model history",
    )
    reviewed = [
        row
        for row in rows
        if row.get("decision_state") == "promotion_eligible"
        and row.get("review_decision") == "approved"
        and row.get("target_environment") in ("production", "staging")
        and isinstance(row.get("candidate_artifact_digest"), str)
        and re.fullmatch("[0-9a-f]{64}", row["candidate_artifact_digest"])
        and _id(row.get("activation_review_id"))
        and _id(row.get("activation_command_id"))
    ]
    return identity["user_id"], reviewed


def _receipt(row, raw):
    facts = json.loads(raw)
    _require(isinstance(facts, dict), "Expected a registry observation")
    state = facts.get("receipt_state")
    _require(row.get("activation_state") in (None, state), "Conflicting prior receipt")
    if state == "activated":
        fields = {
            "receipt_state",
            "active_artifact_uri",
            "active_artifact_digest",
            "registry_version",
        }
        _require(
            set(facts) == fields and all(map(_text, facts.values())),
            "Incomplete activation evidence",
        )
        _require(
            not any(c in facts["active_artifact_uri"] for c in ("?", "#", "@")),
            "Do not persist credentials or signed artifact links",
        )
        digest = facts["active_artifact_digest"].lower()
        _require(
            re.fullmatch("[0-9a-f]{64}", digest) and digest == row.get("candidate_artifact_digest"),
            "Active artifact differs from the approved candidate",
        )
        facts["active_artifact_digest"] = digest
    else:
        _require(
            state == "failed"
            and set(facts) == {"receipt_state", "failure_reason"}
            and _text(facts["failure_reason"]),
            "A confirmed failure needs a reason",
        )
    return facts


async def _apply(client, args, raw):
    user, rows = await _review(client, args)
    if args.action == "list":
        keys = (
            "activation_review_id",
            "target_environment",
            "candidate_artifact_digest",
            "activation_command_id",
            "activation_receipt_id",
            "activation_state",
            "rollback_command_id",
            "rollback_state",
        )
        return [{key: row.get(key) for key in keys} for row in rows]

    rollback = args.action == "rollback"
    key = "activation_receipt_id" if rollback else "activation_command_id"
    matches = [row for row in rows if row.get(key) == args.reference]
    _require(
        _id(args.reference) and len(matches) == 1, "Expected one reviewed operation in this tenant"
    )
    row = matches[0]
    command = row["activation_command_id"]
    expected = {"tenant_id": args.tenant, "activation_command_id": command}
    if rollback:
        _require(
            row.get("activation_state") == "activated" and raw.strip(),
            "Expected activation and rollback reason",
        )
        endpoint = f"/api/v1/learning/activation-receipts/{args.reference}/rollback-command"
        payload = {"reason": raw.strip(), "idempotency_key": f"rollback:{args.reference}"}
        expected.update(
            activation_receipt_id=args.reference, requested_by=user, command_state="queued"
        )
        proof_id = "rollback_command_id"
    else:
        adapter = os.getenv("REGISTRY_ADAPTER_ID", "")
        token = os.getenv("REGISTRY_DELIVERY_TOKEN", "")
        _require(_text(adapter) and _text(token), "Missing adapter credentials")
        payload = {"adapter_id": adapter, "delivery_token": token}
        expected["adapter_id"] = adapter
        if args.action == "claim":
            _require(not row.get("activation_receipt_id"), "Command already has a receipt")
            endpoint = f"/api/v1/learning/activation-commands/{command}/claim"
            expected["claim_state"] = "claimed"
            proof_id = "activation_claim_id"
        else:
            _require(_id(args.claim_id), "Missing activation claim")
            endpoint = f"/api/v1/learning/activation-commands/{command}/receipt"
            payload.update(_receipt(row, raw), idempotency_key=f"activation-receipt:{command}")
            expected.update(
                activation_claim_id=args.claim_id,
                recorded_by=user,
                receipt_state=payload["receipt_state"],
                active_artifact_digest=payload.get("active_artifact_digest"),
            )
            proof_id = "activation_receipt_id"

    proof = _read(await client.post(endpoint, json=payload))
    _require(
        all(proof.get(key) is True for key in ("accepted", "persisted", "authoritative"))
        and proof.get("status") == "ok"
        and isinstance(proof.get("replay"), bool)
        and all(proof.get(key) == value for key, value in expected.items())
        and _id(proof.get(proof_id))
        and row.get(proof_id) in (None, proof[proof_id]),
        "Unverified write. Refresh history before retrying with the same proof",
    )
    return {**expected, proof_id: proof[proof_id], "replay": proof["replay"]}


async def run(args, raw="", *, transport=None):
    async with _client(transport) as client:
        return await _apply(client, args, raw)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--feature-set")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for action in ("claim", "receipt", "rollback"):
        sub = actions.add_parser(action)
        sub.add_argument("reference")
        if action == "receipt":
            sub.add_argument("--claim-id", required=True)
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.read(16385) if args.action in ("receipt", "rollback") else ""
        _require(len(raw) <= 16384, "Input exceeds 16 KiB")
        print(json.dumps(asyncio.run(run(args, raw)), ensure_ascii=False))
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (httpx.HTTPError, ValueError, RecursionError):
        print(
            "Invalid input or unconfirmed operation. Refresh history before retrying.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
