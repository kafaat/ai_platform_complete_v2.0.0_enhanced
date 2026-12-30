"""Owned fixture lifecycle for the projection worker's JetStream acceptance job.

The mutable request must commit before another process can see it. Its identifiers
and fixture tag bind cleanup even when a probe runs under a migration role.
The immutable evidence and outbox remain available for audit.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class ProjectionFixture:
    tenant_id: UUID
    request_id: UUID
    field_id: UUID

    @property
    def scope(self):
        return self.request_id, self.tenant_id, str(self.field_id), f"live-{self.request_id}"

    async def enqueue(self, conn, payload: dict) -> None:
        if (
            payload.get("tenant_id") != str(self.tenant_id)
            or payload.get("field_id") != str(self.field_id)
            or payload.get("season_id") != self.scope[3]
            or payload.get("operational_recommendation_allowed") is not False
            or payload.get("limitations") != ["LIVE_GATE_FIXTURE"]
            or payload.get("status") != "blocked"
        ):
            raise ValueError("invalid_projection_fixture")
        await conn.execute(
            """INSERT INTO canonical_projection_requests (
                 request_id, tenant_id, projection_type, field_id, season_id,
                 canonical_payload, evidence_payload
               ) VALUES ($1,$2,'salinity',$3,$4,$5::jsonb,'[]'::jsonb)""",
            *self.scope,
            json.dumps(payload, sort_keys=True, allow_nan=False),
        )

    async def remove(self, conn) -> None:
        result = await conn.execute(
            """DELETE FROM canonical_projection_requests
                 WHERE request_id=$1 AND tenant_id=$2 AND field_id=$3 AND season_id=$4
                   AND projection_type='salinity'
                   AND canonical_payload->'limitations'='["LIVE_GATE_FIXTURE"]'::jsonb""",
            *self.scope,
        )
        if result != "DELETE 1":
            raise RuntimeError("projection_fixture_scope_changed")
