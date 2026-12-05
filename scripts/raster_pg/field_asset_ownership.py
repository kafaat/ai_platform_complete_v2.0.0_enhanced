"""Audit legacy field-link conflicts in one tenant; --quarantine only hides provable mislinks.

Use a DB role subject to RLS, one tenant per call; no geometry-based guesses, deletion,
or automatic reassignment. Reprocess the listed fields on the current service. Rows
without embedded ownership evidence are outside this audit and are never changed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import UUID

import asyncpg

# Make the owning raster service importable when invoked by path from an operator shell.
_RASTER = str(Path(__file__).resolve().parents[2] / "services" / "raster-service")
if _RASTER not in sys.path:
    sys.path.insert(0, _RASTER)

from raster_field_ownership import audit  # noqa: E402


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument(
        "--quarantine",
        action="store_true",
        help="mark provable contradictions stale; do not reassign any field",
    )
    args = parser.parse_args()
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], statement_cache_size=0)
    try:
        result = await audit(
            conn, args.tenant, after_id=args.after_id, limit=args.limit, quarantine=args.quarantine
        )
    finally:
        await conn.close()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
