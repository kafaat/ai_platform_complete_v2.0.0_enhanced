"""The append-only journal of measurements read by hand: settings, readings and reviews (v348).

The caller holds the transaction, the field lock and the checks of who may record, configure or
review. This module holds the statements of the journal and nothing else.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    import asyncpg

# Mode belongs to the field's season. A changed decision subject (e.g. redrawn field)
# retains the operator's disabled setting but never inherits the old polygon's readings.
# Keep only current rows and the latest approved price per currency, basis and UTC day for the 30-day CV.
_LOAD = """
WITH scoped AS (
    SELECT * FROM field_measurement_events
     WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
       AND farm_id IS NOT DISTINCT FROM $4::text AND (action='configure' OR material_digest=$5)
), summary AS (
    SELECT code, max(event_seq) AS revision,
           (array_agg(mode ORDER BY event_seq DESC) FILTER (WHERE action='configure'))[1] AS mode
      FROM scoped GROUP BY code
), ranked AS (
    SELECT s.code,s.request_id,s.actor_id,s.components,s.observed_at,s.evidence_ref,
           r.actor_id AS reviewed_by, r.decision, r.review_note,
           row_number() OVER (PARTITION BY s.code ORDER BY s.event_seq DESC) AS latest,
           row_number() OVER (PARTITION BY s.code,r.decision
                              ORDER BY s.observed_at DESC,s.event_seq DESC) AS best,
           row_number() OVER (PARTITION BY s.code,r.decision,(s.observed_at AT TIME ZONE 'UTC')::date,
                                           s.components->>'currency',s.components->>'basis'
                              ORDER BY s.observed_at DESC,s.event_seq DESC) AS daily
      FROM scoped s LEFT JOIN scoped r ON r.reading_id=s.request_id
     WHERE s.action='submit'
)
SELECT m.code, m.revision, m.mode, p.request_id, p.actor_id, p.components, p.observed_at,
       p.evidence_ref, p.reviewed_by, p.decision, p.review_note, p.latest, p.best,
       (p.code='M1' AND p.decision='approved' AND p.daily=1
        AND p.observed_at >= statement_timestamp()-INTERVAL '720 hours') AS price
  FROM summary m LEFT JOIN ranked p ON m.code=p.code AND (
    p.latest=1 OR (p.best=1 AND p.decision IS DISTINCT FROM 'rejected')
    OR (p.code='M1' AND p.decision='approved' AND p.daily=1
        AND p.observed_at >= statement_timestamp()-INTERVAL '720 hours'))
 ORDER BY m.code,p.observed_at DESC
"""


async def journal(
    conn: asyncpg.Connection, tenant_id, field_id, season_id, farm_id, material_digest
) -> list:
    """Per code: the setting in force, the latest reading and the best one of each decision."""
    return await conn.fetch(_LOAD, tenant_id, field_id, season_id, farm_id, material_digest)


async def earlier_request(conn: asyncpg.Connection, tenant_id, request_id):
    """What the same request wrote before, so that a retry is answered and not written twice."""
    return await conn.fetchrow(
        """SELECT request_digest,material_digest FROM field_measurement_events
            WHERE tenant_id=$1::uuid AND request_id=$2::uuid""",
        tenant_id,
        request_id,
    )


async def append(conn: asyncpg.Connection, *values):
    """The number of the new event, or None when another request took its place."""
    if not conn.is_in_transaction():
        raise RuntimeError("measurement_journal_requires_transaction")
    return await owner_db(conn).fetchval(
        """INSERT INTO field_measurement_events
           (tenant_id, request_id, request_digest, actor_id, farm_id, field_id, season_id,
            material_digest, code, action, mode, components, observed_at, evidence_ref,
            reading_id, decision, review_note)
           VALUES ($1::uuid,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13,$14,$15::uuid,$16,$17)
           ON CONFLICT DO NOTHING RETURNING event_seq""",
        *values,
    )
