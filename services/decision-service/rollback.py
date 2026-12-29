#!/usr/bin/env python3
"""Decision SoR rollback preflight and operator plan.

Freeze the current writer, measure unsettled work and verify read parity before
restoring a previous writer. No command in this tool mutates runtime state.

WX-10.7 review layer: rollback freezes NEW review traffic (setting
`DECISION_SERVICE_SOR_ENABLED=false` makes the review endpoint fail closed with 503 — a
review state transition is never mirrored), while the append-only `decision_reviews` audit
table and the `review_state`/`candidate_lineage_id` columns on `decision_record` are RETAINED
untouched for forensics. Rollback deletes no review rows and reverses no completed transition;
already-written approvals/rejections remain as durable audit.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import asdict, dataclass
from typing import Any

ROLLBACK_APPROVAL_ENV = "DECISION_SERVICE_ROLLBACK_APPROVED"
ROLLBACK_LIVE_ENV = "DECISION_SERVICE_ROLLBACK_ALLOW_LIVE"
ENV_NAME_ENV = "SAHOOL_ENV"


@dataclass
class RollbackStep:
    order: int
    name: str
    command_or_action: str
    destructive: bool = False


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _plan() -> list[RollbackStep]:
    return [
        RollbackStep(
            1,
            "freeze new work",
            "pause task relay, command consumers and new writes, preserve safe stops and receipts",
        ),
        RollbackStep(
            2,
            "reconcile before cutback",
            "use --inspect-tenant for every tenant, reconcile outstanding work, then freeze "
            "DECISION_SERVICE_SOR_ENABLED=false and verify read parity and schema compatibility "
            "before restoring the previous writer. Halt on missing evidence",
        ),
        RollbackStep(
            3,
            "restore platform DB write grants (same-DB topology only)",
            "DECISION_SERVICE_ROLLBACK_APPROVED=true DECISION_SOR_ALLOW_PLATFORM_REVOKE=true "
            "scripts/deploy/decision_sor_platform_revoke.sh rollback  # exact inverse of the "
            "cutover REVOKE; no-op / skip in split-DB topology",
        ),
        RollbackStep(
            4,
            "restore a single platform writer only after the decision writer has stopped",
            "set SAHOOL_DECISION_WRITE_MODE=platform_sor and unset DECISION_SERVICE_PRODUCTION_CUTOVER_APPROVED",
        ),
        RollbackStep(
            5, "verify platform writes", "run platform decision_record integration smoke test"
        ),
        RollbackStep(
            6,
            "verify no destructive cleanup",
            "keep decision-service tables for forensic comparison",
        ),
        RollbackStep(
            7,
            "preserve WX-10.7 review audit",
            "retain the append-only decision_reviews table and decision_record review_state/"
            "candidate_lineage_id columns untouched (delete no review rows; reverse no completed "
            "transition); new reviews fail closed 503 in mirror mode",
        ),
        RollbackStep(
            8, "compare reads", "python services/decision-service/read_side_compare.py --live"
        ),
        RollbackStep(
            9,
            "resume mirror mode",
            "set SAHOOL_DECISION_WRITE_MODE=shadow only after platform write smoke passes",
        ),
    ]


async def inspect_tenant(conn, tenant: str) -> dict[str, Any]:
    """Read-only tenant slice. A clear queue is only one prerequisite for cutback."""
    from uuid import UUID

    async with conn.transaction(readonly=True, isolation="repeatable_read"):
        tenant = str(UUID(tenant))
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        row = await conn.fetchrow(
            """WITH outstanding AS (
                   SELECT created_at FROM decision_outbox_events
                    WHERE tenant_id=$1::uuid AND status='pending'
               )
               SELECT (SELECT count(*) FROM outstanding) AS pending_events,
                 (SELECT max(greatest(0,extract(epoch FROM now()-created_at)))::bigint
                  FROM outstanding) AS oldest_pending_seconds,
                 (SELECT count(*) FROM decision_execution_requests
                  WHERE tenant_id=$1::uuid AND status='queued') AS queued,
                 (SELECT count(*) FROM decision_execution_requests
                  WHERE tenant_id=$1::uuid AND status='delivering') AS delivering,
                 (SELECT count(*) FROM decision_model_registry_activation_commands c
                  WHERE c.tenant_id=$1::uuid AND NOT EXISTS (
                   SELECT FROM decision_model_registry_activation_receipts a
                   WHERE a.tenant_id=c.tenant_id AND a.activation_command_id=c.activation_command_id
                 )) AS unsettled_activations,
                 (SELECT count(*) FROM decision_model_registry_rollback_commands c
                  WHERE c.tenant_id=$1::uuid AND NOT EXISTS (
                   SELECT FROM decision_model_registry_rollback_receipts r
                   WHERE r.tenant_id=c.tenant_id AND r.rollback_command_id=c.rollback_command_id
                 )) AS unsettled_rollbacks""",
            tenant,
        )
        return {"counts": dict(row), "settled": not any(row.values()), "authorizes_cutover": False}


async def _inspect(tenant):
    import persistence

    if not persistence.database_url():
        raise RuntimeError("DATABASE_URL is required for a rollback snapshot")
    # The CLI owns a short-lived loop. Release the connection before draining its pool.
    try:
        conn = await asyncio.wait_for(persistence.acquire_connection(), timeout=5)
        try:
            return await asyncio.wait_for(inspect_tenant(conn, tenant), timeout=10)
        finally:
            await conn.close()
    finally:
        await persistence.close_pools()


def run_rollback(args: argparse.Namespace) -> dict[str, Any]:
    env = os.environ.copy()
    plan = _plan()
    if getattr(args, "inspect_tenant", None) is not None:
        try:
            snapshot = asyncio.run(_inspect(args.inspect_tenant))
        except Exception:
            return {"mode": "read-only", "ok": False, "error": "snapshot_unavailable"}
        return {"mode": "read-only", "ok": snapshot["settled"], **snapshot}
    if not args.live:
        return {"mode": "dry-run", "ok": True, "plan": [asdict(step) for step in plan]}
    ok = _truthy(env.get(ROLLBACK_APPROVAL_ENV)) and _truthy(env.get(ROLLBACK_LIVE_ENV))
    if not ok:
        return {
            "mode": "live-rollback-preflight",
            "ok": False,
            "error": f"live rollback requires {ROLLBACK_APPROVAL_ENV}=true and {ROLLBACK_LIVE_ENV}=true",
            "environment": env.get(ENV_NAME_ENV, ""),
            "plan": [asdict(step) for step in plan],
        }
    return {
        "mode": "live-rollback-preflight",
        "ok": True,
        "message": "approval present; apply the non-destructive operator plan in order",
        "environment": env.get(ENV_NAME_ENV, ""),
        "plan": [asdict(step) for step in plan],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Decision SoR rollback preflight")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--inspect-tenant", help="read-only outstanding-work snapshot from DATABASE_URL"
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="verify live rollback approvals; no destructive action is performed",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    result = run_rollback(build_parser().parse_args(argv))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
