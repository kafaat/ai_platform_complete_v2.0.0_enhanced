"""Field feature candidates. Replays cannot move feature identity between owners or fields."""

import json
from datetime import datetime
from uuid import UUID

from shared.owner_calls import owner_db


async def store(conn, *, tenant: UUID, record: dict, event_time: datetime | None) -> None:
    if record.get("tenant_id") and UUID(str(record["tenant_id"])) != tenant:
        raise ValueError("feature_tenant_mismatch")
    result = await owner_db(conn).execute(
        """INSERT INTO field_feature_store_candidate AS candidate
            (tenant_id, entity_type, entity_id, feature_id, feature_set, source_state_id, event_time, features, labels, quality)
            VALUES ($1,$2,$3,$4,$5,$6,COALESCE($7::timestamptz, now()),$8::jsonb,$9::jsonb,$10::jsonb)
            ON CONFLICT (feature_id) DO UPDATE SET
                features = EXCLUDED.features, labels = EXCLUDED.labels, quality = EXCLUDED.quality
            WHERE candidate.tenant_id=EXCLUDED.tenant_id AND candidate.entity_type=EXCLUDED.entity_type
              AND candidate.entity_id=EXCLUDED.entity_id AND candidate.feature_set=EXCLUDED.feature_set
              AND candidate.source_state_id IS NOT DISTINCT FROM EXCLUDED.source_state_id
              AND ($7::timestamptz IS NULL OR candidate.event_time=EXCLUDED.event_time)""",
        tenant,
        str(record["entity_type"]),
        str(record["entity_id"]),
        str(record["feature_id"]),
        str(record["feature_set"]),
        record.get("source_state_id"),
        event_time,
        *(
            json.dumps(
                record.get(k) if record.get(k) is not None else {}, ensure_ascii=False, default=str
            )
            for k in ("features", "labels", "quality")
        ),
    )
    if result == "INSERT 0 0":
        raise ValueError("feature_identity_conflict")
