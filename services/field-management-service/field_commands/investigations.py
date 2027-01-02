"""Private alert investigations (v355), on the caller's scoped tenant transaction.

The alert owner checks visibility, validates the evidence and takes the parent
row lock before recording a transition. Only Field Management accesses this
journal, with no commit, role change, or copy into the alert event.
"""

from shared.owner_calls import owner_db


async def history(conn, tenant: str, alert_id: str):
    return await conn.fetch(
        """SELECT event_id,revision-1 AS expected_revision,action,actor_id,
                  note,doc_id,doc_version,recorded_at,reference_digest
             FROM alert_investigations
            WHERE tenant_id=$1::uuid AND alert_id=$2
            ORDER BY revision""",
        tenant,
        alert_id,
    )


async def append(
    conn, *, tenant, alert_id, event_id, revision, actor, action, note, doc_id, doc_version, digest
):
    if not conn.is_in_transaction():
        raise RuntimeError("investigation_journal_requires_transaction")
    await owner_db(conn).execute(
        """INSERT INTO alert_investigations
        (tenant_id,alert_id,event_id,revision,actor_id,action,note,doc_id,doc_version,reference_digest)
        VALUES($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        tenant,
        alert_id,
        event_id,
        revision,
        actor,
        action,
        note,
        doc_id,
        doc_version,
        digest,
    )
