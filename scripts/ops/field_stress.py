"""Operator entry from the repository root for the reviewed evidence importer."""
import asyncio
import sys
from pathlib import Path


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root / "services/sahool-platform"), str(root)]
    from workers.crop_stress_import import main

    asyncio.run(main())
