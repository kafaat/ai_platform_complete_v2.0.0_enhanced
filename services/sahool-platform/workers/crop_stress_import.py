"""Privileged offline intake for individually reviewed, historical stress products.

Run from the platform package with python -m workers.crop_stress_import.
No HTTP handler or weather forecast is a source of historical measurements.
"""

import argparse
import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from api.crop_stress_ingestion import ingest_stress_product, normalize_stress_product
from api.crop_stress_memory_service import rebuild_stress_memory_snapshot
from api.idempotency import request_digest
from api.persisted_canonical_repositories import _EMIT_PROJECTION_SQL, decode_jsonb


def _approved(raw):
    path = os.environ.get("SAHOOL_STRESS_APPROVALS_FILE")
    if not path:
        raise PermissionError("no server approvals")
    digest = hashlib.sha256(raw).hexdigest()
    approval = json.loads(Path(path).read_bytes()).get(digest)
    if not isinstance(approval, dict) or not str(approval.get("approval_id") or "").strip():
        raise PermissionError("unapproved product")
    product = json.loads(raw)
    for key in ("tenant_id", "field_id", "season_id", "source_service", "product_version"):
        if (
            not isinstance(product.get(key), str)
            or not product[key].strip()
            or product[key] != approval.get(key)
        ):
            raise PermissionError("approval scope mismatch")
    if (
        product.get("quality_status") != "final"
        or product.get("partial", False) is not False
        or product.get("unit") != "ratio"
        or product.get("kind") != "observation"
    ):
        raise ValueError("requires a complete final observed ratio")
    return product, digest, approval["approval_id"]


def _observed(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None or at > datetime.now(UTC):
        raise ValueError("requires timestamped historical evidence")
    return at.astimezone(UTC)


async def import_product(conn, raw):
    product, digest, approval = _approved(raw)
    tenant = UUID(product["tenant_id"])
    field, season = product["field_id"], product["season_id"]
    scope = dict(tenant_id=tenant, field_id=field, season_id=season)
    signals = normalize_stress_product(product)
    at = _observed(product["observed_at"])
    if not isinstance(product["product_id"], str) or not product["product_id"].strip():
        raise ValueError("invalid product identifier")
    evidence = set()
    for item in product["stress_signals"]:
        key = item.get("evidence_id")
        if (
            not isinstance(key, str)
            or not key.strip()
            or key in evidence
            or item.get("unit", "ratio") != "ratio"
            or item.get("quality_status", "final") != "final"
            or _observed(item.get("observed_at", product["observed_at"])) != at
        ):
            raise ValueError("requires distinct, contemporaneous final evidence")
        evidence.add(key)

    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
        row = await conn.fetchrow(
            "SELECT sowing_date,season_end,status FROM seasons WHERE tenant_id=$1 AND field_id=$2 "
            "AND season_id=$3 FOR UPDATE",
            tenant,
            field,
            season,
        )
        if (
            not row
            or not row["sowing_date"]
            or row["status"] == "planned"
            or (row["status"] == "closed" and not row["season_end"])
            or at.date() < row["sowing_date"]
            or (row["season_end"] and at.date() > row["season_end"])
        ):
            raise ValueError("observation outside the registered season")

        # Reject mixed legacy history instead of silently interpreting its quality.
        history = await conn.fetchrow(
            "SELECT max(observed_at) AS latest, count(*) FILTER (WHERE "
            "payload#>>'{product_provenance,intake}' IS DISTINCT FROM 'reviewed.v1' OR "
            "payload->>'quality_status' IS DISTINCT FROM 'final') AS unreviewed "
            "FROM crop_stress_events WHERE tenant_id=$1 AND field_id=$2 AND season_id=$3",
            tenant,
            field,
            season,
        )
        if history["unreviewed"]:
            raise ValueError("legacy history requires review")
        prior = await conn.fetch(
            "SELECT payload#>>'{product_provenance,digest}' AS digest FROM crop_stress_events "
            "WHERE tenant_id=$1 AND field_id=$2 AND season_id=$3 AND "
            "((source_service=$4 AND source_product_id=$5) OR evidence_id=ANY($6::text[]))",
            tenant,
            field,
            season,
            product["source_service"],
            product["product_id"],
            list(evidence),
        )
        if prior and (len(prior) != len(signals) or any(r["digest"] != digest for r in prior)):
            raise ValueError("product identity or evidence reused with different content")
        product["provenance"] = {
            "intake": "reviewed.v1",
            "approval_id": approval,
            "digest": digest,
            "unit": "ratio",
            "field_id": field,
            "season_id": season,
            "upstream": product.get("provenance"),
        }
        result = await ingest_stress_product(conn, **scope, product=product)
        if result["persisted"] != (0 if prior else len(signals)):
            raise ValueError("inconsistent stress intake")
        as_of = max(at, history["latest"] or at)
        rebuilt = await rebuild_stress_memory_snapshot(conn, **scope, as_of=as_of)
        request_id = str(uuid5(NAMESPACE_URL, "reviewed-stress:" + digest))
        if result["persisted"]:
            event_id = await conn.fetchval(
                _EMIT_PROJECTION_SQL,
                "agronomy.stress.ingested",
                field,
                tenant,
                json.dumps(
                    dict(
                        request_id=request_id,
                        season_id=season,
                        snapshot_digest=request_digest(rebuilt["snapshot"]),
                    )
                ),
                None,
                at,
            )
            if not event_id:
                raise RuntimeError("missing stress outbox event")
        return dict(request_id=request_id, receipt=result, **rebuilt)


async def read_snapshot(conn, tenant, field, season):
    """Read the latest historical cut, including a late arrival at the same cutoff."""
    async with conn.transaction(readonly=True):
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
        value = await conn.fetchval(
            "SELECT snapshot FROM crop_stress_memory_snapshots "
            "WHERE tenant_id=$1 AND field_id=$2 AND season_id=$3 "
            "ORDER BY as_of DESC, observation_count DESC, created_at DESC LIMIT 1",
            tenant,
            field,
            season,
        )
        return decode_jsonb(value, None)


async def main():
    import asyncpg

    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--product", type=Path)
    group.add_argument("--read", nargs=3, metavar=("TENANT", "FIELD", "SEASON"))
    args = parser.parse_args()
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        if args.product:
            result = await import_product(conn, args.product.read_bytes())
        else:
            tenant, field, season = args.read
            result = await read_snapshot(conn, UUID(tenant), field, season)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
