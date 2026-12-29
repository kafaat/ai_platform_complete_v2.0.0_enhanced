"""Keep the farm-local day monotonic when concurrent rule runs report completion."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING
from uuid import UUID

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    from asyncpg import Connection


async def record_trigger(
    conn: Connection, rule_id: UUID | str, tenant_id: UUID | str, day: date
) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE automation_rules
            SET last_triggered = NOW(),
            today_run_count = CASE
                WHEN last_reset_date >= $3::date THEN today_run_count + 1
                ELSE 1 END,
            last_reset_date = GREATEST(last_reset_date, $3::date)
        WHERE rule_id = $1 AND tenant_id = $2::uuid
        """,
        rule_id,
        tenant_id,
        day,
    )
