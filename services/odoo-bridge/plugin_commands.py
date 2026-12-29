"""ERP plugin claims. Only a confirmed non-delivery is safe to retry."""


from shared.owner_calls import owner_db


async def reclaim_expired(conn) -> None:
    await owner_db(conn).execute(
        """UPDATE marketplace_plugin_execution_runs
           SET claim_token=NULL, claimed_by=NULL, lease_until=NULL
           WHERE claim_token IS NOT NULL AND lease_until < now()"""
    )


async def claim_batch(conn, worker: str, lease: int, size: int, refused: list) -> list:
    return await owner_db(conn).fetch(
        """WITH claimed AS (
            SELECT id FROM marketplace_plugin_execution_runs
            WHERE status IN ('planned','pending') AND claim_token IS NULL
            ORDER BY id = ANY($4::uuid[]), CASE WHEN id = ANY($4::uuid[]) THEN random() END, created_at
            LIMIT $3 FOR UPDATE SKIP LOCKED
        )
        UPDATE marketplace_plugin_execution_runs AS t
           SET claim_token=gen_random_uuid(), claimed_by=$1,lease_until=now()+make_interval(secs=>$2)
          FROM claimed WHERE t.id=claimed.id
        RETURNING t.id,t.tenant_id,t.execution_id,t.decision,t.status,t.sandbox_policy, t.claim_token""",
        worker,
        float(lease),
        size,
        refused,
    )


async def finalize_claim(conn, row, status: str) -> bool:
    result = await owner_db(conn).execute(
        """UPDATE marketplace_plugin_execution_runs
           SET status=$1, claim_token=NULL, claimed_by=NULL, lease_until=NULL
           WHERE id=$2 AND tenant_id=$3 AND claim_token=$4""",
        status,
        row["id"],
        row["tenant_id"],
        row["claim_token"],
    )
    return result == "UPDATE 1"


async def release_unsent(conn, row, issued_status: str) -> None:
    """A concurrent cancellation or new claim wins over broker retry."""
    await owner_db(conn).execute(
        """UPDATE marketplace_plugin_execution_runs SET status=$1
           WHERE id=$2 AND status=$3 AND claim_token IS NULL AND tenant_id=$4""",
        row["status"],
        row["id"],
        issued_status,
        row["tenant_id"],
    )
