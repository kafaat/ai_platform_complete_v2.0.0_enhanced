"""Immutable field graph and reproducible feature snapshots."""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from shared.owner_calls import owner_db


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


async def capture_graph(conn, *, tenant: str, field_id: str, graph: dict) -> int:
    return await owner_db(conn).fetchval(
        "INSERT INTO field_evidence_snapshots "
        "(tenant_id, field_id, analysis_id, recommendation_hash, confidence_score, "
        "evidence_graph, evidence_sources, knowledge_gaps) "
        "VALUES ($1::uuid, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8::jsonb) RETURNING id",
        tenant,
        field_id,
        graph["analysis_id"],
        graph["recommendation_hash"],
        graph["confidence_score"],
        _json(graph["evidence_graph"]),
        _json(graph["evidence_sources"]),
        _json(graph["knowledge_gaps"]),
    )


async def capture_features(
    conn, *, tenant: UUID, feature_set_id: str, as_of: datetime, snapshot: dict
) -> None:
    values = (
        tenant,
        str(snapshot["snapshot_id"]),
        feature_set_id,
        as_of,
        int(snapshot.get("row_count", 0)),
        int(snapshot.get("excluded_count", 0)),
        _json(snapshot.get("rows", [])),
    )
    inserted = await owner_db(conn).execute(
        """INSERT INTO point_in_time_snapshots_runtime
           (tenant_id,snapshot_id,feature_set_id,as_of,row_count,excluded_count,rows)
           VALUES ($1,$2,$3,$4::timestamptz,$5,$6,$7::jsonb)
           ON CONFLICT (tenant_id,snapshot_id) DO NOTHING""",
        *values,
    )
    if inserted == "INSERT 0 0" and not await conn.fetchval(
        """SELECT EXISTS(SELECT FROM point_in_time_snapshots_runtime
            WHERE tenant_id=$1 AND snapshot_id=$2 AND feature_set_id=$3 AND as_of=$4::timestamptz
              AND row_count=$5 AND excluded_count=$6 AND rows=$7::jsonb)""",
        *values,
    ):
        raise ValueError("snapshot_identity_conflict")
