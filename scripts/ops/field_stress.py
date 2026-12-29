"""Operator entry for reviewed historical stress observations and snapshot lookup."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import UUID


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--product", type=Path)
    group.add_argument("--read", nargs=3, metavar=("TENANT", "FIELD", "SEASON"))
    args = parser.parse_args()

    import asyncpg

    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root / "services/sahool-platform"), str(root)]
    from api.crop_stress_ingestion import import_product
    from api.crop_stress_memory_service import read_snapshot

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
